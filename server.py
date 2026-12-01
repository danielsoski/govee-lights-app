# Govee light strip control app over Wi-Fi (LAN API, per-bulb "razer" stream). Tested on H805D.
# Run: python3 server.py  → http://localhost:8765 (phone: http://<this computer's IP>:8765)
# Needs "LAN Control" on in the Govee Home app for each light.
import base64, datetime as dt, errno, ipaddress, json, math, os, random, shutil, signal, socket, subprocess, sys, tempfile, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from socketserver import TCPServer
from pathlib import Path
from urllib import request, error
from urllib.parse import parse_qs, urlparse, urlencode
from launcher import update
from lighting_backends import NATIVE_MODELS, STATIC_EFFECTS, UNSUPPORTED, NativeStaticBackend, RazerBackend, UnsupportedOperation

APP_VERSION = update.settings()['version']

HERE = Path(__file__).parent
SAVE = Path(os.environ.get("GOVEE_STATE", HERE / "state.json"))   # lights, last look + history per light, themes, schedule; survives restarts
N = 255   # packet limit; each supported model streams its own bulb count, one RGB triple per bulb
# Streaming slots, not physical LED counts. models.json has every model someone has a count for, one per line.
BUILTIN = {"H805D": 132, "H619A": 20}  # used when models.json is missing or unreadable


def read_models(path):
    """models.json -> ({model: slots, streamed by default}, {model: slots, untested: only with Try untested models})."""
    try:
        streamed, untested = {}, {}
        for sku, m in json.loads(Path(path).read_text())["models"].items():
            if type(m["slots"]) is not int or not 0 < m["slots"] <= N:
                raise ValueError(sku)
            (streamed if m.get("stream", m.get("status") == "tested") else untested)[sku] = m["slots"]
        return streamed, untested
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return dict(BUILTIN), {}


def read_gamma(path):
    """models.json -> {model: [gr, gg, gb]} for linear-drive fixtures measured with chroma gamma."""
    try:
        out = {}
        for sku, m in json.loads(Path(path).read_text())["models"].items():
            g = m.get("gamma")
            if g is None:
                continue
            if (isinstance(g, list) and len(g) == 3
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in g)):
                out[sku] = list(g)
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


STREAMED, UNTESTED = read_models(HERE / "models.json")
GAMMA = read_gamma(HERE / "models.json")
MODELS = {sku: {"bulbs": n, "razer": True} for sku, n in STREAMED.items()} | {"H6008": {"bulbs": 1, "razer": False}}  # false = no streaming
BASIC = MODELS["H6008"]
FPS = 12
HISTORY = 30
EFFECTS = ("wave", "smoothwave", "shimmer", "twinkle", "comet", "fire", "aurora",
           "solid", "pattern", "chase", "march", "breathe", "rainbow", "paint", "custom")
KEYS = ("effect", "colors", "speed", "amount", "brightness", "on", "bulbs", "animation", "scene", "kelvin")
DEFAULT = {"effect": "wave", "colors": [[255, 200, 80], [255, 255, 255]], "speed": 1.0, "amount": 0.3,
           "brightness": 100, "on": True, "bulbs": None, "animation": None, "scene": None, "kelvin": 2700}
GOLD, SILVER = [255, 200, 80], [255, 255, 255]
PRESETS = [
    ("Silver & gold wave", {"effect": "wave", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.3}),
    ("Silver & gold smooth", {"effect": "smoothwave", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.3}),
    ("Silver & gold shimmer", {"effect": "shimmer", "colors": [GOLD, SILVER], "speed": 1, "amount": 0.5}),
    ("Starlight", {"effect": "twinkle", "colors": [[40, 30, 10], SILVER], "speed": 1, "amount": 0.4}),
    ("Gold comet", {"effect": "comet", "colors": [[30, 20, 5], GOLD], "speed": 1, "amount": 0.5}),
    ("Fireplace", {"effect": "fire", "colors": [[255, 60, 0], [255, 150, 20]], "speed": 1, "amount": 0.6}),
    ("Aurora", {"effect": "aurora", "colors": [[0, 255, 140], [40, 80, 255], [160, 40, 255]], "speed": 0.6, "amount": 0.5}),
    ("Warm white", {"effect": "solid", "colors": [[255, 190, 110]]}),
    ("Candy cane", {"effect": "chase", "colors": [[255, 20, 20], SILVER], "speed": 0.6, "amount": 0.3}),
    ("Ocean", {"effect": "smoothwave", "colors": [[20, 80, 255], [0, 200, 200]], "speed": 0.6, "amount": 0.5}),
    ("Rainbow", {"effect": "rainbow", "colors": [SILVER], "speed": 1, "amount": 0.5}),
    ("Rainbow march", {"effect": "march", "colors": [[255, 0, 0], [255, 120, 0], [255, 220, 0], [0, 200, 0], [0, 80, 255], [75, 0, 200], [160, 0, 255]], "speed": 1, "amount": 0.5}),
]
BUILTIN = dict(PRESETS)
MAX_BODY, MAX_THEMES, MAX_NAME = 65536, 60, 30

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
lock = threading.RLock()
scan_lock = threading.Lock()  # one LAN scan at a time: two sockets on port 4002 would split the replies
lights = {}  # saved lights, in picker order: Govee device id -> {"name", "sku", "ip"}
found = {}   # every Govee light that answered the last scan: device id -> {"sku", "ip"}
st = {}
seeds = [random.Random(i).random() * 6.283 for i in range(N)]
rates = [0.6 + random.Random(i + 99).random() * 0.8 for i in range(N)]
themes = {}  # the user's own saved looks: name -> settings
schedule = {}  # per light: {"use": False = Govee timers instead, "timers": [{"id", "time": "HH:MM" / "sunset" / "sunset-15", "action": "on"/"off", "days": [0=Mon .. 6=Sun], "enabled", "theme"?}]}
MAX_TIMERS = 10
location = None  # [lat, lon] for sunset, set from the browser or typed in
ask_lock = threading.Lock()
ask_guard = threading.Lock()  # guards ask_proc and ask_stopped
ask_proc, ask_stopped = None, set()  # (ask id, the running claude process); ask ids the page stopped
PORT = int(os.environ.get("PORT", 8765))
DRY = os.environ.get("GOVEE_DRY") == "1"  # test mode: nothing is sent to the lights
FAKE = int(os.environ.get("GOVEE_FAKE_LIGHTS") or 0) if DRY else 0  # test mode: the scan "finds" this many lights
FAKE_SKUS = os.environ.get("GOVEE_FAKE_SKUS", "H805D").split(",")
# macOS Local Network privacy turns every LAN send into "No route to host" until the user allows the app.
LAN_BLOCKED = ("Allow Govee Lights in System Settings > Privacy & Security > Local Network. "
               "Not listed there? Run xcode-select --install in Terminal, then run the Lights installer again.")
# macOS asks once, on the first LAN packet. Nothing goes out until the page has explained why and the user tapped Continue.
lan_asked = False
lan_seen = (-9.0, "unknown")  # (monotonic time, last probe result)
FAKE_NET = os.environ.get("GOVEE_FAKE_NET", "allowed")  # test mode: what the Local Network check reports after Continue
APP_BIN = Path.home() / "Applications/Govee Lights.app/Contents/MacOS/Govee Lights"
govee_key = ""
govee_devices = []
govee_cache = {}
govee_lock = threading.Lock()
govee_read_at = 0.0
observed = {}  # last successful LAN sample, never persisted as a fresh baseline
command_at = {}
# Lights drop commands sent back to back. With no gap, per-bulb mode came on for 5 of 12 lights across three runs
# (H608B, H612B, H16C0, H61D3); with a gap it came on for 12 of 12 (tested Nov 11, 2026). See docs/protocol.md.
GAP = 0.12  # seconds between commands to one light; stream frames are not held back
sent_at = {}  # light -> when its last command went out (time.monotonic())
pace_lock = threading.Lock()
outside = {}  # bounded, local power-change history
scene_cache = {}  # public SKU catalogs; no account key
scene_lock = threading.Lock()
paused = set()  # outside changes suspend streaming until a user action or their schedule
flashing = set()  # lights blinking right now for "which one is this?"
SAMPLE = DRY and os.environ.get("GOVEE_SAMPLE") == "1"
CLAUDE = shutil.which("claude") is not None
ask_on = True  # the user's Ask Claude choice; saves from before the choice count as on
fav_scenes = []  # Govee scene names the user starred on the Scenes page
extra_dim = False  # Settings: brightness under 1% darkens the streamed colors (the light's own brightness stops at 1)
try_untested = False  # Settings: allow unverified per-bulb profiles for the active backend


def short(dev):
    return dev.replace(":", "")[-4:].upper()  # the 4 characters the Govee app shows, e.g. H805D_1A2B


def require(feature):
    if not backend.capabilities[feature]:
        raise UnsupportedOperation(UNSUPPORTED)


def native_profile(dev):
    return NATIVE_MODELS.get((lights.get(dev) or found.get(dev) or {}).get("sku"))


def native_protocol(dev):
    profile = native_profile(dev)
    return profile if profile and (profile.verified or try_untested) else None


def capability(dev):
    if backend.capabilities["explicit_apply"]:
        protocol = native_protocol(dev)
        profile = native_profile(dev)
        return {"bulbs": protocol.bulbs if protocol else 1, "razer": False, "per_bulb": bool(protocol),
                "lighting": bool(protocol), "effects": STATIC_EFFECTS if protocol else (),
                "native_support": "verified" if profile and profile.verified else "unverified" if profile else "unknown"}
    sku = (lights.get(dev) or found.get(dev) or {}).get("sku")
    cap = MODELS.get(sku) or ({"bulbs": UNTESTED[sku], "razer": True} if try_untested and sku in UNTESTED else BASIC)
    n = (lights.get(dev) or {}).get("bulbs")  # the user's own count: strings can be unplugged or added
    return dict(cap, bulbs=n) if n and cap["razer"] else cap


def device_capabilities(dev):
    cap = capability(dev)
    if backend.capabilities["streaming"]:
        return dict(cap, per_bulb=cap["razer"], lighting=True,
                    effects=(*EFFECTS, "scene", "white") if cap["razer"] else ("solid", "scene", "white"))
    return cap


def light_settings(key, p):
    cap = capability(key)
    if backend.capabilities["explicit_apply"]:
        profile = native_profile(key)
        return clean(p, profile.bulbs if profile else cap["bulbs"])
    if st.get(key, {}).get("effect") == "scene" and set(p) <= {"on", "brightness"}:
        return clean(p, cap["bulbs"])
    if not cap["razer"] and p.get("effect") not in ("scene", "white"):
        p = {k: v for k, v in p.items() if k in ("on", "brightness", "colors", "kelvin")}
        p = dict(p, effect="solid", bulbs=None, animation=None)
        p["colors"] = p.get("colors", (st.get(key) or DEFAULT)["colors"])[:1]
    return clean(p, cap["bulbs"])


def add_light(dev, name, sku="", addr="", bulbs=None):
    lights[dev] = {"name": name, "sku": sku, "ip": addr} | ({"bulbs": bulbs} if bulbs else {})
    native = backend.capabilities["explicit_apply"]
    initial = {"effect": "solid", "colors": [GOLD]} if native else {}
    settings = dict(DEFAULT, **light_settings(dev, initial))
    bulbs = capability(dev)["bulbs"]
    frame = render(settings, 0, bulbs) if native else [[0, 0, 0]] * bulbs
    st.setdefault(dev, dict(settings, frame=frame, error=None, said=None, history=[]))
    schedule.setdefault(dev, {"use": True, "timers": []})


def lan_open():
    return sys.platform != "darwin" or lan_asked


def lan_gate():
    if not lan_open():
        raise OSError(errno.EHOSTUNREACH, "Local Network not asked yet")  # treated like a denied send


def lan_allowed():
    """macOS Local Network access: True, False (denied) or "unknown" (not asked yet, or no network). Probes at most every 2 s."""
    global lan_seen
    if sys.platform != "darwin":
        return True
    if not lan_open():
        return "unknown"
    if DRY:
        return {"allowed": True, "denied": False}.get(FAKE_NET, "unknown")
    if backend.capabilities["explicit_apply"] and lan_seen[1] is True:
        return True  # native sends report network failures without a periodic probe
    if time.monotonic() - lan_seen[0] >= 2:
        # The scan group's discard port: a denied send fails with No route to host, and no light listens there.
        # Unicast is worse (a missing ARP reply gives the same error) and sends to the router are never blocked.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.sendto(b"", ("239.255.255.250", 9))
                ok = True
            except OSError as e:
                ok = False if e.errno == errno.EHOSTUNREACH else "unknown"
        if ok is True and lan_seen[1] is False:
            threading.Thread(target=wake, daemon=True).start()  # just allowed: bring the lights back
        lan_seen = (time.monotonic(), ok)
    return lan_seen[1]


def fallback_app():  # the no-swiftc build is a script, which macOS can't list under Local Network
    try:
        with APP_BIN.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def wake():
    """Startup scan, then each saved look again."""
    with lock:
        revision = backend_revision
    try:
        print("found:", {short(k): d["ip"] for k, d in discover().items()} or "no lights yet (turn on LAN Control in the Govee Home app)")
    except OSError as e:
        print("scan failed:", e)
    with lock:
        if revision != backend_revision or not backend.capabilities["streaming"]:
            return
        keys = list(st)
    for key in keys:
        with lock:
            if revision != backend_revision or resting:
                return
            state = st.get(key)
            if not state or not state["on"] or key in paused:
                continue
            settings = look(state)
            per_bulb = capability(key)["razer"]
            commands = list(razer_controls(settings, settings, per_bulb))
            if per_bulb and settings["effect"] != "white":
                commands.append(("razer", {"pt": ARM_PT}))

        def current():
            # Called under lock, after pacing. Ignore a wake superseded by an edit or switch.
            return (revision == backend_revision and not resting and st.get(key) is state
                    and key not in paused and look(state) == settings and capability(key)["razer"] == per_bulb)

        try:
            for cmd, data in commands:
                if not send(key, cmd, data, current=current):
                    break
            else:
                with lock:
                    if current():
                        if not per_bulb:
                            state["frame"] = render(settings, 0, capability(key)["bulbs"])
                        state["error"] = None
        except OSError as e:
            with lock:
                if current():
                    state["error"] = f"reconnect: {e}"


def send(key, cmd, data, *, current=None):
    global lan_seen
    if not DRY and (cmd != "razer" or data["pt"] == ARM_PT):  # stream frames are never held back
        with pace_lock:  # book this light's next slot, then wait outside `lock` so other lights keep streaming
            at = max(time.monotonic(), sent_at.get(key, 0) + GAP)
            sent_at[key] = at
        time.sleep(max(0, at - time.monotonic()))
    with lock:
        if current is not None and not current():
            return False
        if cmd == "razer" and (not capability(key)["razer"] or key in paused or resting):
            return
        if cmd == "turn":
            command_at[key] = time.monotonic()
        if not DRY:
            try:
                lan_gate()
                sock.sendto(json.dumps({"msg": {"cmd": cmd, "data": data}}).encode(), ((lights.get(key) or found[key])["ip"], 4003))
            except OSError as e:
                if sys.platform == "darwin" and e.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM):
                    lan_seen = (-9.0, "unknown")
                raise
        return True



def checksum(data):
    value = 0
    for byte in data:
        value ^= byte
    return value


def finish(data):
    return bytes(data).ljust(19, b"\0") + bytes([checksum(data)])


def encode_scene(param, code):
    """Port of wez/govee2mqtt src/ble.rs SetSceneCode::encode.

    This transports an existing effect; it does not compile animation frames.
    """
    raw = base64.b64decode(param, validate=True)
    if not raw or type(code) is not int or not 0 < code <= 65535:
        raise ValueError("Missing scene bytes or invalid scene code")
    chunks = [bytearray([0xa3, 0, 1, 0, 2]) + raw[:14]]
    for offset in range(14, len(raw), 17):
        chunks.append(bytearray([0xa3, len(chunks)]) + raw[offset:offset + 17])
    if len(chunks) > 255:
        raise ValueError("Too many A3 packets")
    chunks[0][3] = len(chunks)
    chunks[-1][1] = 0xff
    return [base64.b64encode(finish(c)).decode() for c in chunks] + [
        base64.b64encode(finish([0x33, 5, 4, code & 255, code >> 8])).decode()]


def filter_scene_catalog(catalog):
    if catalog.get("status") != 200:
        raise ValueError("Govee catalog unavailable")
    categories = []
    for category in catalog["data"]["categories"]:
        scenes = []
        for scene in category["scenes"]:
            effect = next((e for e in scene.get("lightEffects", []) if e.get("scenceParam") and e.get("sceneCode")), None)
            if effect:
                encode_scene(effect["scenceParam"], effect["sceneCode"])
                scenes.append({"name": scene["sceneName"], "param": effect["scenceParam"], "code": effect["sceneCode"]})
        categories.append({"name": category["categoryName"], "scenes": scenes})
    return categories


def scene_catalog(sku, *, cached_only=False):
    with scene_lock:
        if sku in scene_cache:
            return scene_cache[sku]
        cache_file = SAVE.with_name(SAVE.stem + "-scenes.json")
        try:
            cached = json.loads(cache_file.read_text())
            if not isinstance(cached, dict):
                cached = {}
        except (OSError, ValueError):
            cached = {}
        if cached_only:
            return {"categories": cached.get(sku, []), "offline": True}
        try:
            req = request.Request("https://app2.govee.com/appsku/v1/light-effect-libraries?" + urlencode({"sku": sku}), headers={
                "AppVersion": "6.5.02", "User-Agent": "GoveeHome/6.5.02 (com.ihoment.GoVeeSensor; build:2; iOS 16.5.0) Alamofire/5.6.4"})
            with request.urlopen(req, timeout=15) as response:
                raw = response.read(20_000_001)
            if len(raw) > 20_000_000:  # H616D's list is 5.6 MB; only the names and codes are kept
                raise ValueError("Catalog too large")
            categories = filter_scene_catalog(json.loads(raw))
        except (OSError, ValueError, KeyError, TypeError):
            if sku not in cached:
                return {"categories": [], "offline": True}
            result = {"categories": cached[sku], "offline": True}
        else:
            cached[sku] = categories
            try:
                tmp = cache_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(cached))
                tmp.replace(cache_file)
            except OSError:
                pass  # memory catalog still works if the cache directory is read-only
            result = {"categories": categories, "offline": False}
        scene_cache[sku] = result
        return result


def scenes_for_light(dev):
    keys = list(lights) if dev == "all" else [dev]
    if not keys or any(k not in lights for k in keys):
        raise ValueError("Pick a light first")
    skus = [lights[k]["sku"] for k in keys]
    catalogs = ([scene_catalog(sku) for sku in skus] if backend.capabilities["scenes"]
                else [scene_catalog(sku, cached_only=True) for sku in skus])
    # All offers only names every selected SKU can play, with each SKU's own bytes.
    common = set.intersection(*[{s["name"] for c in cat["categories"] for s in c["scenes"]} for cat in catalogs])
    shown = [s for c in catalogs[0]["categories"] for s in c["scenes"] if s["name"] in common]
    return {"categories": [{"name": c["name"], "scenes": [s["name"] for s in c["scenes"] if s["name"] in common]} for c in catalogs[0]["categories"]],
            "palettes": {s["name"]: p for s in shown if (p := scene_palette(s["param"]))},  # scenes whose bytes don't decode get no preview
            "offline": any(cat["offline"] for cat in catalogs)}


def scene_packets(device, name):
    catalog = scene_catalog(device["sku"])
    scene = next((s for c in catalog["categories"] for s in c["scenes"] if s["name"] == name), None)
    if scene is None:
        raise ValueError("Scene unavailable for " + device["name"])
    return encode_scene(scene["param"], scene["code"])


def play_scene(keys, name, *, remember=True, persist=True, revision=None):
    with lock:
        check_revision(revision)
        require("scenes")
        revision = backend_revision
    if not isinstance(name, str):
        raise ValueError("Pick a scene")
    commands = {key: scene_packets(lights[key], name) for key in keys}
    with lock:
        check_revision(revision)
        for key, packets in commands.items():
            was_paused = key in paused
            paused.add(key)
            try:
                send(key, "ptReal", {"command": packets})
            except OSError:
                if not was_paused:
                    paused.discard(key)
                raise
            if remember:
                st[key]["history"] = (st[key]["history"] + [look(st[key])])[-HISTORY:]
            st[key].update(effect="scene", scene=name, error=None)
            if persist:
                save()
    return True


def scene_palette(param):
    """A scene's RGB colors, in order (H805D block layout; all catalog scenes fit it). [] if the bytes don't fit."""
    try:
        raw, pos, out = base64.b64decode(param), 1, []
        for _ in range(raw[0]):
            start = pos + 1
            pos = start + raw[pos]
            c = start + 7 + 6 * raw[start + 5]
            out += [list(raw[i:i + 3]) for i in range(c + 3, c + 3 + 3 * raw[c + 2], 3)]
        return [] if pos != len(raw) else [c for i, c in enumerate(out) if c not in out[:i]]
    except (ValueError, TypeError, IndexError):
        return []


def scene_frame(key, catalog=None):
    """Preview bulbs for a playing scene: its colors in bands of 6. The motion runs on the light."""
    if catalog is None:
        catalog = scene_catalog(lights[key]["sku"])
    scene = next((s for c in catalog["categories"] for s in c["scenes"] if s["name"] == st[key]["scene"]), None)
    colors = scene_palette(scene["param"]) if scene else []
    return [colors[i // 6 % len(colors)] for i in range(capability(key)["bulbs"])] if colors else None


def razer(key, raw):
    if not capability(key)["razer"]:
        return
    x = 0
    for v in raw:
        x ^= v
    send(key, "razer", {"pt": base64.b64encode(bytes(raw + [x])).decode()})


def chroma_gamma(colors, gamma):
    """Re-encode each color's minor channels against its brightest one, c' = max * (c/max)**g, weighted
    by saturation so near-whites keep no tint. Ported from andyed/suffuse scripts/lan.mjs chromaGamma."""
    if not gamma:
        return colors
    out = []
    for c in colors:
        ch = [max(0, v) for v in c]
        m = max(ch)
        if not m:
            out.append([0, 0, 0]); continue
        u = max(0, min(1, ((m - min(ch)) / m - .05) / .3))  # identity at saturation .05, full from .35
        fade = u * u * (3 - 2 * u)
        px = []
        for v, g in zip(ch, gamma):
            e = 1 + (g - 1) * fade
            enc = v if v == m or e == 1 else m * (v / m) ** e
            px.append(round(enc) if enc >= 1 else 0)  # below one step is off, so it cannot flicker back on
        out.append(px)
    return out


def razer_frame(colors):
    body = [0xB0, 0x00, len(colors)] + [max(0, min(255, int(v))) for c in colors for v in c]  # 0x00 = no blend
    n = len(body) - 1  # 16-bit length: 84+ colors need the high byte
    return [0xBB, n >> 8, n & 255] + body


ARM = [0xBB, 0x00, 0x01, 0xB1, 0x01]  # per-bulb mode on; re-sending it while streaming blacks the strip out
ARM_PT = base64.b64encode(bytes(ARM + [0x0A])).decode()  # ARM as it goes out, with its checksum


def mix(a, b, t):
    return [x + (y - x) * t for x, y in zip(a, b)]


def scale(c, k):
    return [v * k for v in c]


def hashf(i, k):  # stable 0..1 noise per bulb and time step
    return random.Random(i * 7919 + k * 104729).random()


def clean_animation(a, n=N):
    if not isinstance(a, dict) or set(a) - {"frames", "shift", "motion", "block"}:
        raise ValueError("Animation needs frames, optional shift and motion.")
    frames = a.get("frames")
    if not isinstance(frames, list) or not 1 <= len(frames) <= 16:
        raise ValueError("Animation needs 1-16 frames.")
    shift, motion = a.get("shift", 0), a.get("motion", "forward")
    block = a.get("block", 1)
    if type(block) is not int or not 1 <= block <= n:
        raise ValueError(f"Animation block must be 1-{n} bulbs.")
    if type(shift) is not int or not -n <= shift <= n or motion not in ("forward", "center", "outward"):
        raise ValueError("Invalid animation motion or shift.")
    out = []
    for f in frames:
        if not isinstance(f, dict) or set(f) - {"pattern", "duration", "fade"}:
            raise ValueError("Invalid animation frame.")
        pattern = rgb_list(f.get("pattern"), n)
        duration, fade = f.get("duration"), f.get("fade", 0)
        if type(duration) not in (int, float) or not 1 / FPS <= duration <= 60:
            raise ValueError("Frame duration must be 1/12 to 60 seconds.")
        if type(fade) not in (int, float) or not 0 <= fade <= 1:
            raise ValueError("Fade must be 0-1 of the frame duration.")
        out.append({"pattern": pattern, "duration": duration, "fade": fade})
    return {"frames": out, "shift": shift, "motion": motion, "block": block}


def rgb_list(cs, limit):
    if (not isinstance(cs, list) or not 1 <= len(cs) <= limit or
        any(not isinstance(c, list) or len(c) != 3 or
            any(type(v) is not int or not 0 <= v <= 255 for v in c) for c in cs)):
        raise ValueError(f"Use 1-{limit} RGB colors with integer channels 0-255.")
    return cs


def custom_frame(a, t, n, sp=1):
    if a is None:
        return [SILVER] * n
    fs = a["frames"]
    # every frame lasts a whole number of sent frames, so each step shows equally long (no 2-3-2 jerk)
    ticks = [max(1, round(f["duration"] * FPS / sp)) for f in fs]
    loops, at = divmod(round(t * FPS), sum(ticks))  # snap to the nearest sent frame, so a late send still lands on its tick
    j = 0
    while j < len(fs) - 1 and at >= ticks[j]:
        at -= ticks[j]
        j += 1
    f, nxt = fs[j], fs[(j + 1) % len(fs)]
    step = int(loops) * len(fs) + j
    blend = max(0, (at / ticks[j] - 1 + f["fade"]) / f["fade"]) if f["fade"] else 0
    out = []
    for i in range(n):
        x = min(i, n - 1 - i) if a["motion"] != "forward" else i
        if a["motion"] == "outward":
            x = -x
        c = f["pattern"][((x - step * a["shift"]) // a.get("block", 1)) % len(f["pattern"])]
        d = nxt["pattern"][((x - (step + 1) * a["shift"]) // a.get("block", 1)) % len(nxt["pattern"])]
        out.append(mix(c, d, blend))
    return out


def cycle(cs, turns, ease=lambda b: b):
    """The colors in a loop: each one eases into the next. With 2 colors it is the old sine fade."""
    x = turns % 1 * len(cs)
    j = int(x) % len(cs)
    return mix(cs[j], cs[(j + 1) % len(cs)], ease((1 - math.cos(math.pi * (x - int(x)))) / 2))


def ramp(cs, f):
    """f 0..1 along the colors in order, like a gradient."""
    x = f * (len(cs) - 1)
    j = min(int(x), len(cs) - 2) if len(cs) > 1 else 0
    return mix(cs[j], cs[min(j + 1, len(cs) - 1)], x - j)


def render(p, t, n=N):
    """One frame of n colors for settings p at time t (seconds)."""
    cs, sp, amt, e = p["colors"] or [SILVER], p["speed"], p["amount"], p["effect"]
    c0 = cs[0]
    if e == "custom":
        return custom_frame(p.get("animation"), t, n, sp)  # speed plays the animation faster or slower
    if e == "solid":
        return [c0] * n
    if e == "white":
        return [kelvin_rgb(p.get("kelvin") or 2700)] * n
    if e == "pattern":
        return [cs[i % len(cs)] for i in range(n)]
    if e == "paint":
        return (p["bulbs"] or [c0] * n)[:n]
    others = cs[1:] or cs  # sparkle and comet-head colors
    if e == "smoothwave":  # the colors in order flow down the strip, each fading into the next
        return [cycle(cs, (t * sp * 1.2 - i * amt * 0.38) / len(cs)) for i in range(n)]
    if e == "wave":  # same, but holds each color then switches fast
        return [cycle(cs, (t * sp * 3 - i * amt * 0.38) / len(cs), lambda v: v * v * (3 - 2 * v)) for i in range(n)]
    if e == "chase":
        shift, block = int(t * sp * 6), max(1, int(1 + amt * 6))
        return [cs[((i + shift) // block) % len(cs)] for i in range(n)]
    if e == "march":  # the colors in order, one per bulb, all stepping one bulb along at a time
        step = int(t * sp * 4)
        return [cs[(i - step) % len(cs)] for i in range(n)]
    if e == "breathe":
        k = 0.15 + 0.85 * (math.sin(t * sp * 1.5) + 1) / 2
        return [scale(cs[i % len(cs)], k) for i in range(n)]
    if e == "rainbow":
        return [[255 * max(0, min(1, abs(((i / n + t * sp * 0.1) % 1 * 6 + o) % 6 - 3) - 1)) for o in (0, 4, 2)]
                for i in range(n)]
    if e == "twinkle":  # base color, random bulbs flash to the sparkle color and fade
        out, step = [], t * sp * 4
        for i in range(n):
            k = int(step + seeds[i % N])
            age = step + seeds[i % N] - k  # 0..1 inside this bulb's slot
            lit = hashf(i, k) < amt * 0.5
            out.append(mix(c0, others[int(hashf(i, k + 7) * len(others)) % len(others)], (1 - age) ** 2) if lit else c0)
        return out
    if e == "comet":  # bright heads with fading tails run down the strip
        out, gap = [], max(8, int(n * (1.1 - amt)))
        head = t * sp * 20
        for i in range(n):
            d = (head - i) % gap
            out.append(mix(c0, others[int((head - i) // gap) % len(others)], max(0.0, 1 - d / (gap * 0.45))))
        return out
    if e == "fire":  # warm flicker
        out, k = [], int(t * sp * 10)
        for i in range(n):
            f = hashf(i, k) * 0.6 + hashf(i // 3, k + 1) * 0.4
            out.append(scale(ramp(cs, f), 1 - amt * 0.6 * (1 - f)))
        return out
    if e == "aurora":  # slow color bands drifting through all colors
        out = []
        for i in range(n):
            out.append(ramp(cs, (math.sin(i / n * 6.283 * (1 + amt * 2) + t * sp * 0.8) + 1) / 2))
        return out
    # shimmer: the colors in order drift slowly down the strip while each bulb twinkles on its own clock
    out = []
    for i in range(n):
        ph = seeds[i % N] + t * sp * rates[i % N] * 2.2
        c = cycle(cs, (t * sp * 0.4 - i * 0.25) / len(cs))
        tw = ((math.sin(ph) + 1) / 2) ** 2
        c = scale(c, 1 - amt * 0.7 * (1 - tw))
        if tw > 0.93:
            c = mix(c, SILVER, (tw - 0.93) / 0.07 * amt)
        out.append(c)
    return out


def dim(colors, b):
    """Extra dim: under 1% the light sits at its lowest step and the colors darken, to a tenth at 0%. Lit channels stay at least 1, so 0% is still on."""
    if b >= 1:
        return colors
    f = 0.1 + 0.9 * b
    return [[max(1, round(v * f)) if v else 0 for v in c] for c in colors]


def kelvin_rgb(k):
    """On-screen color of white at k kelvin, for the preview and slider. Tanner Helland's fit, eased 45% toward
    white: the raw fit is lamp-filament orange, while a warm white bulb reads as a soft cream to the eye."""
    t = k / 100
    r = 255 if t <= 66 else 329.7 * (t - 60) ** -0.1332
    g = 99.47 * math.log(t) - 161.12 if t <= 66 else 288.12 * (t - 60) ** -0.0755
    b = 255 if t >= 66 else 0 if t <= 19 else 138.52 * math.log(t - 10) - 305.04
    return [int(c + (255 - c) * 0.45) for c in (max(0, min(255, v)) for v in (r, g, b))]


def look(s):
    return {k: s.get(k) for k in KEYS}


def save():
    data = {k: {"look": look(s), "history": s["history"]} for k, s in st.items()}
    data["_lights"] = lights
    data["_themes"] = themes
    data["_schedule"] = schedule
    data["_location"] = location
    data["_govee_key"] = govee_key
    data["_outside"] = outside
    data["_paused"] = sorted(paused)
    data["_ask"] = ask_on
    data["_try_untested"] = try_untested
    data["_extra_dim"] = extra_dim
    data["_native_static"] = backend is native_backend
    data["_fav_scenes"] = fav_scenes
    data["_lan_asked"] = lan_asked
    tmp = SAVE.with_suffix(".tmp")
    try:
        tmp.touch(mode=0o600, exist_ok=True)
        tmp.chmod(0o600)
        tmp.write_text(json.dumps(data))
        tmp.replace(SAVE)  # atomic, so a crash mid-write never loses the saved look
        return True
    except OSError as e:
        print("could not save:", e)


def load():
    bad = False
    def keep_bad():
        backup = SAVE.with_name(SAVE.name + ".bad")
        try:
            if not backup.exists():
                shutil.copy2(SAVE, backup)
                backup.chmod(0o600)
        except OSError as e:  # a read-only folder must not stop the app from starting
            print("could not back up state.json:", e)
    try:
        data = json.loads(SAVE.read_text())
    except OSError:
        return
    except ValueError:
        keep_bad()
        return
    if not isinstance(data, dict):
        keep_bad()
        return
    def section(name):
        nonlocal bad
        value = data.get(name, {})
        if not isinstance(value, dict):
            bad = True
            return {}
        return value
    global location, govee_key, ask_on, lan_asked, try_untested, fav_scenes, extra_dim, backend
    govee_key = data.get("_govee_key", "")
    if not isinstance(govee_key, str):
        bad, govee_key = True, ""
    for name in ("_ask", "_lan_asked", "_try_untested", "_extra_dim", "_native_static"):
        if name in data and type(data[name]) is not bool:
            bad = True
    backend = native_backend if data.get("_native_static") is True else razer_backend
    if backend.capabilities["streaming"]:
        stream_enabled.set()
    else:
        stream_enabled.clear()
    ask_on = data.get("_ask") is not False
    try_untested = data.get("_try_untested") is True  # before the lights load: it decides how many bulbs each has
    lan_asked = data.get("_lan_asked") is True
    extra_dim = data.get("_extra_dim") is True  # before the looks load: it decides if a saved brightness under 1 stays
    favs = data.get("_fav_scenes", [])
    if isinstance(favs, list) and all(isinstance(f, str) and 0 < len(f) <= 80 for f in favs):
        fav_scenes = favs[:200]
    else:
        bad = True
    for dev, v in section("_lights").items():
        if (not isinstance(dev, str) or not 0 < len(dev) <= 64 or not isinstance(v, dict) or
            any(not isinstance(v.get(x, ""), str) for x in ("name", "sku", "ip")) or not ok_bulbs(v.get("bulbs"))):
            bad = True
            continue
        add_light(dev, (v.get("name") or "Light")[:MAX_NAME], v.get("sku", ""), v.get("ip", ""), v.get("bulbs"))
    if data.get("_location") is not None:
        try:
            location = clean_location(*data["_location"])
        except (TypeError, ValueError):
            bad = True
    for k, v in section("_schedule").items():
        if k in schedule:
            try:
                if (not isinstance(v, dict) or type(v.get("use", True)) is not bool or
                    "timers" in v and not isinstance(v["timers"], list)):
                    raise ValueError("Invalid saved schedule")
                schedule[k] = migrate(v)
                if "timers" in v and len(schedule[k]["timers"]) != len(v["timers"]):
                    bad = True
            except (ValueError, TypeError, AttributeError):
                bad = True
    for name, p in section("_themes").items():
        try:
            if not isinstance(p, dict):
                raise ValueError("Invalid saved theme")
            themes[str(name)[:40]] = clean(p)
        except (ValueError, TypeError, OverflowError):
            bad = True
    for k in st:
        if k not in data or not isinstance(data[k], dict):
            bad = True
            st[k]["on"] = False
            continue
        d = data[k]
        history = d.get("history", [])
        if not isinstance(history, list):
            bad, history = True, []
        valid = []
        for h in history[-HISTORY:]:
            try:
                if not isinstance(h, dict):
                    raise ValueError("Invalid saved history")
                valid.append(clean(dict(DEFAULT, **h)))
            except (ValueError, TypeError, OverflowError):
                bad = True
        try:
            raw = d.get("look", {})
            if not isinstance(raw, dict):
                raise ValueError("Invalid saved look")
            previous = clean(dict(DEFAULT, **raw))
            try:
                current = light_settings(k, previous)
            except ValueError:  # older saves may have treated a smaller strip as an 84-slot strip
                current = light_settings(k, dict(previous, effect="solid", animation=None))
                valid.append(previous)
            st[k].update(current)
            if backend.capabilities["explicit_apply"] and current["effect"] in STATIC_EFFECTS:
                st[k]["frame"] = render(st[k], 0, capability(k)["bulbs"])
        except (ValueError, TypeError, OverflowError):
            bad = True
            st[k]["on"] = False  # a corrupt look must not turn a light on at startup
        st[k]["history"] = valid[-HISTORY:]
    for k, events in section("_outside").items():
        if k not in st:
            continue
        if not isinstance(events, list):
            bad = True
            continue
        valid = []
        for event in events[-500:]:
            try:
                if not isinstance(event, dict) or type(event.get("on")) is not bool:
                    raise ValueError("Invalid power event")
                dt.datetime.fromisoformat(event["at"])
                valid.append({"at": event["at"], "on": event["on"]})
            except (KeyError, ValueError, TypeError):
                bad = True
        outside[k] = valid
    saved_paused = data.get("_paused", [])
    if not isinstance(saved_paused, list) or any(not isinstance(k, str) for k in saved_paused):
        bad = True
    else:
        paused.update(k for k in saved_paused if k in st)
    paused.update(k for k, v in st.items() if v["effect"] in ("scene", "white"))
    if bad:
        keep_bad()


def clean(p, n=N):
    """Validate settings from the UI or Claude."""
    p = {k: v for k, v in p.items() if k in KEYS}
    if "kelvin" in p and (type(p["kelvin"]) not in (int, float) or not 2000 <= p["kelvin"] <= 9000):
        raise ValueError("White goes from 2000 K (warm) to 9000 K (cool).")
    if "kelvin" in p:
        p["kelvin"] = int(p["kelvin"])
    if "effect" in p and p["effect"] not in (*EFFECTS, "scene", "white"):
        raise ValueError(f"effect must be one of {EFFECTS}")
    if p.get("scene") is not None and (not isinstance(p["scene"], str) or not 0 < len(p["scene"]) <= 200):
        raise ValueError("Invalid scene name")
    if p.get("effect") == "scene" and not p.get("scene"):
        raise ValueError("Scene name required")
    if "animation" in p and p["animation"] is not None:
        p["animation"] = clean_animation(p["animation"], n)
        if p.get("effect", "custom") == "custom":  # effects and their previews use the animation's own colors, not the old gold/white
            p["colors"] = list({tuple(c): c for f in p["animation"]["frames"] for c in f["pattern"]}.values())[:6]
    if "colors" in p:
        p["colors"] = rgb_list(p["colors"], 6)
    if p.get("bulbs") is not None:
        b = rgb_list(p["bulbs"], N)
        p["bulbs"] = [b[i % len(b)] for i in range(n)]  # a short pattern repeats along the light
    for k, hi in (("speed", 5.0), ("amount", 1.0)):  # amount over 1 drives fire and shimmer negative
        if k in p:
            p[k] = max(0.05, min(hi, float(p[k])))
    if "brightness" in p:
        b = max(0.0, min(100.0, float(p["brightness"])))
        p["brightness"] = round(b, 2) if b < 1 and extra_dim else max(1, int(b))
    if "on" in p:
        if type(p["on"]) is not bool:
            raise ValueError("Power must be true or false.")
    return p


def validate_settings(key, settings):
    if backend.capabilities["explicit_apply"]:
        cap = capability(key)
        if not cap["lighting"]:
            raise UnsupportedOperation("Native static LAN control is unavailable for " + lights[key]["name"] + ".")
        effect = settings.get("effect")
        if effect in STATIC_EFFECTS:
            settings = dict(settings, animation=None, scene=None)
        if (effect is not None and effect not in cap["effects"] or settings.get("animation") is not None
                or settings.get("scene") is not None or effect is None and {"speed", "amount"} & settings.keys()):
            raise UnsupportedOperation(UNSUPPORTED)
    return light_settings(key, settings)


def push(key, p, remember=True, *, persist=True, force=False, sync=False):
    with lock:
        return backend.apply(key, validate_settings(key, p), remember, persist=persist, force=force, sync=sync)


def razer_controls(p, state, per_bulb):
    white = p.get("effect", state["effect"]) == "white"
    if (white or not per_bulb) and p.get("on", state["on"]):  # a color command can wake a light that is off; it also ends per-bulb mode
        k = p.get("kelvin", state["kelvin"]) if white else 0
        c = kelvin_rgb(k) if white else dim([(p.get("colors") or state["colors"])[0]], p.get("brightness", state["brightness"]))[0]
        yield ("colorwc", {"color": dict(zip(("r", "g", "b"), c)), "colorTemInKelvin": k})
    if "on" in p:
        yield ("turn", {"value": 1 if p["on"] else 0})
    if "brightness" in p:
        yield ("brightness", {"value": max(1, int(p["brightness"]))})  # the light's lowest step; extra dim goes on in the colors


def push_razer(key, p, remember=True, *, persist=True, force=False, sync=False):
    """Send settings to the light. Hardware first, so the saved look only changes if the send works."""
    require("streaming")
    if p.get("effect") == "scene":
        return play_scene([key], p["scene"], remember=remember, persist=persist)
    if st[key]["effect"] == "scene" and not any(k in p for k in ("effect", "colors", "bulbs", "animation")):
        for field, cmd in (("on", "turn"), ("brightness", "brightness")):
            if field in p:
                send(key, cmd, {"value": max(1, int(p[field])) if field == "brightness" else int(p[field])})
        st[key].update(p)
        if persist:
            save()
        return False
    p["scene"] = None
    if st[key]["effect"] == "scene" and "effect" not in p or st[key]["effect"] == "white" and any(k in p for k in ("colors", "bulbs", "animation")) and "effect" not in p:
        p["effect"] = "solid"
    white = p.get("effect", st[key]["effect"]) == "white"  # the light's own white LEDs: one still color, no per-bulb stream
    if white:
        paused.add(key)
    else:
        paused.discard(key)
    for cmd, data in razer_controls(p, st[key], capability(key)["razer"]):
        send(key, cmd, data)
    with lock:
        s = st[key]
        before = look(s)
        s.update(p)
        s["frame"] = [[int(v) for v in c] for c in render(s, time.time(), capability(key)["bulbs"])]
        added = remember and any(s[k] != before[k] for k in KEYS if k not in ("on", "brightness"))
        if added:
            s["history"] = (s["history"] + [before])[-HISTORY:]  # only looks go in undo, not on/off taps
        s["error"] = None
        if persist:
            save()
    if s["on"] and not white:
        razer(key, ARM)
    return added


def native_report(key, status, error):
    st[key].update(transmission=status, error=f"Native static LAN: {error}" if error else None)
    if status == "off_error":
        st[key]["on"] = True
        save()


def push_native(key, p, remember=True, *, persist=True, force=False, sync=False):
    require("explicit_apply")
    if resting:
        raise ValueError("Wait for the app to wake, then try again.")
    s = st[key]
    before = look(s)
    s.update(p)
    if s["effect"] not in STATIC_EFFECTS or s["effect"] == "white" and "colors" in p and "effect" not in p:
        s["effect"] = "solid"
    s["scene"] = s["animation"] = None
    protocol = native_protocol(key)
    s["frame"] = render(s, 0, protocol.bulbs)
    added = remember and any(s[k] != before[k] for k in KEYS if k not in ("on", "brightness"))
    if added:
        s["history"] = (s["history"] + [before])[-HISTORY:]
    paused.discard(key)
    controls = native_backend.unsent_controls.get(key, {}).copy()
    if "on" in p and (p["on"] != before["on"] or sync):
        controls["turn"] = int(p["on"])
    if "brightness" in p and (p["brightness"] != before["brightness"] or sync):
        controls["brightness"] = max(1, int(p["brightness"]))
    if not s["on"] and not controls and added:
        s["transmission"] = None
    if s["on"] or controls:
        colors = dim(s["frame"], s["brightness"]) if s["on"] else None
        native_backend.queue(key, protocol, colors, controls, force=force or bool(controls.get("turn")) or "brightness" in controls)
    if persist:
        save()
    return added


razer_backend = RazerBackend(push_razer)
native_backend = NativeStaticBackend(lock, lambda *args: send(*args), push_native, native_report)
backend = razer_backend
backend_revision = time.time_ns() // 1_000_000
stream_enabled = threading.Event()
stream_enabled.set()


def check_revision(revision):
    if revision is not None and revision != backend_revision:
        raise ValueError("The lighting backend changed. Try again.")


def set_backend(enabled):
    global backend, backend_revision
    if type(enabled) is not bool:
        raise ValueError("Native static LAN control must be on or off.")
    with lock:
        selected = native_backend if enabled else razer_backend
        if backend is selected:
            return
        previous, was_paused = {key: dict(s) for key, s in st.items()}, paused.copy()
        original = backend
        backend = selected
        reset = dict(effect="solid", colors=[GOLD], bulbs=None, animation=None, scene=None, on=True)
        for key, s in st.items():
            s.update(reset, error=None, transmission=None)
            paused.discard(key)
            s["frame"] = render(s, 0, capability(key)["bulbs"])
        if not save():
            backend = original
            for key, fields in previous.items():
                st[key].clear()
                st[key].update(fields)
            paused.update(was_paused)
            raise ValueError("Could not save the backend selection. Check the saved-state file is writable.")
        native_backend.cancel()
        backend_revision += 1
        if backend.capabilities["streaming"]:
            stream_enabled.set()
        else:
            stream_enabled.clear()
        observed.clear()
        for key, s in st.items():
            if device_capabilities(key)["lighting"]:
                try:
                    push(key, dict(reset, brightness=s["brightness"]), remember=False, persist=False, force=True, sync=True)
                except (OSError, ValueError) as e:
                    s["error"] = f"Backend switch: {e}"


def undo_index(key):
    return next((i for i in range(len(st[key]["history"]) - 1, -1, -1)
                 if not backend.capabilities["explicit_apply"] or
                 st[key]["history"][i]["effect"] in capability(key)["effects"]), None)


def undo(key, *, persist=True):
    with lock:
        index = undo_index(key)
        if index is None:
            raise ValueError("Nothing to undo.")
        prev = {k: v for k, v in st[key]["history"][index].items() if k not in ("on", "brightness")}
        push(key, prev, remember=False, persist=False)
        st[key]["history"].pop(index)
        if persist:
            save()


def stream_frame(key, t):
    with lock:
        s = st.get(key)
        if not s or not capability(key)["razer"] or not s["on"] or key in paused or resting:
            return
        try:
            sku = (lights.get(key) or found.get(key) or {}).get("sku")
            s["frame"] = [[int(v) for v in c] for c in render(s, t, capability(key)["bulbs"])]
            razer(key, razer_frame(dim(chroma_gamma(s["frame"], GAMMA.get(sku)), s["brightness"])))
        except Exception as e:  # one bad frame or network blip must not kill the stream
            s["error"] = f"stream: {e}"


def streamer():
    t = time.time()
    while True:
        stream_enabled.wait()
        t = max(t + 1 / FPS, time.time() - 1)  # fixed 1/12 s ticks, so frames do not drift late; resync after a stall
        if backend.capabilities["streaming"]:
            for key in list(st):
                stream_frame(key, t)
        time.sleep(max(0, t + 1 / FPS - time.time()))


def clean_location(lat, lon):
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):  # also rejects NaN
        raise ValueError("Latitude goes from -90 to 90 and longitude from -180 to 180.")
    return [round(lat, 2), round(lon, 2)]  # about 1 km: plenty for sunset, no need to keep more


def sunset(day, where=None):
    """Local sunset on a date (NOAA approximation, about a minute off). None until a location is set."""
    if not (where or location):
        return None
    lat, lon = where or location
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = 0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
    x = math.cos(math.radians(90.833)) / (math.cos(math.radians(lat)) * math.cos(dec)) - math.tan(math.radians(lat)) * math.tan(dec)
    ha = math.degrees(math.acos(max(-1.0, min(1.0, x))))  # clamped: near the poles the sun may not set at all
    utc_min = 720 - 4 * (lon - ha) - eq
    base = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=utc_min)
    return base.astimezone().replace(tzinfo=None)


def when(spec, day):
    """'sunset', 'sunset+30', 'sunset-15' or 'HH:MM' -> local datetime on that day (None if unset)."""
    if not spec:
        return None
    if spec.startswith("sunset"):
        s = sunset(day)
        return s and s + dt.timedelta(minutes=int(spec[6:] or 0))
    h, m = map(int, spec.split(":"))
    return dt.datetime(day.year, day.month, day.day, h, m)


def clean_time(spec, location_set=None):
    """'HH:MM', 'sunset', 'sunset+30' or 'sunset-15' (up to 120 min either way) -> normalized spec."""
    spec = str(spec).strip().lower().replace(" ", "")
    try:
        if spec.startswith("sunset"):
            m = int(spec[6:] or 0)
        else:
            h, m = map(int, spec.split(":"))
    except ValueError:
        raise ValueError('time must be "HH:MM" or "sunset", "sunset+30", "sunset-15"') from None
    if spec.startswith("sunset"):
        if not (location is not None if location_set is None else location_set):
            raise ValueError("Add your location first, so the app knows when sunset is.")
        if not -120 <= m <= 120:
            raise ValueError("Sunset can move up to 120 minutes either way.")
        return f"sunset{m:+d}" if m else "sunset"
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("time must be HH:MM")
    return f"{h:02d}:{m:02d}"


def clean_timer(t, old=None, strict=True, saved=None, location_set=None):
    """A timer from the page or Claude, patched onto old (keeps old's id). strict: its theme must exist now."""
    if not isinstance(t, dict) or set(t) - {"id", "time", "action", "days", "enabled", "theme"}:
        raise ValueError("Send a timer as {time, action, days, enabled, theme}.")
    t = dict(old or {}, **t)
    if t.get("action") not in ("on", "off"):
        raise ValueError('A timer\'s action is "on" or "off".')
    if not t.get("time"):
        raise ValueError("Pick a time.")
    if type(t.get("enabled", True)) is not bool:
        raise ValueError("enabled must be true or false.")
    theme = t.get("theme") if t["action"] == "on" else None  # an off timer has no look
    if theme is not None and (not isinstance(theme, str) or strict and theme not in (themes if saved is None else saved) and theme not in BUILTIN):
        raise ValueError("Pick one of your themes or presets, or keep the last look.")
    out = {"id": str((old or {}).get("id") or os.urandom(4).hex()), "time": clean_time(t["time"], location_set), "action": t["action"],
           "days": clean_days(t.get("days")), "enabled": t.get("enabled", True)}
    return out | ({"theme": theme} if theme else {})


def change_timers(scheds, keys, add=(), edit=(), delete=(), saved=None, location_set=None):
    """Add timers, patch them by id and delete them by id on these lights, in scheds only. Raises before a bad change."""
    if not all(isinstance(x, (list, tuple)) for x in (add, edit, delete)):
        raise ValueError("add, edit and delete must be lists.")
    def check_theme(key, timer, old=None):
        theme = timer.get("theme")
        if theme and theme != (old or {}).get("theme") and backend.capabilities["explicit_apply"]:
            presets = themes if saved is None else saved
            validate_settings(key, presets.get(theme, BUILTIN.get(theme)))
        return timer

    hit = set()
    for k in keys:
        before = scheds[k]["timers"]
        ts = scheds[k]["timers"] = [t for t in before if t["id"] not in delete]
        hit |= {t["id"] for t in before} & set(delete)
        for patch in edit:
            for j, t in enumerate(ts):
                if isinstance(patch, dict) and t["id"] == patch.get("id"):
                    ts[j] = check_theme(k, clean_timer(patch, t, saved=saved, location_set=location_set), t)
                    hit.add(t["id"])
        ts += [check_theme(k, clean_timer(t, saved=saved, location_set=location_set)) for t in add]
        if len(ts) > MAX_TIMERS:
            raise ValueError(f"{lights[k]['name']} can have up to {MAX_TIMERS} timers. Delete one first.")
    if ({p.get("id") if isinstance(p, dict) else p for p in edit} | set(delete)) - hit:
        raise ValueError("That timer is gone. Reload the page.")


def migrate(v):
    """A saved schedule -> {"use", "timers"}. Old saves had one on and one off time sharing days (none = every day)."""
    timers = v.get("timers")
    if timers is None:
        try:
            days = clean_days(v.get("days"))
        except (ValueError, TypeError):
            days = None
        timers = [{"id": a, "time": v[a], "action": a, "days": days} for a in ("on", "off") if v.get(a)]
    out = []
    for t in timers[:MAX_TIMERS]:
        try:
            out.append(clean_timer(t, t, strict=False, location_set=True))  # a theme deleted since then just means the last look
        except (ValueError, TypeError):
            pass  # skip a broken timer, keep the rest
    return {"use": v.get("use") is not False, "timers": out}  # saved before the switch: on


def clean_days(days):
    """None -> every day; else a list of weekday numbers, 0 = Monday .. 6 = Sunday (Python's weekday())."""
    if days is None:
        return list(range(7))
    if not isinstance(days, list) or not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6 for d in days):
        raise ValueError("days must be weekday numbers from 0 (Monday) to 6 (Sunday)")
    if not days:
        raise ValueError("Pick at least one day.")
    return sorted(set(days))


def due(timers, t, at):
    """Does timer t count on at's day? An off before every on timer that day ends the evening that began the day before."""
    day = at.date()
    ons = [o for o in (when(x["time"], day) for x in timers if x["action"] == "on") if o]
    if t["action"] == "off" and ons and at < min(ons):
        day -= dt.timedelta(days=1)
    return day.weekday() in t["days"]


def next_run(timers, now):
    """(when, timer) for the next enabled timer within a week, or None."""
    runs = [(at, t) for t in timers if t["enabled"] for d in range(8)
            if (at := when(t["time"], now.date() + dt.timedelta(days=d))) and at > now and due(timers, t, at)]
    return min(runs, key=lambda r: r[0], default=None)


fired = set()  # (light, timer id, local date), including the repeated DST hour


def schedule_tick(last, now):
    with lock:
        fired.intersection_update({x for x in fired if x[2] >= now.date() - dt.timedelta(days=1)})
        runs = []
        day = last.date() - dt.timedelta(days=1)  # sunset offsets can spill into a neighboring date
        while day <= now.date() + dt.timedelta(days=1):
            for k, sc in schedule.items():
                if not sc["use"]:
                    continue
                for t in sc["timers"]:
                    at = t["enabled"] and when(t["time"], day)
                    occurrence = (k, t["id"], day)
                    if at and last < at <= now and due(sc["timers"], t, at) and occurrence not in fired:
                        runs.append((at, k, t, occurrence))
            day += dt.timedelta(days=1)
        for at, k, t, occurrence in sorted(runs, key=lambda r: r[0]):
            fired.add(occurrence)
            p = {"on": t["action"] == "on"}
            if t.get("theme"):
                p = dict(themes.get(t["theme"]) or BUILTIN.get(t["theme"]) or {}, **p)
            try:
                if backend.capabilities["explicit_apply"]:
                    push(k, p, force=bool(t.get("theme")), sync=True)
                else:
                    push(k, p)
            except UnsupportedOperation:
                pass  # leave disabled timers intact so they can resume on a compatible backend
            except (OSError, ValueError) as e:
                st[k]["error"] = f"schedule: {e}"


def schedule_loop():
    last = dt.datetime.now()
    while True:
        time.sleep(20)
        now = dt.datetime.now()
        schedule_tick(last, now)
        last = now


def rediscover_loop():
    while True:
        time.sleep(120)
        try:
            if backend.capabilities["streaming"]:
                discover()
        except OSError:
            pass


def launcher_config():
    try:
        return json.loads((update.HERE / ".launcher.json").read_text())
    except (OSError, ValueError):
        return {}  # Docker or a plain checkout: GitHub's own release URLs


def update_loop():
    """Finds a new release once a day, and right away when the app is opened; installing waits for the Update button."""
    while True:
        opened = update.HERE / ".check-update"
        force = opened.exists()
        opened.unlink(missing_ok=True)
        try:
            update.find(launcher_config(), force)
        except Exception:
            pass  # logged; tries again in an hour
        time.sleep(60)


def reconnect(key, *, revision=None):
    """Re-send power, brightness and per-bulb mode (after a power cut or a router change). Run discover() first."""
    with lock:
        check_revision(revision)
        revision = backend_revision
        state = st[key]
        before = look(state)
        if backend.capabilities["explicit_apply"]:
            if device_capabilities(key)["lighting"]:
                push(key, before, remember=False, force=True, sync=True)
            return
        settings = light_settings(key, before)
        if settings["effect"] != "scene":
            settings["scene"] = None
        cap = capability(key)
        device = lights[key]
        was_paused = key in paused

    def current():
        return (revision == backend_revision and not resting and st.get(key) is state
                and look(state) == before and capability(key) == cap and (key in paused) == was_paused)

    effect = settings["effect"]
    commands = ([("ptReal", {"command": scene_packets(device, settings["scene"])})] if effect == "scene"
                else razer_controls(settings, before, cap["razer"]))
    for cmd, data in commands:
        if not send(key, cmd, data, current=current):
            with lock:
                check_revision(revision)
            return
    with lock:
        check_revision(revision)
        if not current():
            return
        if effect in ("scene", "white"):
            paused.add(key)
        else:
            paused.discard(key)
        if effect != "scene":
            state.update(settings)
            state["frame"] = [[int(v) for v in c] for c in render(state, time.time(), cap["bulbs"])]
        state["error"] = None
        save()
        before = look(state)
        was_paused = key in paused
    if settings["on"] and cap["razer"] and not was_paused:
        if not send(key, "razer", {"pt": ARM_PT}, current=current):
            with lock:
                check_revision(revision)


resting = False  # the Mac is going to sleep or the app is quitting: no stream until resume()


def rest():
    """Before sleep or quit. A light that loses the stream falls back to whatever Govee Home last set, so streaming
    lights end per-bulb mode on their main color, and off lights are told off again."""
    global resting
    with lock:
        resting = True
        if backend.capabilities["explicit_apply"]:
            for key in native_backend.pending:
                st[key]["transmission"] = None
            native_backend.cancel()
            return
        for k, s in list(st.items()):
            if k in paused or s["effect"] == "scene" or s["on"] and not capability(k)["razer"]:
                continue  # white, outside changes, Govee scenes and one-color lights already hold their own look
            try:
                if s["on"]:
                    send(k, "colorwc", {"color": dict(zip("rgb", dim([s["colors"][0]], s["brightness"])[0])), "colorTemInKelvin": 0})
                else:
                    send(k, "turn", {"value": 0})
            except (OSError, KeyError):
                pass


def resume():
    global resting
    resting = False
    wake()


def watch_sleep():
    """macOS only: rest() when the Mac is about to sleep, resume() after it wakes. IOKit power notifications via ctypes."""
    import ctypes, ctypes.util
    iokit, cf = (ctypes.CDLL(ctypes.util.find_library(n)) for n in ("IOKit", "CoreFoundation"))
    CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint32, ctypes.c_void_p)
    iokit.IORegisterForSystemPower.restype = ctypes.c_uint
    iokit.IORegisterForSystemPower.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), CB, ctypes.POINTER(ctypes.c_uint)]
    iokit.IONotificationPortGetRunLoopSource.restype = ctypes.c_void_p
    iokit.IONotificationPortGetRunLoopSource.argtypes = [ctypes.c_void_p]
    iokit.IOAllowPowerChange.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p] * 3
    root = []

    def on_power(_ref, _service, msg, arg):
        if msg == 0xE0000280:  # kIOMessageSystemWillSleep: about 30 s to finish before the Mac sleeps
            try:
                rest()
            finally:
                iokit.IOAllowPowerChange(root[0], arg)
        elif msg == 0xE0000270:  # kIOMessageCanSystemSleep
            iokit.IOAllowPowerChange(root[0], arg)
        elif msg == 0xE0000300:  # kIOMessageSystemHasPoweredOn: give Wi-Fi a moment to come back
            threading.Timer(5, resume).start()

    callback, port, notifier = CB(on_power), ctypes.c_void_p(), ctypes.c_uint()
    root.append(iokit.IORegisterForSystemPower(None, ctypes.byref(port), callback, ctypes.byref(notifier)))
    if not root[0]:
        print("sleep watch: could not register")
        return
    cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), iokit.IONotificationPortGetRunLoopSource(port), ctypes.c_void_p.in_dll(cf, "kCFRunLoopDefaultMode"))
    cf.CFRunLoopRun()


def parse_scan(raw, sender=None):
    """One LAN scan reply -> (device id, ip, model), or None if it is not a usable Govee reply."""
    try:
        d = json.loads(raw)["msg"]["data"]
        # Some firmware leaves "ip" out of the reply (H6056, Wi-Fi 1.00.16); the packet's sender is the light.
        dev, addr, sku = str(d["device"]), str(d.get("ip") or sender or ""), str(d.get("sku") or "Govee")[:20]
        if not 0 < len(dev) <= 64 or not ipaddress.ip_address(addr).is_private:  # never stream to the internet
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return dev, addr, sku


def discover():
    """Ask every Govee light with LAN Control on to answer; keep saved lights' IPs current (DHCP can change them)."""
    global found
    with scan_lock:
        if DRY:
            replies = [(json.dumps({"msg": {"cmd": "scan", "data": {"device": f"AA:BB:CC:DD:EE:FF:{0x1A + i:02X}:{0x2B + i:02X}",
                                                                    "ip": f"192.168.0.{20 + i}", "sku": FAKE_SKUS[i % len(FAKE_SKUS)]}}}), None) for i in range(FAKE)]
        else:
            lan_gate()
            replies = []
            r = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            r.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):  # not on Windows
                r.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            try:
                r.bind(("", 4002))
            except OSError:
                r.close()
                raise
            r.settimeout(0.5)
            m = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            msg = json.dumps({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}).encode()
            end = time.time() + 3
            failed = None
            try:
                while time.time() < end:
                    try:
                        m.sendto(msg, ("239.255.255.250", 4001))
                        replies.append(r.recvfrom(4096))
                    except socket.timeout:
                        pass
                    except OSError as e:
                        failed = e
            finally:
                r.close(); m.close()
            if not replies and getattr(failed, "errno", None) == errno.EHOSTUNREACH:
                raise failed  # blocked, not empty: say so instead of "no lights found"
        seen = {}
        for raw, sender in replies:
            got = parse_scan(raw, sender and sender[0])
            if got:
                seen[got[0]] = {"ip": got[1], "sku": got[2]}
        found = seen
    with lock:
        moved = [k for k in lights if k in seen and lights[k]["ip"] != seen[k]["ip"]]
        for k in moved:
            native_backend.sent.pop(k, None)
            lights[k]["ip"] = seen[k]["ip"]
        if moved:
            save()
    return seen


def ok_bulbs(n):
    return n is None or type(n) is int and 1 <= n <= N


def save_lights(items):
    """Setup and rename: [{"id", "name", "bulbs"?}, ...]. New ids must come from the last scan."""
    if not isinstance(items, list) or not 0 < len(items) <= 50:
        raise ValueError("Pick at least one light.")
    named = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("send each light as {id, name}")
        dev, name = str(it.get("id", "")), " ".join(str(it.get("name", "")).split())[:MAX_NAME]
        if dev not in lights and dev not in found:
            raise ValueError("That light is no longer on the network. Tap Scan again.")
        if not name:
            raise ValueError("Give each light a name.")
        if not ok_bulbs(it.get("bulbs")):
            raise ValueError(f"Bulbs must be a whole number from 1 to {N}.")
        named.append((dev, name, it.get("bulbs")))
    new = []
    with lock:
        for dev, name, bulbs in named:
            if dev in lights:
                lights[dev]["name"] = name
                if bulbs and bulbs != capability(dev)["bulbs"] and capability(dev)["razer"]:
                    lights[dev]["bulbs"] = bulbs
                    try:
                        st[dev].update(light_settings(dev, look(st[dev])))
                    except ValueError:  # an animation block longer than the new strip
                        st[dev].update(light_settings(dev, dict(look(st[dev]), effect="solid", animation=None)))
                    st[dev]["frame"] = [[0, 0, 0]] * bulbs
            else:
                add_light(dev, name, found[dev]["sku"], found[dev]["ip"], bulbs)
                new.append(dev)
        save()
        if backend.capabilities["streaming"]:
            for dev in new:  # show the stream right away
                push(dev, {"on": True, "brightness": st[dev]["brightness"]})


def set_fav_scene(scene, on):
    """Star or unstar a Govee scene by name; newest favorite first."""
    if not isinstance(scene, str) or not 0 < len(scene) <= 80 or type(on) is not bool:
        raise ValueError("Pick a scene to favorite.")
    with lock:
        if scene in fav_scenes:
            fav_scenes.remove(scene)
        if on:
            fav_scenes.insert(0, scene)
            del fav_scenes[200:]
        save()


def set_extra_dim(enabled):
    """Settings switch: let brightness go under 1%. Turning it off puts lights under 1% back at 1%."""
    global extra_dim
    if type(enabled) is not bool:
        raise ValueError("Extra dim must be on or off.")
    with lock:
        extra_dim = enabled
        save()
        if not enabled:
            for k, s in st.items():
                if s["brightness"] < 1 and device_capabilities(k)["lighting"]:
                    push(k, {"brightness": 1}, remember=False)


def set_try_untested(enabled):
    """Enable unverified profiles for the active backend using the shared preference."""
    global try_untested
    if type(enabled) is not bool:
        raise ValueError("Try untested models must be on or off.")
    with lock:
        if enabled == try_untested:
            return
        try_untested = enabled
        if backend.capabilities["explicit_apply"]:
            if not save():
                try_untested = not enabled
                raise ValueError("Could not save Try untested models.")
            for key, s in st.items():
                profile = native_profile(key)
                if profile and not profile.verified:
                    native_backend.cancel(key)
                    s.update(transmission=None, error=None, frame=render(s, 0, capability(key)["bulbs"]))
            return
        changed = [k for k, d in lights.items() if d.get("sku") in UNTESTED]
        for k in changed:  # the light gains or loses its bulbs, like a new bulb count in setup
            try:
                st[k].update(light_settings(k, look(st[k])))
            except ValueError:  # an animation block longer than the new strip
                st[k].update(light_settings(k, dict(look(st[k]), effect="solid", animation=None)))
            st[k]["frame"] = [[0, 0, 0]] * capability(k)["bulbs"]
        save()
        revision = backend_revision
        active = [k for k in changed if st[k]["on"] and k not in paused]
    for k in active:
        try:
            reconnect(k, revision=revision)
        except (KeyError, ValueError):
            continue  # removed or superseded
        except OSError as e:
            with lock:
                if revision == backend_revision and k in st:
                    st[k]["error"] = f"reconnect: {e}"


def forget_light(dev):
    with lock:
        if dev not in lights:
            raise ValueError("That light was removed. Reload the page.")
        native_backend.cancel(dev)
        for d in (lights, st, schedule, outside, observed, command_at, sent_at):
            d.pop(dev, None)
        paused.discard(dev)
        save()


def govee_result(raw):
    if not isinstance(raw, dict):
        raise ValueError("Govee sent an unreadable response. Try refreshing again.")
    code = raw.get("code")
    if code in (401, 403):
        raise ValueError("Govee rejected the API key. Check it in the Govee Home app and try again.")
    if code == 429:
        raise ValueError("Govee's request limit was reached. Wait a minute, then refresh.")
    if code != 200:
        raise ValueError("Govee could not read this device. Try refreshing again later.")
    return raw


def govee_read(key, endpoint, device=None):
    # An explicit allowlist keeps this client read-only, including its POST queries.
    if endpoint not in ("user/devices", "device/scenes", "device/diy-scenes"):
        raise ValueError("Only Govee read queries are allowed.")
    if DRY:
        if not SAMPLE:
            raise ValueError("Dry mode does not contact Govee. Use saved samples to test imports.")
        raw = json.loads((HERE / "samples/govee.json").read_text())
        return govee_result(raw[endpoint.split("/")[-1]])
    body = None if device is None else json.dumps({"requestId": str(time.time_ns()),
             "payload": {"sku": device["sku"], "device": device["device"]}}).encode()
    req = request.Request("https://openapi.api.govee.com/router/api/v1/" + endpoint, data=body,
                          headers={"Govee-API-Key": key, "Content-Type": "application/json"})
    # Do not forward the secret to redirect destinations, even if Govee redirects.
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with request.build_opener(NoRedirect).open(req, timeout=8) as response:
            return govee_result(json.loads(response.read(2_000_001)))
    except error.HTTPError as e:
        govee_result({"code": e.code})
    except (OSError, ValueError) as e:
        if isinstance(e, ValueError) and str(e).startswith("Govee"):
            raise
        raise ValueError("Cannot reach Govee. Check this computer's internet connection and refresh again.") from None


def parse_devices(raw):
    data = govee_result(raw).get("data")
    if not isinstance(data, list) or any(not isinstance(d, dict) or not isinstance(d.get("device"), str)
          or not isinstance(d.get("sku"), str) or not isinstance(d.get("capabilities", []), list) for d in data):
        raise ValueError("Govee sent an unreadable device list. Try refreshing again.")
    return [d for d in data if d.get("type", "devices.types.light") == "devices.types.light"]


def parse_scenes(capabilities):
    scenes = []
    if not isinstance(capabilities, list):
        raise ValueError("Govee sent an unreadable scene list. Try refreshing again.")
    for cap in capabilities:
        if not isinstance(cap, dict) or cap.get("instance") not in ("lightScene", "diyScene", "snapshot"):
            continue
        params = cap.get("parameters") or {}
        options = params.get("options") if isinstance(params, dict) else None
        if options is None:
            continue
        if not isinstance(options, list):
            raise ValueError("Govee sent an unreadable scene list. Try refreshing again.")
        for option in options:
            if isinstance(option, dict) and isinstance(option.get("name"), str) and "value" in option:
                row = {"name": option["name"][:120], "instance": cap["instance"], "value": option["value"]}
                if row not in scenes:
                    scenes.append(row)
    return scenes


def import_devices(key):
    global govee_key, govee_devices, govee_read_at
    if not isinstance(key, str) or not key.strip() or len(key) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in key.strip()):
        raise ValueError("Paste the API key from Govee Home → Profile → Settings → Apply for API key.")
    with govee_lock:
        if time.monotonic() - govee_read_at < 60:
            raise ValueError("Wait a minute before refreshing Govee again.")
        govee_read_at = time.monotonic()
        devices = parse_devices(govee_read(key.strip(), "user/devices"))
        with lock:
            previous = govee_key
            govee_key = key.strip()
            if not save():
                govee_key = previous
                raise ValueError("Cannot save the API key. Check that state.json is writable and try again.")
        govee_devices = devices
        govee_cache.clear()
    return {"ok": True, "count": len(devices)}


def imported_scenes(dev):
    with govee_lock:
        if not govee_key:
            return {"scenes": [], "note": "Connect your Govee account to read scene names."}
        if dev not in lights:
            raise ValueError("Pick one saved light to read its Govee scenes.")
        cached = govee_cache.get(dev)
        if cached and time.monotonic() - cached[0] < 60:
            return cached[1]
        device = next((d for d in govee_devices if d["device"].upper() == dev.upper()), None)
        if device is None:
            return {"scenes": [], "note": "Open Settings and tap Refresh Govee to load this light's scenes."}
        scenes, notes = parse_scenes(device.get("capabilities", [])), []
        for endpoint in ("device/scenes", "device/diy-scenes"):
            try:
                raw = govee_read(govee_key, endpoint, device)
                payload = raw.get("payload")
                more = parse_scenes(payload.get("capabilities") if isinstance(payload, dict) else None)
                scenes.extend(row for row in more if row not in scenes)
            except ValueError as e:
                notes.append(str(e))
        result = {"scenes": scenes, "note": " ".join(dict.fromkeys(notes))}
        govee_cache[dev] = (time.monotonic(), result)
        return result


def parse_status(raw):
    try:
        msg = json.loads(raw)["msg"]
        value = msg["data"]["onOff"]
        return bool(value) if msg["cmd"] == "devStatus" and type(value) is int and value in (0, 1) else None
    except (ValueError, KeyError, TypeError):
        return None


def repeated_changes(events):
    """One warning per power/time cluster, across distinct local dates (within three minutes)."""
    warnings = []
    samples = [(dt.datetime.fromisoformat(e["at"]), e["on"]) for e in events]
    samples = [(at.date(), at.hour * 60 + at.minute, power) for at, power in samples]
    buckets = {}
    for day, minute, power in samples:
        buckets.setdefault((power, minute), set()).add(day)
    counts = {(power, minute): len(set().union(*(buckets.get((power, (minute + offset) % 1440), set())
                                               for offset in range(-3, 4)))) for power, minute in buckets}
    covered = set()
    for day, minute, power in samples:
        if counts[power, minute] >= 2 and (power, minute) not in covered:
            warnings.append({"on": power, "minute": minute, "days": counts[power, minute]})
            covered.update((power, (minute + offset) % 1440) for offset in range(-6, 7))
    return warnings


def observe_power(dev, power, now, stamp):
    with lock:
        if not backend.capabilities["streaming"] or dev not in st:
            return
        previous = observed.get(dev)
        observed[dev] = (power, stamp)
        if previous is None or stamp - previous[1] > 30:
            if st[dev]["on"] != power:
                paused.add(dev)
                st[dev]["on"] = power
                save()
            return  # first reading or a long gap gives no reliable change time
        if stamp - command_at.get(dev, -1000) < 20:
            return
        if power == previous[0]:
            if st[dev]["on"] != power:
                paused.add(dev)
                st[dev]["on"] = power
                save()
            return
        if previous[1] <= command_at.get(dev, -1000):
            return
        events = outside.setdefault(dev, [])
        cutoff = (now - dt.timedelta(days=35)).isoformat()
        events[:] = [e for e in events if e["at"] >= cutoff][-499:]
        events.append({"at": now.isoformat(timespec="seconds"), "on": power})
        paused.add(dev)
        st[dev]["on"] = power
        st[dev]["frame"] = [[0, 0, 0]] * capability(dev)["bulbs"]
        save()


def statuses(addrs):
    """Ask each address for devStatus; yield (ip, on) as replies come in, for up to 2 seconds."""
    lan_gate()
    left = set(addrs)
    with scan_lock:  # scans and devStatus share the reply port
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as r:
            r.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            r.bind(("", 4002)); r.settimeout(0.5)
            for addr in left:
                r.sendto(b'{"msg":{"cmd":"devStatus","data":{}}}', (addr, 4003))
            end = time.monotonic() + 2
            while left and time.monotonic() < end:
                try:
                    raw, addr = r.recvfrom(4096)
                    power = parse_status(raw)
                    if addr[0] in left and power is not None:
                        left.discard(addr[0])
                        yield addr[0], power
                except socket.timeout:
                    pass


def status_loop():
    while True:
        if not DRY and backend.capabilities["streaming"]:
            try:
                targets = {d["ip"]: dev for dev, d in list(lights.items())}
                for addr, power in statuses(targets):
                    observe_power(targets[addr], power, dt.datetime.now(), time.monotonic())
            except OSError:
                pass  # missing samples cannot establish a timed power change
        time.sleep(5)


def flash(dev, step=0.35, *, revision=None):
    """Blink a found or saved light 3 times (about 2 s) so the user can see which one it is, then put it back."""
    if dev not in lights and dev not in found:
        raise ValueError("That light is no longer on the network. Tap Scan again.")
    with lock:
        check_revision(revision)
        require("identify")
        revision = backend_revision
        if dev in flashing:
            return False  # already blinking: a second tap does nothing
        flashing.add(dev)
    try:
        if dev in lights:
            was_on = st[dev]["on"]
        else:  # not saved yet, so only the light knows if it is on
            addr = found[dev]["ip"]
            was_on = True if DRY else dict(statuses([addr])).get(addr)
            if was_on is None:
                raise ValueError("That light didn't answer. Check it has power, then try again.")
        for i in range(6):  # off, on, off, on, off, on (or the reverse), ending as it started
            with lock:
                check_revision(revision)
                send(dev, "turn", {"value": int(was_on == (i % 2 == 1))})
            time.sleep(step)
        with lock:
            check_revision(revision)
            if was_on and dev in lights and dev not in paused:
                razer(dev, ARM)  # back into per-bulb mode after power on, so the stream shows again
        return True
    finally:
        with lock:
            flashing.discard(dev)


def clip(p):
    """Small looping preview, rendered by the same code that drives the lights."""
    p = dict(DEFAULT, **p)
    return [[[int(v) for v in c] for c in render(p, f / 12, 24)] for f in range(36)]


def previews():
    return {"groups": [["Presets", [[n, p, clip(p)] for n, p in PRESETS]]],
            "effects": {e: clip({"effect": e}) for e in EFFECTS if e not in ("paint", "custom")}}


def theme_list():
    with lock:
        items = list(themes.items())
    return [[n, p, clip(p)] for n, p in items]


def save_theme(name, p, *, persist=True):
    name = " ".join(str(name).split())[:40]
    if not name:
        raise ValueError("Give the theme a name.")
    with lock:
        if name not in themes and len(themes) >= MAX_THEMES:
            raise ValueError(f"You can keep up to {MAX_THEMES} themes. Delete one first.")
        previous = themes.get(name)
        themes[name] = {k: v for k, v in clean(dict(p)).items() if k != "on"}
        if persist and not save():
            if previous is None:
                themes.pop(name)
            else:
                themes[name] = previous
            raise ValueError("Could not save the theme. Check the saved-state file is writable.")


def disconnect_govee():
    global govee_key, govee_devices
    with govee_lock:
        with lock:
            previous = govee_key
            govee_key = ""
            if not save():
                govee_key = previous
                raise ValueError("Cannot remove the key. Check the saved-state file is writable and try again.")
        govee_devices = []
        govee_cache.clear()


def ask_keys(selected):
    if selected == "all":
        return list(lights)
    return [selected] if isinstance(selected, str) and selected in lights else []


ASK = """Govee controller. JSON only: {"say":"short reply or one clarification question","actions":[]}, max 16 actions. Unclear: ask, no actions. say only what the actions really change. Only requested changes; no code. No lights: questions, themes and location still work; explain when a light is needed. target=light id|selected|all (default selected); never guess a missing selection. Schedule asks about all/every timers, or timers named by theme or time that exist on other lights, target every light that has them, and say which lights changed.
Actions:
{"type":"set","settings":{}} optional fields: on bool, brightness 1-100 (0-1 = extra dim, below the light's lowest step; only when context extra_dim is true, else turn it on first with extra_dim), effect, colors 1-6 RGB integer triples 0-255, speed .05-5, amount .05-1, bulbs light's slot count RGBs (a shorter list repeats along the light) or null, animation or null. Effects: wave, smoothwave (slow), shimmer, twinkle, comet, fire, aurora, solid, pattern, chase (color blocks moving along; amount sets bulbs per color: under .17 = 1, .3 = 2, .5 = 4), march (colors in order, one per bulb, stepping along), breathe, rainbow, paint, custom. effect white + kelvin 2000-9000 (2700 warm, 4000 neutral, 6500 cool) = the light's real white LEDs, still, any light; use it for warm/cool/true white. razer=false supports only power, brightness, one solid color, white and timers.
custom animation={"frames":[{"pattern":[RGB,...],"duration":seconds,"fade":0..1}],"shift":integer,"motion":"forward|center|outward","block":integer}. 1-16 frames, 1..bulbs colors/pattern repeated, duration 1/12..60s, fade at end toward next shifted frame; shift -bulbs..bulbs each frame; block 1..bulbs per color. Loop; speed multiplies playback, so send speed 1 with a new custom animation. Prefer short custom patterns for new effects. Slow police: red/blue pattern, block half bulbs, shift half bulbs, duration 2. center moves inward.
{"type":"paint","indices":[0,1],"color":[r,g,b]} zero based: user-visible bulb 1 is index 0. Use paint for one bulb; leave all other bulbs/lights unchanged. Use supplied light ids/names and per-light capabilities; never assume two lights or group neighboring bulbs.
{"type":"save_theme","name":"name","settings":{}} creates from DEFAULT + settings without a light; omit settings to save target's resulting look (one look required). {"type":"apply_theme","name":"theme or preset"} restores saved settings including brightness; presets keep brightness. {"type":"rename_theme","name":"old","new":"new"}, {"type":"delete_theme","name":"name"}.
{"type":"schedule","schedule":{"add":[{"time":"HH:MM|sunset|sunset-20","action":"on|off","days":[5,6],"theme":"name","enabled":true}],"edit":[{"id":"id","enabled":false}],"delete":["id"],"use":true}} optional keys; edit=id+changes. Mon=0..Sun=6, default daily; sunset offset +/-120min, requires location to run. theme/preset on timers only; omit=last look. Max 10 timers/light. use=master switch: no timer runs while false; set true whenever the user wants timers on or running, else keep. Never changes lights now. Midnight off ends the preceding on-night; use same days as on.
{"type":"location","lat":number,"lon":number} only user-provided coordinates; ask if unknown. {"type":"rename_light","name":"name"}, {"type":"undo"}, {"type":"flash"}, {"type":"reconnect"}, {"type":"forget_light"}, {"type":"scan"}, {"type":"save_lights","lights":[{"id":"discovered id","name":"name"}]}. Setup/network/account actions must be alone; scan then let user choose discovered lights.
{"type":"govee_refresh"}, {"type":"govee_disconnect"}, {"type":"govee_scenes"}, {"type":"ask_use","use":false}, {"type":"extra_dim","use":true} (Settings switch; off puts lights under 1% back at 1%), {"type":"clear_chat"}. Enter account keys in page; browser location/QR/preview/help are page controls. Keep brightness for other edits unless asked. Names max 30 light/40 theme. Chat expires in 5 min."""
CHAT_TTL, CHAT_TURNS = 1200, 6
chat = {"at": 0.0, "turns": []}  # short memory for follow-ups; forgotten after 20 quiet minutes so each ask stays cheap
ASK_SCHEMA = json.dumps({
    "type": "object", "required": ["say", "actions"], "additionalProperties": False,
    "$defs": {
        "rgb": {"type": "array", "minItems": 3, "maxItems": 3,
                "items": {"type": "integer", "minimum": 0, "maximum": 255}},
        "pattern": {"type": "array", "minItems": 1, "maxItems": N, "items": {"$ref": "#/$defs/rgb"}},
    },
    "properties": {
        "say": {"type": "string"},
        "actions": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["type"], "properties": {
            "type": {"type": "string", "enum": ["set", "paint", "save_theme", "apply_theme", "rename_theme",
                "delete_theme", "schedule", "location", "rename_light", "undo", "flash", "reconnect", "forget_light",
                "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat"]},
            "target": {"type": "string"},
            "color": {"$ref": "#/$defs/rgb"},
            "indices": {"type": "array", "minItems": 1, "maxItems": N,
                        "items": {"type": "integer", "minimum": 0, "maximum": N - 1}},
            "settings": {"type": "object", "additionalProperties": False, "properties": {
                "on": {"type": "boolean"},
                "brightness": {"type": "number", "minimum": 0, "maximum": 100},
                "speed": {"type": "number", "minimum": .05, "maximum": 5},
                "amount": {"type": "number", "minimum": .05, "maximum": 1},
                "effect": {"type": "string", "enum": [*EFFECTS, "white"]},
                "kelvin": {"type": "integer", "minimum": 2000, "maximum": 9000},
                "colors": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"$ref": "#/$defs/rgb"}},
                "bulbs": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/pattern"}]},
                "animation": {"anyOf": [{"type": "null"}, {"type": "object", "required": ["frames"], "additionalProperties": False, "properties": {
                    "shift": {"type": "integer", "minimum": -N, "maximum": N},
                    "motion": {"type": "string", "enum": ["forward", "center", "outward"]},
                    "block": {"type": "integer", "minimum": 1, "maximum": N},
                    "frames": {"type": "array", "minItems": 1, "maxItems": 16, "items": {
                        "type": "object", "required": ["pattern", "duration"], "additionalProperties": False, "properties": {
                            "pattern": {"$ref": "#/$defs/pattern"},
                            "duration": {"type": "number", "minimum": 1 / FPS, "maximum": 60},
                            "fade": {"type": "number", "minimum": 0, "maximum": 1}}}},
                }}]},
            }},
        }}},
    },
}, separators=(",", ":"))


def chat_view():
    if time.time() - chat["at"] > CHAT_TTL:
        chat["turns"] = []
    return {"turns": chat["turns"], "expires_in": max(0, int(chat["at"] + CHAT_TTL - time.time()))}


def ask_prompt(keys, text):
    bulbs = any(w in text.lower() for w in ("bulb", "paint", "pixel"))
    def small(p):  # a leftover animation on a non-custom effect is unused; showing it made Claude misread the look
        return {k: v for k, v in p.items() if (k != "bulbs" or bulbs) and (k != "animation" or p.get("effect") == "custom") and v is not None}
    with lock:
        data = {"selected": keys, "lights": {k: {"name": lights[k]["name"], "look": small(look(v)),
                "capabilities": capability(k), "schedule": schedule[k]} for k, v in st.items()}, "presets": BUILTIN, "extra_dim": extra_dim,
                "themes": {k: small(v) for k, v in themes.items()},
                "history": {k: [small(h) for h in st[k]["history"][-3:]] for k in keys},
                "location_set": location is not None, "found": [{"id": k, "sku": d["sku"]} for k, d in found.items() if k not in lights],
                "chat": chat_view()["turns"], "request": text[:500]}
        return json.dumps(data, separators=(",", ":"))


class AskStopped(Exception):
    pass


def kill_tree(p):  # claude runs helpers of its own; end them too, or they keep its output open
    try:
        os.killpg(p.pid, signal.SIGKILL) if os.name == "posix" else p.kill()
    except OSError:
        pass


def stop_ask(aid):
    with ask_guard:
        if len(ask_stopped) > 50:
            ask_stopped.clear()
        ask_stopped.add(aid)  # also stops an ask whose request is still on its way
        if ask_proc and ask_proc[0] == aid:
            kill_tree(ask_proc[1])


def ask_claude(keys, text, aid=None):
    global ask_proc
    if not ask_lock.acquire(blocking=False):
        raise ValueError("Claude is still working on the last ask. Wait a second.")
    try:
        prompt = ask_prompt(keys, text)
        with ask_guard:
            if aid in ask_stopped:
                raise AskStopped
            p = subprocess.Popen(["claude", "-p", "--model", "haiku", "--tools", "", "--strict-mcp-config",
                                  "--no-session-persistence", "--effort", "low", "--output-format", "json", "--json-schema", ASK_SCHEMA, "--system-prompt", ASK,
                                  "--disable-slash-commands", "--setting-sources", "",
                                  "--exclude-dynamic-system-prompt-sections"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=HERE, start_new_session=True)
            ask_proc = (aid, p)
        try:
            stdout, _ = p.communicate(prompt, timeout=60)
        except subprocess.TimeoutExpired:
            kill_tree(p); p.communicate()
            raise
        finally:
            with ask_guard:
                ask_proc = None
        if aid in ask_stopped:
            raise AskStopped
        if len(stdout) > MAX_BODY:
            raise ValueError("Claude's answer was too large. Try a simpler request.")
        if p.returncode:
            raise ValueError("Claude could not answer. Check Claude Code is signed in and has usage available.")
        try:
            result = json.loads(stdout)
        except ValueError:
            raise ValueError("Claude returned invalid JSON. Try again.")
        if not isinstance(result, dict) or result.get("is_error") or not isinstance(result.get("structured_output"), dict):
            raise ValueError("Claude could not produce a valid answer. Try again.")
        return result["structured_output"]
    except FileNotFoundError:
        raise ValueError("The claude command was not found on this computer.")
    except subprocess.TimeoutExpired:
        raise ValueError("Claude took too long to answer. Try again.")
    except (OSError, UnicodeError):
        raise ValueError("Could not run Claude Code. Check it opens on this computer.")
    finally:
        ask_lock.release()


def apply_answer(answer, keys, revision=None):
    actions = answer.get("actions") if isinstance(answer, dict) else None
    # Network actions take govee_lock before lock; keep them outside the batch lock.
    if (isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict) and
        actions[0].get("type") in ("flash", "reconnect", "forget_light", "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat")):
        check_revision(revision)
        return _apply_answer(answer, keys, revision)
    with lock:
        check_revision(revision)
        return _apply_answer(answer, keys, revision)


def _apply_answer(answer, keys, revision=None):
    global location, ask_on
    # Validate the whole batch against copies before any device or saved-state change.
    if not isinstance(answer, dict) or set(answer) - {"say", "actions"} or not isinstance(answer.get("say"), str):
        raise ValueError("Claude returned an invalid answer.")
    actions = answer.get("actions")
    if not isinstance(actions, list) or len(actions) > 16:
        raise ValueError("Claude must return up to 16 actions.")
    looks, saved = {k: look(v) for k, v in st.items()}, dict(themes)
    histories = {k: list(v["history"]) for k, v in st.items()}
    before_histories = {k: list(h) for k, h in histories.items()}
    scheds = {k: dict(v, timers=list(v["timers"])) for k, v in schedule.items()}
    changed_schedules = set()
    location_set = location is not None
    plan = []
    for a in actions:
        if not isinstance(a, dict):
            raise ValueError("Invalid action.")
        kind = a.get("type")
        fields = {"set": {"settings"}, "paint": {"indices", "color"}, "schedule": {"schedule"},
                  "save_theme": {"name", "settings"}, "apply_theme": {"name"},
                  "rename_theme": {"name", "new"}, "delete_theme": {"name"},
                  "rename_light": {"name"}, "undo": set(), "location": {"lat", "lon"},
                  "flash": set(), "reconnect": set(), "forget_light": set(), "scan": set(),
                  "save_lights": {"lights"}, "govee_refresh": set(), "govee_disconnect": set(),
                  "govee_scenes": set(), "ask_use": {"use"}, "extra_dim": {"use"}, "clear_chat": set()}
        if kind not in fields or set(a) - (fields[kind] | {"type", "target"}):
            raise ValueError("Unknown action or field.")
        target = a.get("target", "selected")
        if not isinstance(target, str):
            raise ValueError("Invalid light target.")
        targets = list(st) if target == "all" else list(keys) if target == "selected" else [target]
        needs_light = kind in ("set", "apply_theme", "paint", "schedule", "rename_light", "undo", "reconnect", "forget_light", "govee_scenes") or kind == "save_theme" and "settings" not in a
        if needs_light and (not targets or any(k not in st for k in targets)):
            raise ValueError("Add a light in Manage lights first." if not st else "Pick a saved light, then try again. The selected light may have been forgotten.")
        value = None
        if kind in ("flash", "reconnect", "forget_light", "scan", "save_lights", "govee_refresh", "govee_disconnect", "govee_scenes", "ask_use", "extra_dim", "clear_chat"):
            # Network/setup operations cannot be simulated as part of an atomic look batch.
            if len(actions) != 1:
                raise ValueError("Ask for setup, network or chat changes separately.")
            if kind == "flash":
                if not targets or any(k not in st and k not in found for k in targets):
                    raise ValueError("Pick a saved or discovered light to flash. Scan if needed.")
                for k in targets:
                    flash(k, revision=revision)
            elif kind == "reconnect":
                seen = discover()
                if any(k not in seen for k in targets):
                    raise ValueError("Could not find the light. Check power and LAN Control, then scan again.")
                for k in targets:
                    reconnect(k, revision=revision)
            elif kind == "forget_light":
                for k in targets:
                    forget_light(k)
            elif kind == "scan":
                discover()
                return f"Found {len(found)} lights. Choose lights in Manage lights to add them.", False
            elif kind == "save_lights":
                save_lights(a.get("lights"))
            elif kind == "govee_refresh":
                import_devices(govee_key)
            elif kind == "govee_disconnect":
                disconnect_govee()
            elif kind == "govee_scenes":
                if len(targets) != 1:
                    raise ValueError("Pick one light to read its Govee scenes.")
                return json.dumps(imported_scenes(targets[0]))[:300], False
            elif kind == "extra_dim":
                set_extra_dim(a.get("use"))
            elif kind == "ask_use":
                if type(a.get("use")) is not bool:
                    raise ValueError("Ask use must be true or false.")
                with lock:
                    ask_on = a["use"]
                    save()
            else:
                chat.update(at=0, turns=[])
            return answer["say"][:300], False
        if kind == "location":
            value = clean_location(a.get("lat"), a.get("lon"))
            location_set = True
        elif kind in ("set", "apply_theme") or kind == "save_theme" and "settings" in a:
            value = a.get("settings") if kind != "apply_theme" else saved.get(a.get("name"), BUILTIN.get(a.get("name")))
            if not isinstance(value, dict) or set(value) - set(KEYS):
                raise ValueError("Invalid settings.")
            value = dict(value)
            if kind == "apply_theme":
                if a.get("name") not in saved:
                    value.pop("brightness", None)
                value["on"] = True
            for field, low, high in (("speed", .05, 5), ("amount", .05, 1), ("brightness", 0 if extra_dim else 1, 100)):
                if field in value and (type(value[field]) not in (int, float) or not low <= value[field] <= high):
                    raise ValueError("Invalid " + field)
            if "on" in value and type(value["on"]) is not bool:
                raise ValueError("Power must be true or false.")
            for field, limit in (("colors", 6), ("bulbs", N)):
                if field in value and not (field == "bulbs" and value[field] is None):
                    rgb_list(value[field], limit)
            value = clean(value)
            if kind == "save_theme":
                value = dict(DEFAULT, **value)
                if value["effect"] == "custom" and value["animation"] is None:
                    raise ValueError("Custom effect needs an animation.")
            for k in targets if kind != "save_theme" else []:
                if set(value) - {"on", "brightness"} and dict(looks[k], **value) != looks[k]:
                    histories[k] = (histories[k] + [looks[k]])[-HISTORY:]
                looks[k] = dict(looks[k], **validate_settings(k, value))
                if looks[k]["effect"] == "custom" and looks[k].get("animation") is None:
                    raise ValueError("Custom effect needs an animation.")
        elif kind == "paint":
            indices = a.get("indices")
            rgb_list([a.get("color")], 1)
            if not isinstance(indices, list) or not 1 <= len(indices) <= N or any(type(i) is not int or not 0 <= i < N for i in indices):
                raise ValueError("Invalid bulb indices.")
            value = {}
            for k in targets:
                if not device_capabilities(k)["per_bulb"] or any(i >= capability(k)["bulbs"] for i in indices):
                    raise ValueError("Per-bulb paint needs a supported light and valid bulb indices.")
                b = [[int(v) for v in c] for c in render(looks[k], time.time(), capability(k)["bulbs"])]
                for i in indices:
                    b[i] = a["color"]
                value[k] = {"effect": "paint", "bulbs": b}
                histories[k] = (histories[k] + [looks[k]])[-HISTORY:]
                looks[k] = dict(looks[k], **value[k])
        elif kind == "schedule":
            value = a.get("schedule")
            if not isinstance(value, dict) or set(value) - {"add", "edit", "delete", "use"}:
                raise ValueError("Invalid schedule.")
            if "use" in value and type(value["use"]) is not bool:
                raise ValueError("Schedule use must be true or false.")
            change_timers(scheds, targets, value.get("add", []), value.get("edit", []), value.get("delete", []), saved=saved, location_set=location_set)
            for k in targets:
                scheds[k]["use"] = value.get("use", scheds[k]["use"])
                changed_schedules.add(k)
        elif kind == "undo":
            if any(not histories[k] for k in targets):
                raise ValueError("Nothing to undo.")
            for k in targets:
                previous = histories[k].pop()
                validate_settings(k, previous)
                looks[k] = dict(looks[k], **{field: v for field, v in previous.items() if field not in ("on", "brightness")})
        if kind in ("save_theme", "rename_theme", "delete_theme", "rename_light"):
            name = a.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > (30 if kind == "rename_light" else 40):
                raise ValueError("Invalid name.")
            name = " ".join(name.split())
            settings = value
            value = name
            if kind == "save_theme":
                if "settings" not in a and any(looks[k] != looks[targets[0]] for k in targets):
                    raise ValueError("Pick one light to save its look.")
                saved[name] = {k: v for k, v in (settings if "settings" in a else looks[targets[0]]).items() if k != "on"}
                value = (name, saved[name])
            elif kind in ("rename_theme", "delete_theme"):
                if name not in saved:
                    raise ValueError("That theme does not exist.")
                if kind == "rename_theme":
                    new = a.get("new")
                    if not isinstance(new, str) or not new.strip() or len(new) > 40:
                        raise ValueError("Invalid theme name.")
                    new = " ".join(new.split())
                    if new != name and new in saved:
                        raise ValueError("That theme name already exists.")
                    saved[new] = saved.pop(name)
                    for k, sc in scheds.items():
                        if any(t.get("theme") == name for t in sc["timers"]):
                            sc["timers"] = [dict(t, theme=new) if t.get("theme") == name else t for t in sc["timers"]]
                            changed_schedules.add(k)
                    value = (name, new)
                else:
                    del saved[name]
            elif len(targets) != 1:
                raise ValueError("Pick one light to rename.")
            if len(saved) > MAX_THEMES:
                raise ValueError("Delete a theme first.")
        plan.append((kind, targets, value))
    changed = False
    try:
        for kind, targets, value in plan:
            if kind in ("set", "apply_theme", "paint", "undo"):
                for k in targets:
                    if kind == "undo":
                        undo(k, persist=False)
                    else:
                        changed = push(k, dict(value[k] if kind == "paint" else value), persist=False) or changed
            elif kind == "save_theme":
                save_theme(*value, persist=False)
            elif kind == "rename_theme":  # keeps its place in My themes
                renamed = [(value[1] if k == value[0] else k, v) for k, v in themes.items()]
                themes.clear(); themes.update(renamed)
            elif kind == "delete_theme":
                del themes[value]
            elif kind == "rename_light":
                lights[targets[0]]["name"] = value
            elif kind == "location":
                location = value
        schedule.update({k: scheds[k] for k in changed_schedules})
    finally:
        if plan:
            save()
    return answer["say"][:300], changed and any(st[k]["history"] != h for k, h in before_histories.items())


PREVIEWS = None
PHONE = f"http://localhost:{PORT}"
PHONE_IP = PHONE
VERSION = dt.datetime.fromtimestamp((HERE / "server.py").stat().st_mtime, dt.timezone.utc).strftime("%Y-%m-%d")

def phone_address(ip):
    name = socket.gethostname().split(".")[0] + ".local"
    try:
        socket.gethostbyname(name)
    except OSError:
        return f"http://{ip}:{PORT}"
    return f"http://{name}:{PORT}"


class Server(ThreadingHTTPServer):
    server_bind = TCPServer.server_bind  # skips HTTPServer's reverse-DNS lookup, which can stall startup ~30 s


def light_view(key, device, show, catalogs):
    s = st[key]
    data = {k: v for k, v in s.items() if k != "history" and (k != "frame" or show)}
    cap = device_capabilities(key)
    untested = cap.get("native_support") == "unverified" if backend.capabilities["explicit_apply"] else device.get("sku") in UNTESTED
    data.update(device, capabilities=cap, untested=untested, known=device.get("sku") in MODELS,
                short=short(key), paused=key in paused,
                undo=int(undo_index(key) is not None) if backend.capabilities["explicit_apply"] else len(s["history"]))
    if show and s["effect"] == "scene":
        data["frame"] = scene_frame(key, catalogs.get(device.get("sku"), {"categories": []}))
    if show and s["effect"] == "white":
        data["frame"] = render(s, 0, cap["bulbs"])
        data["before_white"] = next((h["effect"] for h in reversed(s["history"])
                                     if h["effect"] in cap["effects"] and h["effect"] not in ("white", "scene")), "solid")
    return data


class H(BaseHTTPRequestHandler):
    timeout = 30  # a client that never sends its body must not hold a thread forever
    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(data)

    def allowed(self):
        try:
            a = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if not (a.is_private or a.is_loopback):  # home Wi-Fi and this computer only
            return False
        # DNS rebinding: a website can point its own domain at this computer; only answer local names and IPs
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]").lower().rstrip(".")
        try:
            return ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback
        except ValueError:
            return not host or "." not in host or host.endswith((".local", ".lan", ".home", ".home.arpa", ".internal"))

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {"error": "home Wi-Fi only"})
        if self.path.split("?")[0] == "/api/govee-scenes":
            try:
                dev = parse_qs(urlparse(self.path).query).get("light", [""])[0]
                return self.reply(200, scenes_for_light(dev))
            except ValueError as e:
                return self.reply(400, {"error": str(e)})
        if self.path == "/api/govee":
            return self.reply(200, {"connected": bool(govee_key), "devices": [
                {"id": d["device"], "name": str(d.get("deviceName") or "")[:MAX_NAME]} for d in govee_devices]})
        if self.path == "/api/schedule":
            now = dt.datetime.now()
            ss = sunset(now.date())
            week_ago = (now - dt.timedelta(days=7)).isoformat()  # a Govee Home timer deleted a week ago stops warning
            out = {}
            for k, sc in schedule.items():
                n = next_run(sc["timers"], now)
                out[k] = dict(sc, next=n and {"at": n[0].isoformat(timespec="minutes"), "id": n[1]["id"]})
            return self.reply(200, out | {"sunset": ss.strftime("%H:%M") if ss else "", "location": location,
                "outside": {k: {"events": outside.get(k, []), "warnings": repeated_changes([e for e in outside.get(k, []) if e["at"] >= week_ago])} for k in lights}})
        if self.path == "/api/chat":
            return self.reply(200, chat_view())
        if self.path == "/api/themes":
            return self.reply(200, theme_list())
        if self.path.split("?")[0] == "/api/state":
            show = parse_qs(urlparse(self.path).query).get("light", ["all"])[0]  # the page polls 25x/s: send only the shown light's bulbs
            allowed = lan_allowed()
            with lock:
                scene_skus = {lights[k]["sku"] for k, s in st.items() if s["effect"] == "scene" and show in ("all", k)}
            catalogs = {sku: scene_catalog(sku) for sku in scene_skus}
            with lock:
                snapshot = {
                    "lights": {k: light_view(k, d, show in ("all", k), catalogs) for k, d in lights.items()},
                    "found": [{"id": k, "sku": d["sku"], "short": short(k)} for k, d in list(found.items()) if k not in lights],
                    "backend": backend.capabilities, "backend_revision": backend_revision,
                    "unsupported": UNSUPPORTED, "n": N, "phone": PHONE, "phone_ip": PHONE_IP, "version": VERSION,
                    "claude": CLAUDE, "ask": ask_on, "untested": try_untested, "extra_dim": extra_dim, "fav_scenes": fav_scenes,
                    "lan": {"asked": lan_open(), "allowed": allowed, "fallback": allowed is False and fallback_app()},
                }
            snapshot["update"] = update.settings(APP_VERSION)
            return self.reply(200, snapshot)
        if self.path == "/api/previews":
            return self.reply(200, PREVIEWS)
        if self.path.split("?")[0] in ("/", "/index.html"):
            return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.split("?")[0] == "/vendor/color-controls.js":
            return self.reply(200, (HERE / "vendor/color-controls.js").read_bytes(), "text/javascript; charset=utf-8")
        if self.path in ("/manifest.json", "/docs/icon.svg"):
            return self.reply(200, (HERE / self.path[1:]).read_bytes(),
                              "application/manifest+json" if self.path.endswith(".json") else "image/svg+xml")
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        global govee_key, govee_devices, ask_on, lan_asked
        if not self.allowed():
            return self.reply(403, {"error": "home Wi-Fi only"})
        # JSON-only blocks other websites from posting here through the user's browser (no CORS preflight answer)
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.reply(415, {"error": "send JSON"})
        try:
            size = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return self.reply(400, {"error": "bad length"})
        if not 0 <= size <= MAX_BODY:
            return self.reply(413, {"error": "too big"})
        try:
            body = json.loads(self.rfile.read(size) or "{}")
            if not isinstance(body, dict):
                raise ValueError("send a JSON object")
            if self.path == "/api/govee/refresh":
                return self.reply(200, import_devices(body.get("key", govee_key)))
            if self.path == "/api/govee/disconnect":
                disconnect_govee()
                return self.reply(200, {"ok": True})
            if self.path == "/api/update/check":
                try:
                    return self.reply(200, {"available": update.find(launcher_config(), force=True)})
                except Exception:
                    raise ValueError("Couldn't check for updates. Check your internet connection and try again.")
            if self.path == "/api/update/install":
                u = update.settings(APP_VERSION)
                if not u["can_install"]:
                    raise ValueError("This copy of Lights can't update itself. Get the new version from GitHub.")
                if not u["available"]:
                    raise ValueError("There's no update to install.")
                if (u["progress"] or {}).get("stage") not in ("downloading", "installing"):
                    update.write_json(".update-progress", {"stage": "downloading", "progress": 0, "bytes": 0})
                    (update.HERE / ".install-update").touch()  # launch.py runs the installer and restarts this server
                return self.reply(200, {"ok": True})
            if self.path == "/api/fav-scene":
                set_fav_scene(body.get("scene"), body.get("on"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/extra-dim":
                set_extra_dim(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/backend":
                set_backend(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/untested":
                set_try_untested(body.get("enabled"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/govee/scenes":
                return self.reply(200, imported_scenes(body.get("light")))
            if self.path == "/api/effect-previews":  # effect clips in the colors the user picked
                p = clean({k: v for k, v in body.items() if k in ("colors", "speed", "amount")})
                return self.reply(200, {e: clip(dict(p, effect=e)) for e in EFFECTS if e not in ("paint", "custom")})
            if self.path == "/api/network":  # the user read why and tapped Continue, so macOS may ask now
                if not lan_asked:
                    lan_asked = True
                    with lock:
                        save()
                    threading.Thread(target=wake, daemon=True).start()  # its scan is the first LAN packet: the prompt
                return self.reply(200, {"ok": True})
            if self.path == "/api/network/settings":
                if sys.platform == "darwin":
                    subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_LocalNetwork"], check=False)
                return self.reply(200, {"ok": True})
            if self.path == "/api/scan":
                discover()
                return self.reply(200, {"ok": True, "found": len(found)})
            if self.path == "/api/lights":
                save_lights(body.get("lights"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/light/flash":
                return self.reply(200, {"ok": True, "flashed": flash(str(body.get("id", "")), revision=body.get("backend_revision"))})
            if self.path == "/api/light/forget":
                forget_light(str(body.get("id", "")))
                return self.reply(200, {"ok": True})
            if self.path == "/api/location":
                global location
                if body.get("auto"):  # browser could not tell us: use this network's internet address instead
                    try:
                        with request.urlopen("https://ipwho.is/", timeout=8) as r:
                            g = json.load(r)
                        body = {"lat": g["latitude"], "lon": g["longitude"]}
                    except Exception:
                        return self.reply(502, {"error": "Could not find your location. Type it in instead."})
                location = clean_location(body.get("lat"), body.get("lon"))
                with lock:
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme":
                with lock:
                    check_revision(body.get("backend_revision"))
                    if body.get("replace") and body.get("name") not in themes:
                        raise ValueError("That theme no longer exists. Save it as a new theme instead.")
                    selected = body.get("light")
                    light = selected if selected in st else next(iter(st), None)
                    if not body.get("settings") and not light:
                        raise ValueError("Set up a light first.")
                    if selected == "all" and not body.get("settings") and any(look(s) != look(st[light]) for s in st.values()):
                        raise ValueError("The lights have different looks. Pick one light to save its theme.")
                    save_theme(body.get("name", ""), body.get("settings") or look(st[light]))
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme/rename":  # same checks as Claude's rename; timers follow the new name
                apply_answer({"say": "", "actions": [{"type": "rename_theme", "name": body.get("name"), "new": body.get("new")}]}, [])
                return self.reply(200, {"ok": True})
            if self.path == "/api/theme/delete":
                themes.pop(str(body.get("name", "")), None)
                with lock:
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/chat/clear":
                chat["turns"] = []
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask/use":
                with lock:
                    require("assistant")
                    ask_on = body.get("use") is True
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask/stop":
                stop_ask(str(body.get("id", "")))
                return self.reply(200, {"ok": True})
            if self.path == "/api/ask":
                with lock:
                    check_revision(body.get("backend_revision"))
                    require("assistant")
                    revision = backend_revision
                if not ask_on:
                    raise ValueError("Ask Claude is off. Turn it on in Settings.")
                keys = ask_keys(body.get("light"))
                text, aid = str(body.get("text", "")), str(body.get("id") or "") or None
                try:
                    answer = ask_claude(keys, text, aid)
                    with ask_guard:  # a Stop that lands now still wins: nothing is applied
                        if aid in ask_stopped:
                            raise AskStopped
                        say, changed = apply_answer(answer, keys, revision)
                except AskStopped:
                    return self.reply(200, {"stopped": True})
                finally:
                    with ask_guard:
                        ask_stopped.discard(aid)
                for k in keys:
                    if k in st:
                        st[k]["said"] = say
                if not any(a.get("type") == "clear_chat" for a in answer["actions"]):
                    chat["turns"] = (chat["turns"] + [[text[:500], say, changed]])[-CHAT_TURNS:]
                    chat["at"] = time.time()
                return self.reply(200, {"say": say, "changed": changed} | chat_view())
            keys = list(lights) if body.get("light") == "all" else [body.get("light")]
            if not keys or any(k not in st for k in keys):
                return self.reply(400, {"error": "That light was removed. Reload the page." if lights else "Set up a light first."})
            if self.path == "/api/play-scene":
                play_scene(keys, body.get("scene"), revision=body.get("backend_revision"))
                return self.reply(200, {"ok": True})
            if self.path == "/api/apply":
                with lock:
                    check_revision(body.get("backend_revision"))
                    require("explicit_apply")
                    for key in keys:
                        validate_settings(key, look(st[key]))
                    for key in keys:
                        push(key, {"on": True, "brightness": st[key]["brightness"]}, remember=False, force=True, sync=True)
                return self.reply(200, {"ok": True})
            if self.path == "/api/set":
                settings = dict(body.get("settings", {}))
                theme = body.get("theme")
                with lock:
                    check_revision(body.get("backend_revision"))
                    changes = {k: validate_settings(k, settings) for k in keys}
                    if theme is not None:
                        if not isinstance(theme, str) or theme not in themes:
                            raise ValueError("That theme no longer exists. Pick a saved theme again.")
                        validate_settings(keys[0], themes[theme])
                        fields = set(settings) - {"on"}
                        if not fields or fields - {"speed", "amount", "brightness"}:
                            raise ValueError("Only speed, amount and brightness can be auto-saved.")
                        updated = clean(dict(themes[theme], **{f: settings[f] for f in fields}))
                    for k, p in changes.items():
                        push(k, p, persist=theme is None, force=body.get("complete") is True)
                    if theme is not None:
                        save_theme(theme, updated)
                    return self.reply(200, {"ok": True} | ({"theme": theme, "saved": themes[theme]} if theme is not None else {}))
            if self.path == "/api/undo":
                with lock:
                    check_revision(body.get("backend_revision"))
                    if any(undo_index(k) is None for k in keys):
                        raise ValueError("Nothing to undo.")
                    for k in keys:
                        validate_settings(k, st[k]["history"][undo_index(k)])
                    for k in keys:
                        undo(k)
                return self.reply(200, {"ok": True})
            if self.path == "/api/schedule":  # {"light", "add": [timer], "edit": [{"id", ...changes}], "delete": [id]}
                with lock:
                    scheds = {k: dict(schedule[k], timers=list(schedule[k]["timers"])) for k in keys}
                    change_timers(scheds, keys, body.get("add", []), body.get("edit", []), body.get("delete", []))
                    schedule.update(scheds)
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/schedule/use":
                with lock:
                    for k in keys:
                        schedule[k]["use"] = body.get("use") is True
                    save()
                return self.reply(200, {"ok": True})
            if self.path == "/api/reconnect":
                with lock:
                    check_revision(body.get("backend_revision"))
                    revision = backend_revision
                seen = discover()
                lost = [lights[k]["name"] for k in keys if k not in seen]
                for k in keys:
                    if k in seen:
                        reconnect(k, revision=revision)
                if lost:
                    raise ValueError(f"Could not find {' and '.join(lost)}. Check each light has power and LAN Control is on in the Govee Home app.")
                return self.reply(200, {"ok": True})
            self.reply(404, {"error": "unknown endpoint"})
        except subprocess.TimeoutExpired:
            self.reply(504, {"error": "Claude took too long. Try again."})
        except (ValueError, TypeError, KeyError, OverflowError) as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:  # never leave the phone hanging without an answer
            code = getattr(e, "errno", None)
            print("error:", self.path, repr(e))
            self.reply(500, {"error": LAN_BLOCKED if sys.platform == "darwin" and code == errno.EHOSTUNREACH
                else "Another app is using Govee's LAN port 4002. Close it, then tap Scan again." if code == errno.EADDRINUSE
                else "Can't reach your lights. Check this computer is on the same Wi-Fi, then tap Reconnect." if isinstance(e, OSError)
                else "Something went wrong. Try again, or tap Report a problem at the bottom of the page."})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    PREVIEWS = previews()
    load()
    if lan_open():
        wake()
    me = "localhost"
    try:  # which address the phone should use; a UDP connect sends no packet
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.connect(("8.8.8.8", 80)); me = u.getsockname()[0]; u.close()
    except OSError:
        pass
    PHONE_IP = f"http://{me}:{PORT}"
    PHONE = phone_address(me)
    threading.Thread(target=streamer, daemon=True).start()
    threading.Thread(target=rediscover_loop, daemon=True).start()
    threading.Thread(target=schedule_loop, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()
    print(f"Govee app: http://localhost:{PORT}   phone (same Wi-Fi): {PHONE}" + ("   DRY RUN, lights untouched" if DRY else "") + "   Ctrl+C to stop.")
    if sys.platform == "darwin":
        threading.Thread(target=watch_sleep, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # launchd and systemd stop the app with SIGTERM
    threading.Thread(target=update_loop, daemon=True).start()
    try:
        httpd = Server(("0.0.0.0", PORT), H)
        if (update.HERE / ".launcher.json").exists():
            # An older launch.py still in memory installs main by itself unless this file exists; launch.py ignores it now.
            (update.HERE / ".auto-update-off").touch()
        httpd.serve_forever()
    finally:
        rest()
