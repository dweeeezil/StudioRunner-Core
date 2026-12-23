#!/usr/bin/env python3
"""
fpgamixer-devd: the board's sound devices and their ports (D1, discovery
proposal sec. 13). Finds every device, names it, gives it ports from the
pool (devd_pool) and starts its bridge. Works for any class-compliant USB
audio device (devd_scan; nothing here knows a vendor or a model, U10).

    finds    the kernel's device events (netlink) for sound cards, USB
             devices and the gadget's UDC, then a rescan; and a rescan every
             RESCAN_S as a safety net
    devices  every USB sound card (devd_scan), "Computer (USB)" (the gadget:
             connected while a computer has configured the board's USB
             device port) and every AVB entity the board's controller found
             (D2: avb_entityd's /run/fpgamixer/avb-devices.json, sec. 14.4)
    ports    devd_pool: D3's pool of 192 ports (TODAY's three segments for
             the tests that use them); stream 0 of each USB device
             (a bridge per further stream comes with D5). The network
             segment belongs to the board's own AVB streams (the pool user
             "network", not listed): the sink's ports in, the source's out.
             A device's AVB channels have the ports of the board stream
             they are connected to: one talker's at a time, every listener
             of the board's talker the same ones (DQ1)
    connects AVB streams (sec. 14.4): a routed talker stream gets the board's
             sink if it is free or its talker has no routed channels (DQ2;
             the controller disconnects the old one first); a routed
             listener stream gets the board's talker unless another talker
             has it (that takes `connect ... take`). Nothing else is ever
             disconnected. Asked again after CONNECT_RETRY_S if it didn't
             happen. A stream the user disconnected (`disconnect`) is left
             alone until they connect it, or it is unrouted and routed again
    bridges  fpgamixer-usbhost-bridge@<hub port>.service per USB device with
             ports, its arguments in /run/fpgamixer/usbhost/<hub port>.env;
             started, restarted when its card number or ports change,
             stopped when it goes. The computer's and the network's (the
             USB bridge, the AVB engine) are always running: their ports are
             in /run/fpgamixer/ports/computer.env and network.env (POOL_ARGS,
             read by their units), written when they change; a unit is
             restarted only if its file changed under it, so a restart of
             devd never pauses the board's talker
    reports  /run/fpgamixer/devices.json (replaced whole on each change):
             what is there now. The server keeps the history (endpoint
             numbers, devices seen before, names given by the user)
    keeps    /var/lib/fpgamixer/devd.json: each device's last ports, and the
             channel names read from devices (read once, not on every plug)
    hears    /run/fpgamixer/devd.sock (datagrams, from the server):
               forget <id>          drop a missing device's ports
               in-use <id> <id> ... the devices with routed channels (the
                                    whole set each time): they don't grow.
                                    An AVB stream with routed channels is
                                    <id>@input:<k> or <id>@output:<k>
               connect <id> input|output <k> [take]
               disconnect <id> input|output <k>
                                    to the controller (avb.sock), checked
               avb                  avb_entityd: its report changed

Runs as root (usbfs, systemctl). devd.py [--state FILE] [--run DIR] [--no-units] [-v]
"""

import argparse
import json
import os
import select
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devd_pool                                 # noqa: E402
import devd_scan                                 # noqa: E402

RUN_DIR = "/run/fpgamixer"
STATE_FILE = "/var/lib/fpgamixer/devd.json"
BRIDGE_UNIT = "fpgamixer-usbhost-bridge@{}.service"
PORTS_DIR = "ports"              # under RUN_DIR: the always-running bridges' ports
PORT_UNITS = {"computer": "fpgamixer-usb-bridge.service", "network": "fpgamixer-avb-engine.service"}
RESCAN_S = 5.0
SETTLE_S = 0.5                   # after an event, wait for the rest of the device's files
NETLINK_KOBJECT_UEVENT = 15
EVENT_SUBSYSTEMS = (b"SUBSYSTEM=sound", b"SUBSYSTEM=usb", b"SUBSYSTEM=udc")

# The board's own devices: (id, kind, name, inputs, outputs). Today's links:
# the computer 8 / 8 (16 / 8 comes with D3).
COMPUTER = ("computer", "usbDevice", "Computer (USB)", 8, 8)
# The board's AVB streams, one each way (D2): a pool user, not a device.
BOARD_AVB = ("network", "avb", 8, 8)
AVB_REPORT = "avb-devices.json"
AVB_SOCK = "avb.sock"
CONNECT_RETRY_S = 10.0
# The mixer's side -> the controller's (the device's own side)
AVB_SIDE = {"input": "out", "output": "in"}


def log(msg):
    print(f"fpgamixer-devd: {msg}", flush=True)


def write_json(path, data):
    """Replace path whole: a reader never sees half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def systemctl(*args, wait=False):
    """Without waiting for the unit (devd keeps answering events), unless wait."""
    subprocess.run(["systemctl", *([] if wait else ["--no-block"]), *args], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_avb(path):
    """avb_entityd's report, or None (not there, unreadable, another version)."""
    try:
        with open(path) as f:
            r = json.load(f)
        return r if isinstance(r, dict) and r.get("version") == 1 else None
    except (OSError, ValueError):
        return None


def datagram_sender(path):
    def send(text):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(text.encode(), path)
            return True
        except OSError as e:
            log(f"could not tell avb_entityd {text!r} ({e})")
            return False
    return send


def avb_key(dev):
    """What a controller device is recognised by: its MAC, or None without
    one. Not its entity id nor its entity model id: macOS counts both up
    each time the board is enabled on the Mac (bench 2026-12-22)."""
    mac = dev.get("mac")
    return mac.lower() if isinstance(mac, str) and mac else None


def stream_token(token):
    """'<id>@input:<k>' -> (id, 'input', k); anything else -> None."""
    ident, at, rest = token.rpartition("@")
    side, colon, k = rest.partition(":")
    if at and colon and side in AVB_SIDE and k.isdigit() and ident:
        return ident, side, int(k)
    return None


def link_args(alloc, seg):
    """The link options of a bridge on these blocks, or None. The pool (D3,
    a segment with no link card): -l pool:<first port in> -L pool:<first
    port out>, a direction without ports taking the other's (it isn't
    opened). A link card (TODAY's): -l <card>; its channels are the
    segment's ports in order, so a block must start at the segment's first
    port (it always does: one device per link)."""
    if alloc.total == 0 or seg is None:
        return None
    if not seg.link:
        i = alloc.inp.start if alloc.inp.n else alloc.out.start
        o = alloc.out.start if alloc.out.n else alloc.inp.start
        return ["-l", f"pool:{i}", "-L", f"pool:{o}"]
    for b in (alloc.inp, alloc.out):
        if b.n and b.start != seg.first:
            return None
    return ["-l", seg.link]


def bridge_args(card, alloc, seg):
    """The bridge's arguments for a card's stream 0 on its ports, or None if
    it has none it can run (link_args)."""
    s = card.streams[0] if card.streams else None
    link = link_args(alloc, seg)
    if s is None or link is None:
        return None
    args = ["-c", str(card.number)] + link
    for flag, d, b in (("-i -f -r -I", s.inputs, alloc.inp), ("-o -F -R -O", s.outputs, alloc.out)):
        if d is not None and b.n:
            n, f, r, carried = flag.split()
            args += [n, str(d.choice.channels), f, d.choice.format, r, str(d.choice.rate), carried, str(b.n)]
    return args


class Devd:
    """The state and the decisions, without the sockets (main() wires them):
    reconcile() after any event; command() for the server's datagrams."""

    def __init__(self, fs=None, segments=devd_pool.D3, state=None, run_dir=RUN_DIR,
                 strings_for=devd_scan.usb_strings, unit=systemctl, save=None,
                 avb_read=None, avb_send=None, clock=time.monotonic):
        state = state or {}
        self.fs = fs
        self.pool = devd_pool.Pool(segments, state.get("blocks"))
        self.names = {k: {int(i): v for i, v in n.items()} for k, n in state.get("names", {}).items()}
        self.avb_known = {k: v for k, v in state.get("avb", {}).items() if "/" not in k}  # MAC -> its id
        self.avb_cid = {}        # that id -> the controller's id for it now (its entity id may change)
        self.avb_seen = {}       # every controller id seen -> the id it is known by
        self.run_dir = run_dir
        self.strings_for = strings_for
        self.unit = unit
        self.save = save or (lambda st: None)
        self.in_use = set()
        self.routed = set()      # (id, 'input'|'output', stream): AVB streams with routed channels
        self.avb_read = avb_read or (lambda: read_avb(os.path.join(run_dir, AVB_REPORT)))
        self.avb_send = avb_send or datagram_sender(os.path.join(run_dir, AVB_SOCK))
        self.clock = clock
        self.avb = None          # the controller's last report
        self.asked = {}          # (id, side, stream) -> when its connect was asked for
        self.held = set()        # (id, side, stream): disconnected by the user, not connected again
        self.cards = {}          # id -> devd_scan.Card, present now
        self.bridges = {}        # unit instance -> its arguments, running
        self.report = None
        self.pool.arrive(*COMPUTER[:2], *COMPUTER[3:])
        self.pool.arrive(*BOARD_AVB)
        self.ports_files = {}    # pool user -> what its ports file holds

    # ----- channel names: read once per device -----

    def _strings(self, card, indexes):
        """The channel names, read from the device only the first time it is
        seen (by its identity); a string that couldn't be read is remembered
        as empty, and the channel keeps its number."""
        have = self.names.get(card.id, {})
        missing = [i for i in indexes if i not in have]
        if missing and self.strings_for:
            got = self.strings_for(card, missing)
            have = {**have, **got, **{i: "" for i in missing if i not in got}}
            self.names[card.id] = have
        return {i: v for i, v in have.items() if v}

    def _scan(self):
        return devd_scan.scan(self.fs, self._strings)

    # ----- the work -----

    def reconcile(self):
        """Look again; arrive / leave / grow; start, restart and stop bridges;
        write the report if it changed. -> True if anything changed."""
        cards = {c.id: c for c in self._scan()}
        for ident in [i for i in self.cards if i not in cards]:
            self.pool.leave(ident)
            log(f"{ident} gone")
        for ident, c in cards.items():
            if ident not in self.pool.present and c.supported and c.streams:
                s = c.streams[0]
                a = self.pool.arrive(ident, "usbHost", s.inputs.choice.channels if s.inputs else 0,
                                     s.outputs.choice.channels if s.outputs else 0)
                log(f"{ident} ({c.name}) arrived: {self._ports(a)}")
        self.cards = cards
        for ident in self.pool.grow(lambda i: i in self.in_use):
            log(f"{ident} grew: {self._ports(self.pool.present[ident])}")
        self._bridges()
        self._ports_files()
        self.avb = self.avb_read()
        self._avb_connects()
        return self._write()

    # ----- AVB streams -----

    def _avb_devices(self):
        """The controller's devices by the id each is known by. A device is
        known by its MAC (avb_key): macOS gives itself a new entity id and
        model id each time the board is enabled on the Mac, and a device that
        comes back must keep its endpoints and routing."""
        raw = [d for d in (self.avb or {}).get("devices", [])
               if isinstance(d, dict) and isinstance(d.get("id"), str)]
        raw.sort(key=lambda d: self.avb_known.get(avb_key(d)) != d["id"])   # the original first
        devs, self.avb_cid = {}, {}
        for d in raw:
            key = avb_key(d)
            ident = self.avb_known.get(key, d["id"]) if key else d["id"]
            if ident in devs:
                ident = d["id"]                  # two at once with one MAC and model: the other is new
            elif key and key not in self.avb_known:
                self.avb_known[key] = ident
                self.save(self.state())
            devs[ident] = {**d, "id": ident}
            self.avb_cid[ident] = d["id"]
            self.avb_seen[d["id"]] = ident
        return devs

    def _cid(self, ident):
        """The controller's id for a device devd knows as ident."""
        return self.avb_cid.get(ident, ident)

    def _sink(self):
        s = ((self.avb or {}).get("board") or {}).get("sink")
        if not (isinstance(s, dict) and "id" in s):
            return None
        self._avb_devices()                      # avb_seen as of this report
        return self.avb_seen.get(s["id"], s["id"]), int(s["stream"])   # also a departed entity's

    @staticmethod
    def _stream(dev, side, k):
        """The controller's stream of dev for the mixer's side ('input' is
        its talker), or None."""
        for s in dev.get("streams", []) if dev else []:
            if s.get("direction") == AVB_SIDE[side] and s.get("index") == k:
                return s
        return None

    def _sink_in_use(self, ident=None):
        """The sink is held by a talker with routed channels, other than
        ident (a device coming back is still bound to its old entity)."""
        sink = self._sink()
        return sink is not None and sink[0] != ident and (sink[0], "input", sink[1]) in self.routed

    def _avb_connects(self):
        devs, now = self._avb_devices(), self.clock()
        sink_given = False
        for key in sorted(self.routed):
            ident, side, k = key
            dev = devs.get(ident)
            s = self._stream(dev, side, k)          # None too while it is being read
            if s is None or s.get("reason") or s.get("connected") == "board" or key in self.held:
                continue
            if side == "input":
                if sink_given or self._sink_in_use(ident):
                    continue                         # DQ2: the sink's talker is in use
                sink_given = True
            elif s.get("connected") is not None:
                continue                             # busy: only `connect ... take` takes it
            if now - self.asked.get(key, -CONNECT_RETRY_S) < CONNECT_RETRY_S:
                continue
            self.asked[key] = now
            log(f"connecting {ident} {side} stream {k} (routed)")
            self.avb_send(f"connect {self._cid(ident)} {AVB_SIDE[side]} {k}")

    @staticmethod
    def _ports(a):
        if a.total == 0:
            return "no room"
        parts = [f"{name} {b.start}-{b.start + b.n - 1}" for name, b in (("in", a.inp), ("out", a.out)) if b.n]
        return ", ".join(parts) + (" (short)" if a.short else "")

    def _bridges(self):
        want = {}
        for ident, c in self.cards.items():
            a = self.pool.present.get(ident)
            if a is None:
                continue
            args = bridge_args(c, a, self.pool.segment(a.segment) if a.segment else None)
            if args is not None:
                want[c.port] = args
        for inst in [i for i in self.bridges if i not in want]:
            self.unit("stop", BRIDGE_UNIT.format(inst))
            self._env_remove(inst)
            del self.bridges[inst]
            log(f"bridge {inst} stopped")
        for inst, args in want.items():
            if self.bridges.get(inst) == args:
                continue
            self._env_write(inst, args)
            self.unit("restart", BRIDGE_UNIT.format(inst))
            self.bridges[inst] = args
            log(f"bridge {inst}: {' '.join(args)}")

    def _ports_files(self):
        """The computer's and the network's ports, for their units. Each is
        written when it differs from what is there; a unit is restarted only
        when a file it may have read already changed (not when it is
        written the first time: the unit retries until it is there)."""
        if self.run_dir is None:
            return
        for user, unit in PORT_UNITS.items():
            a = self.pool.present[user]
            link = link_args(a, self.pool.segment(a.segment) if a.segment else None)
            if link is None:                     # never: they arrive first, on an empty pool
                continue
            text = f"POOL_ARGS={' '.join(link)}\n"
            if self.ports_files.get(user) == text:
                continue
            path = os.path.join(self.run_dir, PORTS_DIR, f"{user}.env")
            try:
                with open(path) as f:
                    old = f.read()
            except OSError:
                old = None
            self.ports_files[user] = text
            if old == text:
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w") as f:
                f.write(text)
            os.replace(path + ".tmp", path)
            log(f"{user}: {text.strip()}")
            if old is not None:
                self.unit("try-restart", unit)

    def _env_path(self, inst):
        return os.path.join(self.run_dir, "usbhost", f"{inst}.env")

    def _env_write(self, inst, args):
        path = self._env_path(inst)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            f.write(f"USBHOST_ARGS={' '.join(args)}\n")
        os.replace(path + ".tmp", path)

    def _env_remove(self, inst):
        try:
            os.remove(self._env_path(inst))
        except FileNotFoundError:
            pass

    # ----- the report -----

    def _channels(self, labels, alloc, direction, runs):
        return [{"label": lab, "port": alloc.port(direction, i) if (alloc and runs) else None}
                for i, lab in enumerate(labels)]

    def avb_devices(self):
        """The controller's devices as devd lists them. Channels have the
        ports of the board stream they are connected to (None otherwise)."""
        a = self.pool.present[BOARD_AVB[0]]
        sink = self._sink()
        out = []
        for ident, d in self._avb_devices().items():
            dev = {"id": ident, "kind": "avb", "name": str(d.get("name", ident)),
                   "inputs": [], "outputs": [], "streams": []}
            if d.get("state") == "unreadable":
                out.append({**dev, "state": "available", "supported": False,
                            "reason": "doesn't answer the controller"})
                continue
            connected = False
            talks = False
            for s in d.get("streams", []):
                side = "input" if s.get("direction") == "out" else "output"
                mine = s.get("connected") == "board"
                connected |= mine
                talks |= side == "input"
                direction = "in" if side == "input" else "out"
                for i, lab in enumerate(s.get("channels", [])):
                    dev[side + "s"].append({"label": str(lab), "stream": s.get("index", 0),
                                            "port": a.port(direction, i) if mine else None})
                dev["streams"].append({"direction": side, "index": s.get("index", 0),
                                       "name": str(s.get("name", "")), "connected": s.get("connected"),
                                       "reason": s.get("reason")})
            sink_elsewhere = sink is not None and sink[0] != ident
            dev.update(state="connected" if connected else "available", supported=True,
                       clock=d.get("clock", "unknown"),
                       room="none" if talks and sink_elsewhere and not connected else "ok")
            out.append(dev)
        return out

    def devices(self):
        out = []
        ident, kind, name, n_in, n_out = COMPUTER
        a = self.pool.present[ident]
        out.append({"id": ident, "kind": kind, "name": name, "supported": True,
                    "state": "connected" if devd_scan.computer_connected(self.fs) else "missing",
                    "clock": "board", "room": "ok",
                    "inputs": [{"label": str(i + 1), "port": a.port("in", i)} for i in range(n_in)],
                    "outputs": [{"label": str(i + 1), "port": a.port("out", i)} for i in range(n_out)]})
        out += self.avb_devices()
        for ident, c in sorted(self.cards.items(), key=lambda kv: kv[1].number):
            a = self.pool.present.get(ident)
            dev = {"id": ident, "kind": "usbHost", "name": c.name, "state": "connected",
                   "supported": c.supported, "clock": "resampled", "inputs": [], "outputs": []}
            if not c.supported:
                dev["reason"] = c.reason
            else:
                dev["room"] = "none" if a.total == 0 else ("short" if a.short else "ok")
            for s in c.streams:
                runs = s.index == 0                  # D5: a bridge per stream
                for key, d, direction in (("inputs", s.inputs, "in"), ("outputs", s.outputs, "out")):
                    if d is not None:
                        chans = self._channels(d.labels, a, direction, runs)
                        for ch in chans:
                            ch["stream"] = s.index
                        dev[key] += chans
                        if d.choice.rate != devd_scan.RATE:
                            dev["rate"] = d.choice.rate
            out.append(dev)
        return out

    def state(self):
        return {"version": 1, "blocks": self.pool.state(),
                "names": {k: {str(i): v for i, v in n.items()} for k, n in self.names.items()},
                "avb": dict(self.avb_known)}

    def _write(self):
        report = {"version": 1, "devices": self.devices()}
        if report == self.report:
            return False
        self.report = report
        write_json(os.path.join(self.run_dir, "devices.json"), report)
        self.save(self.state())
        return True

    # ----- the server's datagrams -----

    def command(self, text):
        """'forget <id>' or 'in-use <id> ...'. -> an answer for the log."""
        words = text.split()
        if not words:
            return "empty"
        if words[0] == "forget" and len(words) == 2:
            ident = words[1]
            if ident in self.pool.present:
                return f"forget {ident}: connected"
            self.pool.forget(ident)
            self.names.pop(ident, None)
            self.avb_known = {k: v for k, v in self.avb_known.items() if v != ident}   # back: new
            self.avb_seen = {k: v for k, v in self.avb_seen.items() if v != ident}
            self.save(self.state())
            return f"forgot {ident}"
        if words[0] == "in-use":
            streams = {t for t in map(stream_token, words[1:]) if t}
            self.in_use = {(stream_token(w) or (w,))[0] for w in words[1:]}
            self.routed = streams
            self.held &= streams                   # unrouted: routing it again connects it
            return f"in use: {len(self.in_use)}, AVB streams {len(streams)}"
        if words[0] in ("connect", "disconnect"):
            return self._avb_command(words)
        if words[0] == "avb":
            return "avb: report changed"
        return f"unknown: {words[0]}"

    def _avb_command(self, words):
        """device/connect | disconnect, from the server, to the controller."""
        take = words[0] == "connect" and len(words) == 5 and words[4] == "take"
        if len(words) != 4 + take or words[2] not in AVB_SIDE or not words[3].isdigit():
            return f"{' '.join(words)}: not a command"
        ident, side, k = words[1], words[2], int(words[3])
        what = f"{words[0]} {ident} {side} {k}"
        dev = self._avb_devices().get(ident)
        s = self._stream(dev, side, k)
        if dev is None or dev.get("state") != "ready":
            return f"{what}: not available"
        if s is None:
            return f"{what}: no such stream"
        if words[0] == "connect":
            if s.get("reason"):
                return f"{what}: {s['reason']}"
            if side == "input" and not take and self._sink_in_use(ident) and s.get("connected") != "board":
                return f"{what}: the board's sink is in use"
        elif s.get("connected") != "board":
            return f"{what}: not connected"
        if words[0] == "connect":
            self.held.discard((ident, side, k))
        else:
            self.held.add((ident, side, k))          # routed or not: stays disconnected
        self.avb_send(f"{words[0]} {self._cid(ident)} {AVB_SIDE[side]} {k}" + (" take" if take else ""))
        return f"{what}: asked"


# ----- the service -----

def netlink_socket():
    s = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
    s.bind((os.getpid(), 1))
    return s


def command_socket(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.bind(path)
    os.chmod(path, 0o660)
    return s


def load_state(path):
    try:
        with open(path) as f:
            st = json.load(f)
        return st if st.get("version") == 1 else {}
    except (OSError, ValueError):
        return {}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--state", default=STATE_FILE)
    p.add_argument("--run", default=RUN_DIR)
    p.add_argument("--no-units", action="store_true",
                   help="log the bridges' start and stop instead of doing them (tests)")
    p.add_argument("-v", action="store_true")
    a = p.parse_args(argv)

    unit = (lambda *args, wait=False: log(f"(not done) systemctl {' '.join(args)}")) if a.no_units else systemctl
    d = Devd(fs=devd_scan.RealFs(), state=load_state(a.state), run_dir=a.run,
             save=lambda st: write_json(a.state, st), unit=unit)
    nl = netlink_socket()
    cmd = command_socket(os.path.join(a.run, "devd.sock"))
    # bridges left by an earlier run: devd starts the ones it wants itself
    unit("stop", BRIDGE_UNIT.format("*"), wait=True)
    log(f"started; pool {', '.join(f'{s.name} {s.first}-{s.first + s.count - 1}' for s in d.pool.segments)}")
    d.reconcile()
    due = time.monotonic() + RESCAN_S
    while True:
        ready, _, _ = select.select([nl, cmd], [], [], max(0.0, due - time.monotonic()))
        if nl in ready:
            msg = nl.recv(65536)
            if any(k in msg for k in EVENT_SUBSYSTEMS):
                due = min(due, time.monotonic() + SETTLE_S)
        if cmd in ready:
            text = cmd.recv(4096).decode("utf-8", "replace")
            log(d.command(text))
            due = time.monotonic()               # in-use / forget may free or grow something
        if time.monotonic() >= due:
            d.reconcile()
            due = time.monotonic() + RESCAN_S


if __name__ == "__main__":
    main()
