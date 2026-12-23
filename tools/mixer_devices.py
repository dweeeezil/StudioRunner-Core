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
and devd's command socket for 'in-use', 'forget', 'connect' and
'disconnect') and SimDevices (the simulator: made-up devices that can be
plugged and unplugged, given ports by devd's own allocator on today's pool;
its AVB devices run on devd's own AVB rules, D2).

AVB devices (D2, sec. 14.4): present while the board's controller sees them;
`connected` while one of their streams is connected to the board, else
`available`. Their streams are listed (the mixer's side: an `input` stream
is the device's talker); `in-use` names the AVB streams with routed
channels (<id>@input:<k>), so devd can connect them.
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
        if d is None:
            return "missing"
        return d["state"] if d["state"] in ("connected", "available") else "missing"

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
        """devd's 'in-use' words for `endpoints`, sorted: the ids of the
        devices owning any of them, and for an AVB device each stream
        they're in (<id>@input:<k> / <id>@output:<k>)."""
        used = {int(n) for n in endpoints if n}
        out = set()
        for d in self.devices.values():
            for direction, key in DIRECTIONS:
                for e in d.side(key):
                    if e.number in used:
                        out.add(d.id)
                        if d.kind == "avb":
                            out.add(f"{d.id}@{'input' if direction == 'in' else 'output'}:{e.stream}")
        return sorted(out)

    def stream_endpoints(self, ident, side, stream):
        """The endpoints of one stream of a device ('input' / 'output')."""
        d = self.devices.get(ident)
        key = "inputs" if side == "input" else "outputs"
        return {e.number for e in d.side(key) if e.stream == stream} if d else set()

    def streams_of(self, ident):
        """A present device's streams, as devd lists them ([] if none)."""
        entry = self.present.get(ident) or {}
        return [s for s in entry.get("streams", []) if isinstance(s, dict)]

    def sink(self):
        """(device id, stream) of the talker the board hears, or None."""
        for ident, entry in self.present.items():
            for s in self.streams_of(ident):
                if s.get("direction") == "input" and s.get("connected") == "board":
                    return ident, int(s.get("index", 0))
        return None

    def connect_refusal(self, verb, ident, side, stream, routed, take=False):
        """Why device/connect or device/disconnect can't be done now, or
        None. `routed`: the endpoints something routes (DQ2: the board's
        sink is in use while the talker it hears has routed channels)."""
        entry = self.present.get(ident)
        if entry is None or entry.get("kind") != "avb" or entry.get("supported") is False:
            return "not available (an AVB device on the network)"
        s = next((x for x in self.streams_of(ident)
                  if x.get("direction") == side and x.get("index") == stream), None)
        if s is None:
            return f"no {side} stream {stream}"
        if verb == "disconnect":
            return None if s.get("connected") == "board" else "not connected to the board"
        if s.get("connected") == "board":
            return "connected already"
        if s.get("reason"):
            return f"can't be connected: {s['reason']}"
        if take:
            return None
        if side == "input":
            sink = self.sink()
            if sink is not None and self.stream_endpoints(sink[0], "input", sink[1]) & set(routed):
                return f"the board's AVB input is in use by {self.shown(sink[0])} (take it with \"take\")"
        elif s.get("connected") == "other":
            return "connected to another talker (take it with \"take\")"
        return None

    def shown(self, ident):
        d = self.devices.get(ident)
        return d.shown() if d else ident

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
                if d.kind == "avb":
                    dev["streams"] = [{k: s.get(k) for k in ("direction", "index", "name", "connected",
                                                              "reason")} for s in self.streams_of(d.id)]
                    fed = self._fed()
                    if d.id in fed and len(fed) > 1:
                        dev["sharesOutputsWith"] = [i for i in fed if i != d.id]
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

    def _fed(self):
        """The AVB devices the board's talker feeds, in config order (DQ1:
        they hear the same outputs)."""
        return [i for i in self.devices if any(s.get("direction") == "output" and
                                               s.get("connected") == "board" for s in self.streams_of(i))]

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

    def connect(self, verb, ident, side, stream, take=False):
        """device/connect | disconnect to devd. -> None: sent (the result
        shows in devd's next report)."""
        self._send(f"{verb} {ident} {side} {stream}" + (" take" if take else ""))
        return None


class SimAvb:
    """The simulator's AVDECC controller (D2): made-up AVB entities and the
    board's one sink and one talker, reported as avdecc_controller does
    (avb-devices.json), connected at once when devd asks. Per entity:
    (name, talker channels, listener channels, follows the board's clock
    from its stream input, takes the board's format, connected at plug:
    'both' as macOS connects the Mac, 'other' for a listener someone else
    feeds, or None)."""

    CATALOG = {
        "sim:mac": ("Sim Computer (AVB)", [f"Out {i}" for i in range(1, 9)],
                    [f"In {i}" for i in range(1, 9)], True, True, "both"),
        "sim:avb-interface": ("Sim AVB Interface", [f"Mic {i}" for i in range(1, 9)],
                              [f"Monitor {i}" for i in range(1, 9)], True, True, None),
        "sim:avb-stagebox": ("Sim AVB Stage Box", [f"Stage {i}" for i in range(1, 9)], [],
                             False, True, None),
        "sim:avb-speaker": ("Sim AVB Speaker", [], ["Left", "Right"] + [f"In {i}" for i in range(3, 9)],
                            True, True, None),
        "sim:avb-busy": ("Sim AVB Speaker (in use)", [], [f"In {i}" for i in range(1, 9)],
                         True, True, "other"),
        "sim:avb-24bit": ("Sim AVB 24-bit Device", [f"Out {i}" for i in range(1, 9)],
                          [f"In {i}" for i in range(1, 9)], True, False, None),
    }
    BOARD = "00183efffe000001"

    def __init__(self):
        self.present = []           # ids, in plug order
        self.sink = None            # (id, stream) the board hears
        self.rx = {}                # id -> "board" | "other" | None, its listener stream 0

    @staticmethod
    def eid(ident):
        import zlib                 # the same made-up entity id on every run
        return f"02{zlib.crc32(ident.encode()):014x}"

    def plug(self, ident):
        self.present.append(ident)
        conn = self.CATALOG[ident][5]
        self.rx[ident] = {"both": "board", "other": "other"}.get(conn)
        if conn == "both":
            self.sink = (ident, 0)

    def unplug(self, ident):
        self.present.remove(ident)
        self.rx.pop(ident, None)
        if self.sink and self.sink[0] == ident:
            self.sink = None

    def command(self, text):
        """devd's request ("connect <id> out|in <k> [take]", "disconnect ..."):
        done at once, as the controller would. -> True if anything changed."""
        w = text.split()
        verb, ident, side = w[0], w[1], w[2]
        if ident not in self.present:
            return False
        _n, talks, listens, follows, fits, _c = self.CATALOG[ident]
        if not fits:
            return False
        if verb == "connect" and side == "out" and talks:
            self.sink = (ident, 0)
            if listens and follows and self.rx[ident] is None:     # fed, so it can follow (U15)
                self.rx[ident] = "board"
        elif verb == "connect" and side == "in" and listens and \
                (self.rx[ident] is None or "take" in w[4:]):
            self.rx[ident] = "board"
        elif verb == "disconnect" and side == "out" and self.sink == (ident, 0):
            self.sink = None
        elif verb == "disconnect" and side == "in" and self.rx[ident] == "board":
            self.rx[ident] = None
        else:
            return False
        return True

    def report(self):
        devs = []
        for ident in self.present:
            name, talks, listens, follows, fits, _c = self.CATALOG[ident]
            streams = []
            for direction, labels, conn in (("out", talks, "board" if self.sink == (ident, 0) else None),
                                            ("in", listens, self.rx.get(ident))):
                if labels:
                    streams.append({"direction": direction, "index": 0, "name": f"{name} stream",
                                    "channels": labels, "format": "0205021802006000" if fits else "0205022002006000",
                                    "reason": None if fits else "format", "connected": conn})
            heard = self.sink is not None and self.sink[0] == ident
            clock = "board" if follows and self.rx.get(ident) == "board" else ("mismatch" if heard else "own")
            devs.append({"id": ident, "entity_id": self.eid(ident), "name": name, "state": "ready",
                         "streams": streams, "clock": clock})
        sink = None if self.sink is None else {"talker": self.eid(self.sink[0]), "stream": self.sink[1],
                                               "id": self.sink[0]}
        return {"version": 1, "board": {"entity_id": self.BOARD, "sink": sink}, "devices": devs}


class SimDevices:
    """The simulator's devd: made-up devices, plugged and unplugged by the
    simulator's /<name>/sim/plug and /<name>/sim/unplug "<id>", given ports
    by devd's allocator (devd_pool) on D3's pool of 192 ports, as on the
    board: the computer always there on ports 1-8, the network on 9-16, USB
    devices from 17 on as they are plugged. AVB devices (SimAvb.CATALOG) are
    listed and connected by devd's own AVB code (devd.Devd), on SimAvb's
    made-up network: one talker heard at a time on ports 9-16, every fed
    listener on the same 9-16 out."""

    FIXED = (("computer", "usbDevice", "Computer (USB)", 8, 8),)
    CATALOG = {
        "sim:interface": ("Sim USB Interface", [f"Input {i}" for i in range(1, 5)],
                          [f"Output {i}" for i in range(1, 5)]),
        "sim:big": ("Sim 20-channel Interface", [f"Analogue {i}" for i in range(1, 21)],
                    [f"Line {i}" for i in range(1, 21)]),
        "sim:mic": ("Sim USB Mic", ["Mic"], []),
        "sim:unsupported": ("Sim MIDI Keyboard", [], []),
        **{k: None for k in SimAvb.CATALOG},
    }
    DEFAULT = ("sim:mac", "sim:interface")

    def __init__(self, plugged=DEFAULT, segments=None):
        import devd                 # here: the board's server never needs it
        import devd_pool
        self.avb = SimAvb()
        self.devd = devd.Devd(fs=None, segments=segments or devd_pool.D3, run_dir=None, strings_for=None,
                              unit=lambda *a, **k: None, avb_read=self.avb.report,
                              avb_send=self._avb_send)
        self.pool = self.devd.pool
        self.plugged = []           # USB devices, in plug order
        self.used = set()
        self.version = 0
        self.read_version = -1
        for ident in plugged:
            self.plug(ident)

    def _avb_send(self, text):
        if self.avb.command(text):
            self.version += 1

    def _avb_look(self):
        """What devd does at each look: the report again, the automatic connects."""
        self.devd.avb = self.avb.report()
        self.devd._avb_connects()
        self.devd.avb = self.avb.report()

    def plug(self, ident):
        """-> None, or the reason it can't be plugged."""
        if ident not in self.CATALOG:
            return f"no simulated device {ident!r} (there are {', '.join(sorted(self.CATALOG))})"
        if ident in self.plugged or ident in self.avb.present:
            return f"{ident} is plugged in"
        if ident in SimAvb.CATALOG:
            self.avb.plug(ident)
            self._avb_look()
        else:
            self.plugged.append(ident)
            _name, ins, outs = self.CATALOG[ident]
            if ins or outs:
                self.pool.arrive(ident, "usbHost", len(ins), len(outs))
        self.version += 1
        return None

    def unplug(self, ident):
        if ident in self.avb.present:
            self.avb.unplug(ident)
            self._avb_look()
        elif ident in self.plugged:
            self.plugged.remove(ident)
            self.pool.leave(ident)
            self.pool.grow(lambda i: i in self.used)
        else:
            return f"{ident} isn't plugged in"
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
        self.devd.avb = self.avb.report()
        out += self.devd.avb_devices()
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
        self.devd.command(" ".join(["in-use"] + list(ids)))
        self.used = set(self.devd.in_use)
        if self.pool.grow(lambda i: i in self.used):
            self.version += 1
        self._avb_look()

    def forget(self, ident):
        self.pool.forget(ident)

    def connect(self, verb, ident, side, stream, take=False):
        """device/connect | disconnect, through devd's own checks. -> None
        (done, or nothing to do) or devd's reason."""
        self.devd.avb = self.avb.report()
        answer = self.devd.command(f"{verb} {ident} {side} {stream}" + (" take" if take else ""))
        return None if answer.endswith(": asked") else answer.split(": ", 1)[-1]
