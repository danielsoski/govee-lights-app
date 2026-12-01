"""Native LAN tests exercise the app with mocked UDP and temporary state."""
import base64
import copy
import io
import json
import os
import tempfile
import threading
import unittest
from functools import reduce
from operator import xor
from pathlib import Path
from unittest.mock import Mock, patch

os.environ["GOVEE_DRY"] = "1"
import server as app
from lighting_backends import NATIVE_MODELS, UNSUPPORTED


RED, GREEN = (255, 0, 0), (0, 255, 0)
H7038 = NATIVE_MODELS["H7038"]


def decode(data):
    frame = base64.b64decode(data["command"][0], validate=True)
    return tuple(frame[4:7]), int.from_bytes(frame[12:16], "little")


class PacketTests(unittest.TestCase):
    def test_h7038_wire_format(self):
        cmd, data = H7038.command(RED, 0x15555555)
        self.assertEqual(cmd, "ptReal")
        self.assertEqual(list(data), ["command"])
        self.assertEqual(data["command"], ["MwUVAf8AAAAAAAAAVVVVFQAAAJ0="])
        frame = base64.b64decode(data["command"][0], validate=True)
        self.assertEqual(len(frame), 20)
        self.assertEqual(frame[:4], bytes([0x33, 0x05, 0x15, 0x01]))
        self.assertEqual(frame[4:7], bytes(RED))
        self.assertEqual(frame[7:12] + frame[16:19], bytes(8))
        self.assertEqual(frame[12:16], bytes.fromhex("55555515"))
        self.assertEqual(frame[19], reduce(xor, frame[:19]))

    def test_masks_and_groups(self):
        for bulb, mask in ((1, 1), (15, 0x4000), (16, 0x8000), (30, 0x20000000)):
            self.assertEqual(H7038.mask([bulb - 1]), mask)
        self.assertEqual(H7038.groups([RED] * 30, {}), {RED: 0x3FFFFFFF})
        self.assertEqual(H7038.groups([RED, GREEN] * 15, {}), {RED: 0x15555555, GREEN: 0x2AAAAAAA})
        self.assertEqual(H7038.groups([(i, i + 10, 0) for i in range(30)], {}),
                         {(i, i + 10, 0): 1 << i for i in range(30)})
        for rgb in ((-1, 0, 0), (256, 0, 0), (True, 0, 0), (1.5, 0, 0), (0, 0)):
            with self.assertRaises(ValueError):
                H7038.command(rgb, 1)
        for bulb in (-1, 30, True, 1.5):
            with self.assertRaises(ValueError):
                H7038.mask([bulb])
        for mask in (0, 1 << 30, -1):
            with self.assertRaises(ValueError):
                H7038.command(RED, mask)

    def test_only_h7038_verified(self):
        self.assertEqual([sku for sku, p in NATIVE_MODELS.items() if p.verified], ["H7038"])
        candidate = NATIVE_MODELS["H616D"]
        self.assertEqual((candidate.bulbs, candidate.mask_bytes, candidate.combine_masks), (15, 2, False))


class NativeStaticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        collection_names = ("lights", "st", "themes", "schedule", "found", "observed", "sent_at", "command_at")
        context = patch.multiple(app, SAVE=Path(self.tmp.name) / "state.json", backend=app.razer_backend,
                                 resting=False, paused=set(), flashing=set(), stream_enabled=threading.Event(),
                                 try_untested=True, extra_dim=True,
                                 **{name: {} for name in collection_names})
        context.start()
        self.addCleanup(context.stop)
        app.stream_enabled.set()
        self.real_send = app.send
        self.udp = Mock()
        self.bind(app, "send", self.udp)
        self.bind(app.native_backend, "gap", 0)
        self.bind(app.native_backend, "debounce", 0)
        self.addCleanup(self.finish)
        app.add_light("lights", "String lights", "H7038", "192.0.2.3", bulbs=15)

    def bind(self, target, name, value):
        mock = patch.object(target, name, value)
        mock.start()
        self.addCleanup(mock.stop)

    def finish(self):
        with app.lock:
            worker = app.native_backend.worker
            app.native_backend.cancel()
        if worker:
            worker.join(2)

    def drain(self):
        with app.lock:
            worker = app.native_backend.worker
        if worker:
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def request(self, path, body=None):
        handler = object.__new__(app.H)
        handler.path, handler.client_address = path, ("127.0.0.1", 0)
        raw = json.dumps(body or {}).encode()
        handler.headers = {"Host": "localhost", "Content-Type": "application/json", "Content-Length": str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        replies = []
        handler.reply = lambda code, value: replies.append((code, value))
        (handler.do_GET if body is None else handler.do_POST)()
        return replies[0]

    def packets(self):
        return [decode(data) for call in self.udp.call_args_list for _, cmd, data in [call.args] if cmd == "ptReal"]

    def enable(self):
        self.assertEqual(self.request("/api/backend", {"enabled": True})[0], 200)
        self.drain()
        self.udp.reset_mock()

    def test_switch_and_restore_streaming_preserves_presets_and_settings(self):
        app.push("lights", {"effect": "wave", "speed": 1.5})
        app.save_theme("Animated", {"effect": "wave", "speed": 1.5})
        app.save_theme("Pattern", {"effect": "pattern", "colors": [list(RED), list(GREEN)]})
        old = copy.deepcopy(app.themes)
        before_revision = app.backend_revision
        self.udp.reset_mock()
        code, _ = self.request("/api/backend", {"enabled": True})
        self.assertEqual(code, 200)
        self.drain()
        self.assertEqual(self.packets(), [(tuple(app.GOLD), 0x3FFFFFFF)])
        self.assertFalse(app.stream_enabled.is_set())
        self.assertTrue(all(call.args[1] != "razer" for call in self.udp.call_args_list))
        state = self.request("/api/state")[1]
        self.assertNotEqual(state["backend_revision"], before_revision)
        self.assertFalse(state["backend"]["streaming"])
        self.assertEqual(state["lights"]["lights"]["effect"], "solid")
        self.assertEqual(state["lights"]["lights"]["capabilities"]["bulbs"], 30)
        revision = state["backend_revision"]
        self.udp.reset_mock()
        app.stream_frame("lights", 0)
        self.udp.assert_not_called()
        self.assertEqual(self.request("/api/backend", {"enabled": True})[0], 200)
        self.assertEqual(app.backend_revision, revision)
        self.udp.assert_not_called()
        self.assertEqual(self.request("/api/backend", {"enabled": False})[0], 200)
        app.stream_frame("lights", 0)
        self.assertTrue(app.stream_enabled.is_set())
        self.assertEqual(self.packets(), [])
        stream = [base64.b64decode(call.args[2]["pt"]) for call in self.udp.call_args_list if call.args[1] == "razer"]
        self.assertEqual(stream[-1][:-1], bytes(app.razer_frame([app.GOLD] * 15)))
        self.assertEqual(app.st["lights"]["effect"], "solid")
        self.assertEqual(app.themes, old)
        self.assertEqual(app.lights["lights"]["bulbs"], 15)
        self.assertTrue(app.try_untested and app.extra_dim)
        self.assertEqual(self.request("/api/set", {"light": "lights", "backend_revision": revision,
                                                   "settings": {"effect": "wave"}})[0], 400)
        self.assertEqual(self.request("/api/set", {"light": "lights", "settings": {"effect": "wave"}})[0], 200)

    def test_recall_delta_apply_and_restart(self):
        self.enable()
        app.save_theme("Alternating", {"effect": "pattern", "colors": [list(RED), list(GREEN)]})
        body = {"light": "lights", "complete": True, "settings": app.themes["Alternating"]}
        self.assertEqual(self.request("/api/set", body)[0], 200)
        self.drain()
        self.assertEqual(self.packets(), [(RED, 0x15555555), (GREEN, 0x2AAAAAAA)])
        self.udp.reset_mock()
        colors = [list(c) for c in [RED, GREEN] * 15]
        colors[29] = [0, 0, 0]
        app.push("lights", {"effect": "paint", "bulbs": colors})
        self.drain()
        self.assertEqual(self.packets(), [((0, 0, 0), 1 << 29)])
        self.udp.reset_mock()
        app.push("lights", {"effect": "paint", "bulbs": colors})
        self.drain()
        self.udp.assert_not_called()
        app.st.clear()
        app.lights.clear()
        app.native_backend.cancel()
        app.backend = app.razer_backend
        app.load()
        with patch.object(app, "discover", return_value={}):
            app.wake()
        app.rest()
        self.udp.assert_not_called()
        self.assertIs(app.backend, app.native_backend)
        self.assertEqual(app.st["lights"]["frame"], colors)
        self.assertNotIn("transmission", app.st["lights"])
        app.resting = False
        self.assertEqual(self.request("/api/apply", {"light": "lights"})[0], 200)
        self.drain()
        self.assertEqual(self.packets(), [(RED, 0x15555555), (GREEN, 0x0AAAAAAA), ((0, 0, 0), 1 << 29)])
        self.assertEqual(app.st["lights"]["transmission"], "sent")
        self.assertIsNone(app.native_backend.worker)

    def test_30_unique_colors_and_global_controls(self):
        self.enable()
        pattern = [[i, i + 100, 255 - i] for i in range(30)]
        app.push("lights", {"effect": "paint", "bulbs": pattern}, force=True)
        self.drain()
        expected = [(tuple(rgb), 1 << i) for i, rgb in enumerate(pattern)]
        self.assertEqual(self.packets(), expected)
        self.udp.reset_mock()
        app.push("lights", {"brightness": 55})
        self.drain()
        self.assertEqual(self.udp.call_args_list[0].args[1:], ("brightness", {"value": 55}))
        self.assertEqual(self.packets(), expected)
        self.udp.reset_mock()
        app.push("lights", {"on": False})
        self.drain()
        self.udp.assert_called_once_with("lights", "turn", {"value": 0})
        self.udp.reset_mock()
        app.push("lights", {"on": True})
        self.drain()
        self.assertEqual(self.udp.call_args_list[0].args[1:], ("turn", {"value": 1}))
        self.assertEqual(self.packets(), expected)
        self.assertEqual(app.st["lights"]["frame"], pattern)

    def test_backend_capabilities_reject_indirect_updates(self):
        self.enable()
        for settings in ({"effect": "wave"}, {"effect": "scene", "scene": "Color"},
                         {"speed": 2}, {"animation": {"frames": []}}):
            status, result = self.request("/api/set", {"light": "lights", "settings": settings})
            self.assertEqual((status, result["error"]), (400, UNSUPPORTED))
        for route, body in (("/api/play-scene", {"scene": "Color"}), ("/api/ask", {"text": "Move"}),
                            ("/api/light/flash", {"id": "lights"}),):
            self.assertEqual(self.request(route, {"light": "lights", **body}), (400, {"error": UNSUPPORTED}))
        timer = {"time": "19:00", "action": "on", "theme": "Silver & gold wave"}
        self.assertEqual(self.request("/api/schedule", {"light": "lights", "add": [timer]})[0], 400)
        self.udp.assert_not_called()

    def test_timers_send_power_even_when_editor_already_matches(self):
        self.enable()
        with patch.object(app, "fired", set()):
            for hour, action in ((18, "on"), (19, "off")):
                app.st["lights"]["on"] = action == "on"
                timer = app.clean_timer({"time": f"{hour}:00", "action": action})
                app.schedule["lights"]["timers"] = [timer]
                at = app.dt.datetime(2026, 12, 1, hour)
                app.schedule_tick(at - app.dt.timedelta(seconds=10), at)
                self.drain()
                self.udp.assert_any_call("lights", "turn", {"value": int(action == "on")})
                self.udp.reset_mock()

    def test_static_theme_and_undo_with_inactive_animation(self):
        app.push("lights", {"effect": "custom", "animation": {"frames": [{"pattern": [list(RED)], "duration": 1}]}})
        app.push("lights", {"effect": "pattern"})
        legacy = app.look(app.st["lights"])
        self.assertIsNotNone(legacy["animation"])
        app.save_theme("Pattern", legacy)
        revision = app.backend_revision
        self.enable()
        self.assertEqual(self.request("/api/theme", {"light": "lights", "name": "Pattern", "replace": True,
                                                    "backend_revision": revision})[0], 400)
        app.push("lights", app.themes["Pattern"])
        app.st["lights"]["history"].append(legacy)
        self.assertEqual(self.request("/api/undo", {"light": "lights"})[0], 200)
        self.drain()
        self.assertIsNone(app.st["lights"]["animation"])
        self.assertEqual(app.st["lights"]["effect"], "pattern")
        self.assertIsNotNone(app.themes["Pattern"]["animation"])

    def test_wake_releases_lock_and_drops_packet_after_backend_switch(self):
        waiting, resume = threading.Event(), threading.Event()
        def wait_for_switch(_):
            waiting.set()
            resume.wait(2)
        with patch.object(app, "discover", return_value={}), patch.object(app, "DRY", False), \
                patch.object(app, "lan_gate"), patch.object(app, "sock") as sock, \
                patch.object(app.time, "sleep", side_effect=wait_for_switch):
            self.udp.side_effect = self.real_send
            worker = threading.Thread(target=app.wake)
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(app.lock.acquire(timeout=0.5))
                try:
                    self.udp.side_effect = None
                    app.set_backend(True)
                finally:
                    app.lock.release()
            finally:
                resume.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            sock.sendto.assert_not_called()

    def test_native_send_failure_rechecks_mac_permission(self):
        self.enable()
        denied = OSError(app.errno.EHOSTUNREACH, "unreachable")
        with patch.object(app, "DRY", False), patch.object(app.sys, "platform", "darwin"), \
                patch.object(app, "lan_asked", True), patch.object(app, "lan_seen", (app.time.monotonic(), True)), \
                patch.object(app, "sock") as sock, patch.object(app.socket, "socket") as probe:
            self.udp.side_effect = self.real_send
            sock.sendto.side_effect = denied
            probe.return_value.__enter__.return_value.sendto.side_effect = denied
            self.assertTrue(app.lan_allowed())
            probe.assert_not_called()
            app.push("lights", {"effect": "solid", "colors": [list(RED)]})
            self.drain()
            self.assertFalse(app.lan_allowed())
            self.assertEqual(app.st["lights"]["transmission"], "error")

    def test_superseding_pattern_can_cancel_an_in_progress_sequence(self):
        self.enable()
        first = threading.Event()
        with patch.object(app.native_backend, "gap", 0.3):
            self.udp.side_effect = lambda *_: first.set()
            app.push("lights", {"effect": "pattern", "colors": [list(RED), list(GREEN)]}, force=True)
            self.assertTrue(first.wait(2))
            app.push("lights", {"effect": "solid", "colors": [[12, 34, 56]]})
            self.drain()
        self.assertEqual(self.packets(), [(RED, 0x15555555), ((12, 34, 56), 0x3FFFFFFF)])

    def test_switch_cancels_pending_native_packets_and_flash(self):
        self.enable()
        first = threading.Event()
        with patch.object(app.native_backend, "gap", 1):
            self.udp.side_effect = lambda *_: first.set()
            app.push("lights", {"effect": "pattern", "colors": [list(RED), list(GREEN)]}, force=True)
            self.assertTrue(first.wait(2))
            app.set_backend(False)
            self.drain()
        self.assertEqual(self.packets(), [(RED, 0x15555555)])
        first.clear()
        self.udp.reset_mock()
        self.udp.side_effect = lambda *_: first.set()
        result = []
        flasher = threading.Thread(target=lambda: result.append(self.request("/api/light/flash", {"id": "lights"})))
        flasher.start()
        self.assertTrue(first.wait(2))
        app.set_backend(True)
        self.drain()
        flasher.join(2)
        self.assertEqual(result[0][0], 400)
        self.assertEqual([call.args[2] for call in self.udp.call_args_list if call.args[1] == "turn"],
                         [{"value": 0}, {"value": 1}])

    def test_unverified_profile_uses_the_shared_untested_preference(self):
        app.add_light("candidate", "Strip", "H616D", "192.0.2.4")
        app.add_light("unknown", "Unknown", "H805D", "192.0.2.5")
        app.add_light("untested", "Untested stream", "H6061", "192.0.2.6")
        self.assertEqual(self.request("/api/untested", {"enabled": False})[0], 200)
        self.assertFalse(app.capability("untested")["razer"])
        self.enable()
        state = self.request("/api/state")[1]
        self.assertFalse(state["untested"])
        self.assertTrue(state["lights"]["candidate"]["untested"])
        self.assertEqual(state["lights"]["candidate"]["capabilities"]["native_support"], "unverified")
        for key in ("candidate", "unknown"):
            self.assertEqual(self.request("/api/apply", {"light": key})[0], 400)
        self.udp.assert_not_called()
        self.assertEqual(self.request("/api/untested", {"enabled": True})[0], 200)
        self.udp.assert_not_called()
        self.assertEqual(self.request("/api/apply", {"light": "candidate"})[0], 200)
        self.drain()
        self.assertEqual([mask for _, mask in self.packets()], [1 << i for i in range(15)])
        self.assertFalse(app.capability("unknown")["lighting"])
        self.assertTrue(json.loads(app.SAVE.read_text())["_try_untested"])
        app.set_backend(False)
        self.assertTrue(app.capability("untested")["razer"])
        app.set_backend(True)
        self.drain()
        self.assertTrue(self.request("/api/state")[1]["untested"])
        self.assertTrue(app.capability("candidate")["lighting"])
        self.assertEqual(self.request("/api/untested", {"enabled": False})[0], 200)
        self.assertFalse(app.capability("candidate")["lighting"])
        self.assertTrue(app.capability("lights")["lighting"])

    def test_native_udp_failure_and_retry(self):
        self.enable()
        self.udp.side_effect = OSError("unreachable")
        app.push("lights", {"effect": "solid", "colors": [list(RED)]})
        self.drain()
        self.assertEqual(app.st["lights"]["transmission"], "error")
        self.assertEqual(app.st["lights"]["colors"], [list(RED)])
        self.assertNotIn("lights", app.native_backend.sent)
        self.assertIs(app.backend, app.native_backend)
        self.assertEqual([call.args[1] for call in self.udp.call_args_list], ["ptReal"])
        self.udp.reset_mock(side_effect=True)
        self.assertEqual(self.request("/api/apply", {"light": "lights"})[0], 200)
        self.drain()
        self.assertEqual(self.packets(), [(RED, 0x3FFFFFFF)])

    def test_retry_sends_failed_brightness_at_same_value(self):
        self.enable()
        self.udp.side_effect = OSError("offline")
        app.push("lights", {"brightness": 35})
        self.drain()
        self.assertEqual(app.st["lights"]["transmission"], "error")
        self.udp.reset_mock(side_effect=True)
        app.push("lights", {"brightness": 35})
        self.drain()
        self.assertEqual(self.udp.call_args_list[0].args[1:], ("brightness", {"value": 35}))
        self.assertEqual(app.st["lights"]["transmission"], "sent")

    def test_failed_power_off_restores_on_and_can_be_retried(self):
        self.enable()
        self.udp.side_effect = OSError("offline")
        app.push("lights", {"on": False})
        self.drain()
        view = self.request("/api/state")[1]["lights"]["lights"]
        self.assertTrue(view["on"])
        self.assertEqual(view["transmission"], "off_error")
        self.assertTrue(json.loads(app.SAVE.read_text())["lights"]["look"]["on"])
        self.udp.reset_mock(side_effect=True)
        app.push("lights", {"on": False})
        self.drain()
        self.udp.assert_called_once_with("lights", "turn", {"value": 0})
        self.assertFalse(app.st["lights"]["on"])

    def test_manual_reconnect_releases_lock_while_pacing(self):
        waiting, resume = threading.Event(), threading.Event()
        result = []

        def wait_for_switch(_):
            waiting.set()
            resume.wait(2)

        def reconnect():
            result.append(self.request("/api/reconnect", {"light": "lights"}))

        with patch.object(app, "discover", return_value={"lights": {}}), patch.object(app, "DRY", False), \
                patch.object(app, "lan_gate"), patch.object(app, "sock") as sock, \
                patch.object(app.time, "sleep", side_effect=wait_for_switch):
            self.udp.side_effect = self.real_send
            worker = threading.Thread(target=reconnect)
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(app.lock.acquire(timeout=0.5))
                try:
                    self.udp.side_effect = None
                    app.set_backend(True)
                finally:
                    app.lock.release()
            finally:
                resume.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result[0][0], 400)
            sock.sendto.assert_not_called()

    def test_actual_udp_envelope(self):
        with patch.object(app, "DRY", False), patch.object(app, "lan_gate"), patch.object(app, "sock") as sock:
            self.real_send("lights", *H7038.command(GREEN, 0x2AAAAAAA))
        payload, addr = sock.sendto.call_args.args
        self.assertEqual(addr, ("192.0.2.3", 4003))
        self.assertEqual(json.loads(payload), {"msg": {"cmd": "ptReal", "data": H7038.command(GREEN, 0x2AAAAAAA)[1]}})


if __name__ == "__main__":
    unittest.main()
