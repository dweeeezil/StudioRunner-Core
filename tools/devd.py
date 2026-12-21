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
             device port) and "Network (AVB)" (the board's own stream each
             way, until D2 names what is connected)
    ports    devd_pool: today's three segments; stream 0 of each USB device
             (a bridge per further stream comes with D5)
    bridges  fpgamixer-usbhost-bridge@<hub port>.service per USB device with
             ports, its arguments in /run/fpgamixer/usbhost/<hub port>.env;
             started, restarted when its card number or ports change,
             stopped when it goes
    reports  /run/fpgamixer/devices.json (replaced whole on each change):
             what is there now. The server keeps the history (endpoint
             numbers, devices seen before, names given by the user)
    keeps    /var/lib/fpgamixer/devd.json: each device's last ports, and the
             channel names read from devices (read once, not on every plug)
    hears    /run/fpgamixer/devd.sock (datagrams, from the server):
               forget <id>          drop a missing device's ports
               in-use <id> <id> ... the devices with routed channels (the
                                    whole set each time): they don't grow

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
RESCAN_S = 5.0
SETTLE_S = 0.5                   # after an event, wait for the rest of the device's files
NETLINK_KOBJECT_UEVENT = 15
EVENT_SUBSYSTEMS = (b"SUBSYSTEM=sound", b"SUBSYSTEM=usb", b"SUBSYSTEM=udc")

# The board's own devices: (id, kind, name, inputs, outputs). Today's links:
# the computer 8 / 8 (16 / 8 comes with D3), the network one stream each way.
COMPUTER = ("computer", "usbDevice", "Computer (USB)", 8, 8)
NETWORK = ("network", "avb", "Network (AVB)", 8, 8)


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


def bridge_args(card, alloc, seg):
    """The bridge's arguments for a card's stream 0 on its ports, or None if
    it has none it can run. The link's channels are the segment's ports in
    order, so a block must start at the segment's first port (it always does
    today: one device per link)."""
    s = card.streams[0] if card.streams else None
    if s is None or alloc.total == 0 or seg is None or not seg.link:
        return None
    for b in (alloc.inp, alloc.out):
        if b.n and b.start != seg.first:
            return None
    args = ["-c", str(card.number), "-l", seg.link]
    for flag, d, b in (("-i -f -r -I", s.inputs, alloc.inp), ("-o -F -R -O", s.outputs, alloc.out)):
        if d is not None and b.n:
            n, f, r, carried = flag.split()
            args += [n, str(d.choice.channels), f, d.choice.format, r, str(d.choice.rate), carried, str(b.n)]
    return args


class Devd:
    """The state and the decisions, without the sockets (main() wires them):
    reconcile() after any event; command() for the server's datagrams."""

    def __init__(self, fs=None, segments=devd_pool.TODAY, state=None, run_dir=RUN_DIR,
                 strings_for=devd_scan.usb_strings, unit=systemctl, save=None):
        state = state or {}
        self.fs = fs
        self.pool = devd_pool.Pool(segments, state.get("blocks"))
        self.names = {k: {int(i): v for i, v in n.items()} for k, n in state.get("names", {}).items()}
        self.run_dir = run_dir
        self.strings_for = strings_for
        self.unit = unit
        self.save = save or (lambda st: None)
        self.in_use = set()
        self.cards = {}          # id -> devd_scan.Card, present now
        self.bridges = {}        # unit instance -> its arguments, running
        self.report = None
        for ident, kind, _name, n_in, n_out in (COMPUTER, NETWORK):
            self.pool.arrive(ident, kind, n_in, n_out)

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
        return self._write()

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

    def devices(self):
        out = []
        for ident, kind, name, n_in, n_out in (COMPUTER, NETWORK):
            a = self.pool.present[ident]
            state = "connected" if ident != "computer" or devd_scan.computer_connected(self.fs) else "missing"
            out.append({"id": ident, "kind": kind, "name": name, "state": state, "supported": True,
                        "clock": "board", "room": "ok",
                        "inputs": [{"label": str(i + 1), "port": a.port("in", i)} for i in range(n_in)],
                        "outputs": [{"label": str(i + 1), "port": a.port("out", i)} for i in range(n_out)]})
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
                "names": {k: {str(i): v for i, v in n.items()} for k, n in self.names.items()}}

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
            self.save(self.state())
            return f"forgot {ident}"
        if words[0] == "in-use":
            self.in_use = set(words[1:])
            return f"in use: {len(self.in_use)}"
        return f"unknown: {words[0]}"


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
