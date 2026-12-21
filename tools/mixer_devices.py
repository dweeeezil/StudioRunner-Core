#!/usr/bin/env python3
"""
The mixer's devices and their endpoints (D1: docs/discovery_proposal_2026-12-15.md
sections 5, 7.1-7.3 and 13.5). No OSC and no hardware here: the server
(osc_mixer_server.py) calls it.

devd (devd.py) knows what is present now and which pool ports each device
has, and reports it in /run/fpgamixer/devices.json. This module keeps the
history, which devd doesn't:

  - Endpoints: one channel of one device in one direction, numbered the
    first time the mixer sees it (one counter for both directions, from 1)
    and kept for good, until the user forgets the device. A channel's
    `source` and `destination` and the timecode source hold endpoint
    numbers, so routing follows a device whatever ports it gets that day.
  - The devices seen before, in the order first seen: each with its own
    name (devd's), the user's alias, and per endpoint the device's own label
    and the user's.
  - At run time, endpoint -> port, from the report. An endpoint has a port
    only while its device is connected and devd gave that channel one;
    otherwise none, and a patch entry that uses it is silent.

The table lives in the server's state (the state tree's 'devices' branch),
in the form stored() returns. Aliases and labels follow the channel-name
rules (at most 32 bytes, no control characters).

Two device sources give the reports: FileDevices (the board: devd's file,
and devd's command socket for 'in-use' and 'forget') and SimDevices (the
simulator: made-up devices that can be plugged and unplugged, given ports by
devd's own allocator on today's pool).
"""

import json
import os
import socket
from dataclasses import dataclass, field

from mixer_params import ModuleSpec

TABLE_VERSION = 1
REPORT_VERSION = 1
TEXT = ModuleSpec("string", default="", max_length=32)     # as a channel's name
DIRECTIONS = (("in", "inputs"), ("out", "outputs"))
SEPARATOR = " \u00b7 "                                      # "Device · channel"

DEVICES_FILE = "/run/fpgamixer/devices.json"
DEVD_SOCKET = "/run/fpgamixer/devd.sock"


@dataclass
class Endpoint:
    number: int
    stream: int
    channel: int          # within its stream and direction, from 0
    own: str              # the device's label for it (devd's)
    label: str = ""       # the user's ("" = the device's)

    def shown(self):
        return self.label or self.own


@dataclass
class Device:
    id: str
    kind: str
    name: str             # devd's
    alias: str = ""       # the user's ("" = devd's name)
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)

    def shown(self):
        return self.alias or self.name

    def side(self, key):
        return self.inputs if key == "inputs" else self.outputs

    def endpoints(self):
        return self.inputs + self.outputs


def _entries(report, log):
    """devd's report -> its usable device entries (anything malformed skipped, and said)."""
    if report is None:
        return []
    if not isinstance(report, dict) or report.get("version") != REPORT_VERSION \
            or not isinstance(report.get("devices"), list):
        log(f"devices: report ignored (not version {REPORT_VERSION})")
        return []
    out = []
    for d in report["devices"]:
        ok = isinstance(d, dict) and all(isinstance(d.get(k), str) and d.get(k)
                                         for k in ("id", "kind", "name", "state"))
        ok = ok and all(isinstance(d.get(key, []), list) and
                        all(isinstance(c, dict) and isinstance(c.get("label"), str)
                            for c in d.get(key, []))
                        for _dir, key in DIRECTIONS)
        if not ok:
            log(f"devices: a malformed entry skipped: {str(d)[:80]}")
            continue
        out.append(d)
    return out


class DeviceTable:
    """The devices seen and their endpoints; see the module docstring."""

    def __init__(self, stored=None, log=print):
        self.log = log
        self.devices = {}         # id -> Device, in the order first seen
        self.next = 1             # the next endpoint number
        self.present = {}         # id -> devd's entry, for every device in the last report
        self.ports = {}           # endpoint -> port, only those with one
        if stored is not None:
            self._load(stored)

    # ----- the stored form -----

    def _load(self, st):
        try:
            if st.get("version") != TABLE_VERSION:
                raise ValueError(f"version {st.get('version')!r}")
            devices, numbers = {}, set()
            for d in st["devices"]:
                dev = Device(str(d["id"]), str(d["kind"]), str(d["name"]), str(d.get("alias", "")))
                for _dir, key in DIRECTIONS:
                    for e in d.get(key, []):
                        ep = Endpoint(int(e["endpoint"]), int(e["stream"]), int(e["channel"]),
                                      str(e["own"]), str(e.get("label", "")))
                        if ep.number < 1 or ep.number in numbers:
                            raise ValueError(f"endpoint {ep.number} twice or out of range")
                        numbers.add(ep.number)
                        dev.side(key).append(ep)
                if dev.id in devices:
                    raise ValueError(f"{dev.id} twice")
                devices[dev.id] = dev
            self.devices = devices
            self.next = max([int(st.get("next", 1))] + [n + 1 for n in numbers])
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            self.log(f"devices: the stored table is unusable ({e}); starting without it")
            self.devices, self.next = {}, 1

    def stored(self):
        return {"version": TABLE_VERSION, "next": self.next,
                "devices": [{"id": d.id, "kind": d.kind, "name": d.name, "alias": d.alias,
                             **{key: [{"endpoint": e.number, "stream": e.stream, "channel": e.channel,
                                       "own": e.own, "label": e.label} for e in d.side(key)]
                                for _dir, key in DIRECTIONS}}
                            for d in self.devices.values()]}

    # ----- devd's report -----

    def update(self, report):
        """devd's report (None: no report, so nothing is present). ->
        (config changed, ports changed, stored table changed)."""
        before = (self.config(), dict(self.ports), self.stored())
        present, ports = {}, {}
        for d in _entries(report, self.log):
            present[d["id"]] = d
            if d.get("supported", True) is False:
                continue                     # listed while present, never remembered
            dev = self.devices.get(d["id"])
            if dev is None:
                dev = self.devices[d["id"]] = Device(d["id"], d["kind"], d["name"])
            dev.kind, dev.name = d["kind"], d["name"]
            for _dir, key in DIRECTIONS:
                have = {(e.stream, e.channel): e for e in dev.side(key)}
                counted = {}
                for ch in d.get(key, []):
                    s = int(ch.get("stream", 0))
                    c = counted.get(s, 0)
                    counted[s] = c + 1
                    e = have.get((s, c))
                    if e is None:
                        e = Endpoint(self.next, s, c, ch["label"])
                        self.next += 1
                        dev.side(key).append(e)
                    e.own = ch["label"]
                    port = ch.get("port")
                    if d["state"] == "connected" and isinstance(port, int) and port > 0:
                        ports[e.number] = port
        self.present, self.ports = present, ports
        after = (self.config(), self.ports, self.stored())
        return tuple(a != b for a, b in zip(before, after))

    # ----- what the server asks -----

    def state_of(self, ident):
        d = self.present.get(ident)
        return "connected" if d is not None and d["state"] == "connected" else "missing"

    def port(self, endpoint):
        """The port endpoint `endpoint` uses now, 0 if none (or 0 itself)."""
        return self.ports.get(int(endpoint), 0)

    def options(self, key):
        """[(endpoint, "Device · channel")] of 'inputs' or 'outputs', grouped by device."""
        return [(e.number, f"{d.shown()}{SEPARATOR}{e.shown()}")
                for d in self.devices.values()
                for e in sorted(d.side(key), key=lambda e: (e.stream, e.channel))]

    def numbers(self):
        return {e.number for d in self.devices.values() for e in d.endpoints()}

    def in_use(self, endpoints):
        """The ids of the devices owning any of `endpoints`, sorted."""
        used = {int(n) for n in endpoints if n}
        return sorted(d.id for d in self.devices.values() if any(e.number in used for e in d.endpoints()))

    def config(self):
        """The config's `devices` block (standard "Devices"): the devices
        seen, in the order first seen, then any present one the mixer can't
        use (supported false, with devd's reason)."""
        out = []
        for d in self.devices.values():
            entry = self.present.get(d.id)
            dev = {"id": d.id, "kind": d.kind, "name": d.name, "alias": d.alias,
                   "state": self.state_of(d.id), "supported": True}
            if entry is not None:
                if isinstance(entry.get("clock"), str):
                    dev["clock"] = {"mode": entry["clock"]}
                if entry.get("room") in ("ok", "short", "none"):
                    dev["room"] = entry["room"]
                if isinstance(entry.get("rate"), int):
                    dev["rate"] = entry["rate"]
            for _dir, key in DIRECTIONS:
                dev[key] = [{"endpoint": e.number, "label": e.shown(), "ownLabel": e.own,
                             "active": e.number in self.ports}
                            for e in sorted(d.side(key), key=lambda e: (e.stream, e.channel))]
            out.append(dev)
        for ident, entry in self.present.items():
            if ident not in self.devices:
                out.append({"id": ident, "kind": entry["kind"], "name": entry["name"], "alias": "",
                            "state": "connected", "supported": False,
                            "reason": str(entry.get("reason", "")), "inputs": [], "outputs": []})
        return out

    # ----- the user's commands -----

    def alias(self, ident, text):
        """Rename a device ("" = its own name). -> None, or the reason it's refused."""
        dev = self.devices.get(ident)
        if dev is None:
            return f"no device {ident!r}"
        text, why = TEXT.apply(text)
        if why is not None:
            return why
        dev.alias = text
        return None

    def label(self, endpoint, text):
        """Rename one endpoint ("" = the device's label). -> None, or the reason."""
        e = next((e for d in self.devices.values() for e in d.endpoints() if e.number == endpoint), None)
        if e is None:
            return f"no endpoint {endpoint}"
        text, why = TEXT.apply(text)
        if why is not None:
            return why
        e.label = text
        return None

    def forget(self, ident):
        """Drop a missing device and its endpoints. -> (the endpoint numbers
        dropped, None), or (None, the reason it's refused)."""
        dev = self.devices.get(ident)
        if dev is None:
            return None, f"no device {ident!r}"
        if ident in self.present:
            return None, f"{ident} is present: only a missing device can be forgotten"
        del self.devices[ident]
        return {e.number for e in dev.endpoints()}, None


# ----- where the reports come from -----

class FileDevices:
    """The board: devd's report file, and devd's command socket."""

    def __init__(self, path=DEVICES_FILE, sock_path=DEVD_SOCKET, log=print):
        self.path, self.sock_path, self.log = path, sock_path, log
        self.seen = ()                # (mtime_ns, size, inode) of the last report read (devd
                                      # renames a new one in), None: no file; (): not looked yet
        self.sock = None              # made at the first command (AF_UNIX: Linux)

    def read(self):
        """(True, report) if the file changed since the last read (report
        None if it's gone or unreadable), else (False, None)."""
        try:
            st = os.stat(self.path)
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            key = None
        if key == self.seen:
            return False, None
        self.seen = key
        if key is None:
            return True, None
        try:
            with open(self.path) as f:
                return True, json.load(f)
        except (OSError, ValueError) as e:
            self.log(f"devices: {self.path} unreadable ({e})")
            self.seen = ()            # try again next time
            return True, None

    def _send(self, text):
        try:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.sock.sendto(text.encode(), self.sock_path)
        except OSError as e:          # devd not running (yet): it gets the next one
            self.log(f"devices: could not tell devd {text.split()[0]!r} ({e})")

    def in_use(self, ids):
        self._send(" ".join(["in-use"] + list(ids)))

    def forget(self, ident):
        self._send(f"forget {ident}")


class SimDevices:
    """The simulator's devd: made-up devices, plugged and unplugged by the
    simulator's /<name>/sim/plug and /<name>/sim/unplug "<id>", given ports
    by devd's allocator (devd_pool) on today's pool, as on the board: the
    computer and the network always there, one USB device at a time on the
    4 USB-host ports (a second one gets "no room")."""

    FIXED = (("computer", "usbDevice", "Computer (USB)", 8, 8), ("network", "avb", "Network (AVB)", 8, 8))
    CATALOG = {
        "sim:interface": ("Sim USB Interface", [f"Input {i}" for i in range(1, 5)],
                          [f"Output {i}" for i in range(1, 5)]),
        "sim:big": ("Sim 20-channel Interface", [f"Analogue {i}" for i in range(1, 21)],
                    [f"Line {i}" for i in range(1, 21)]),
        "sim:mic": ("Sim USB Mic", ["Mic"], []),
        "sim:unsupported": ("Sim MIDI Keyboard", [], []),
    }

    def __init__(self, plugged=("sim:interface",)):
        import devd_pool            # here: the board's server never needs it
        self.pool = devd_pool.Pool(devd_pool.TODAY)
        for ident, kind, _name, n_in, n_out in self.FIXED:
            self.pool.arrive(ident, kind, n_in, n_out)
        self.plugged = []           # in plug order
        self.used = set()
        self.version = 0
        self.read_version = -1
        for ident in plugged:
            self.plug(ident)

    def plug(self, ident):
        """-> None, or the reason it can't be plugged."""
        if ident not in self.CATALOG:
            return f"no simulated device {ident!r} (there are {', '.join(sorted(self.CATALOG))})"
        if ident in self.plugged:
            return f"{ident} is plugged in"
        self.plugged.append(ident)
        _name, ins, outs = self.CATALOG[ident]
        if ins or outs:
            self.pool.arrive(ident, "usbHost", len(ins), len(outs))
        self.version += 1
        return None

    def unplug(self, ident):
        if ident not in self.plugged:
            return f"{ident} isn't plugged in"
        self.plugged.remove(ident)
        self.pool.leave(ident)
        self.pool.grow(lambda i: i in self.used)
        self.version += 1
        return None

    def read(self):
        if self.version == self.read_version:
            return False, None
        self.read_version = self.version
        return True, self.report()

    def report(self):
        def chans(labels, a, direction):
            return [{"label": lab, "port": a.port(direction, i) if a else None, "stream": 0}
                    for i, lab in enumerate(labels)]
        out = []
        for ident, kind, name, n_in, n_out in self.FIXED:
            a = self.pool.present[ident]
            out.append({"id": ident, "kind": kind, "name": name, "state": "connected", "supported": True,
                        "clock": "board", "room": "ok",
                        "inputs": [{"label": str(i + 1), "port": a.port("in", i)} for i in range(n_in)],
                        "outputs": [{"label": str(i + 1), "port": a.port("out", i)} for i in range(n_out)]})
        for ident in self.plugged:
            name, ins, outs = self.CATALOG[ident]
            if not (ins or outs):
                out.append({"id": ident, "kind": "usbHost", "name": name, "state": "connected",
                            "supported": False, "reason": "no audio streams", "inputs": [], "outputs": []})
                continue
            a = self.pool.present[ident]
            out.append({"id": ident, "kind": "usbHost", "name": name, "state": "connected", "supported": True,
                        "clock": "resampled", "room": "none" if a.total == 0 else ("short" if a.short else "ok"),
                        "inputs": chans(ins, a, "in"), "outputs": chans(outs, a, "out")})
        return {"version": REPORT_VERSION, "devices": out}

    def in_use(self, ids):
        self.used = set(ids)
        if self.pool.grow(lambda i: i in self.used):
            self.version += 1

    def forget(self, ident):
        self.pool.forget(ident)
