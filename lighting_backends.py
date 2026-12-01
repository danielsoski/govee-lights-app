"""LAN lighting backends and H7038 native static packet encoding."""

import base64
import json
from dataclasses import dataclass, field
from functools import reduce
from operator import xor
from pathlib import Path
import threading
import time


UNSUPPORTED = "This functionality is not supported by the currently selected backend."
STATIC_EFFECTS = ("solid", "pattern", "paint", "white")


class UnsupportedOperation(ValueError):
    """The active backend or selected device cannot execute the requested operation."""


@dataclass(frozen=True)
class StaticProtocol:
    bulbs: int
    mask_bytes: int
    verified: bool
    combine_masks: bool = True

    def mask(self, indices):
        mask = 0
        for i in indices:
            if type(i) is not int or not 0 <= i < self.bulbs:
                raise ValueError("Invalid bulb index.")
            mask |= 1 << i
        return mask

    def command(self, rgb, mask):
        if not isinstance(rgb, (list, tuple)) or len(rgb) != 3 or any(type(v) is not int or not 0 <= v <= 255 for v in rgb):
            raise ValueError("Use integer RGB channels from 0 to 255.")
        if type(mask) is not int or not 0 < mask < (1 << self.bulbs):
            raise ValueError("Invalid bulb mask.")
        data = (bytes([0x33, 0x05, 0x15, 0x01]) + bytes(rgb) + bytes(5)
                + mask.to_bytes(self.mask_bytes, "little")).ljust(19, b"\0")
        return "ptReal", {"command": [base64.b64encode(data + bytes([reduce(xor, data, 0)])).decode("ascii")]}

    def groups(self, colors, sent):
        if len(colors) != self.bulbs:
            raise ValueError(f"Expected {self.bulbs} bulb colors.")
        masks = {}
        for i, channels in enumerate(colors):
            color = tuple(channels)
            if sent.get(i) != color:
                masks[color] = masks.get(color, 0) | self.mask([i])
        return masks


def read_native_models(path):
    try:
        models = json.loads(path.read_text())["native_models"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}

    profiles = {}
    if not isinstance(models, dict):
        return profiles
    for sku, native in models.items():
        if not isinstance(native, dict) or native.get("status") not in ("tested", "untested"):
            continue
        bulbs = native.get("bulbs")
        mask_bytes = native.get("mask_bytes")
        combine_masks = native.get("combine_masks", True)
        # The 19-byte payload leaves seven bytes after the selector header and RGB fields.
        if (type(mask_bytes) is int and 1 <= mask_bytes <= 7
                and type(bulbs) is int and 1 <= bulbs <= 8 * mask_bytes
                and type(combine_masks) is bool):
            profiles[sku] = StaticProtocol(bulbs, mask_bytes, native["status"] == "tested", combine_masks)
    return profiles


NATIVE_MODELS = read_native_models(Path(__file__).with_name("models.json"))


class RazerBackend:
    capabilities = dict(streaming=True, scenes=True, identify=True, assistant=True, explicit_apply=False)

    def __init__(self, apply_settings):
        self.apply = apply_settings


@dataclass
class Update:
    protocol: StaticProtocol
    colors: tuple | None
    due: float
    controls: dict = field(default_factory=dict)


class NativeStaticBackend:
    capabilities = dict(streaming=False, scenes=False, identify=False, assistant=False, explicit_apply=True)

    def __init__(self, lock, send, apply_settings, report, *, gap=0.3, debounce=0.2):
        self.condition = threading.Condition(lock)
        self.send = send
        self.apply = apply_settings
        self.report = report
        self.gap = gap
        self.debounce = debounce
        self.pending = {}
        self.unsent_controls = {}
        self.sent = {}  # RGB values handed to UDP, indexed by bulb. The physical state is unknown.
        self.last_packet = {}
        self.worker = None

    def queue(self, key, protocol, colors, controls, *, force=False):
        with self.condition:
            previous = self.pending.get(key)
            if force:
                self.sent.pop(key, None)
            self.pending[key] = Update(
                protocol, tuple(map(tuple, colors)) if colors is not None else None,
                time.monotonic() + (0 if force else self.debounce),
                (previous.controls if previous else {}) | controls,
            )
            self.unsent_controls.pop(key, None)
            self.report(key, "queued", None)
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, daemon=True, name="native static LAN")
                self.worker.start()
            self.condition.notify()

    def cancel(self, key=None):
        with self.condition:
            for records in (self.pending, self.unsent_controls, self.sent, self.last_packet):
                if key is None:
                    records.clear()
                else:
                    records.pop(key, None)
            self.condition.notify()

    def run(self):
        with self.condition:
            while self.pending:
                key = min(self.pending, key=self.ready_at)
                remaining = self.ready_at(key) - time.monotonic()
                if remaining > 0:
                    self.condition.wait(remaining)
                else:
                    self.transmit(key, self.pending[key])
                    # Release the shared controller lock between packets and between devices.
                    if self.pending:
                        self.condition.wait(0.001)
            self.worker = None

    def ready_at(self, key):
        return max(self.pending[key].due, self.last_packet.get(key, -self.gap) + self.gap)

    def transmit(self, key, update):
        sent = self.sent.setdefault(key, {})
        groups = update.protocol.groups(update.colors, sent) if update.colors is not None else {}
        failed_off = False
        try:
            if update.controls:
                cmd = "turn" if "turn" in update.controls else next(iter(update.controls))
                failed_off = cmd == "turn" and update.controls[cmd] == 0
                self.send(key, cmd, {"value": update.controls[cmd]})
                failed_off = False
                del update.controls[cmd]
                self.last_packet[key] = time.monotonic()
            elif groups:
                rgb, mask = next(iter(groups.items()))
                if not update.protocol.combine_masks:
                    mask &= -mask  # upstream sends just one segment per command
                self.send(key, *update.protocol.command(rgb, mask))
                self.last_packet[key] = time.monotonic()
                sent.update({i: rgb for i in range(update.protocol.bulbs) if mask & (1 << i)})
                if groups[rgb] == mask:
                    del groups[rgb]
            if not update.controls and not groups:
                del self.pending[key]
                self.report(key, "sent", None)
        except OSError as e:
            del self.pending[key]
            self.sent.pop(key, None)
            if failed_off:
                del update.controls["turn"]
            if update.controls:
                self.unsent_controls[key] = update.controls
            self.report(key, "off_error" if failed_off else "error", str(e))
