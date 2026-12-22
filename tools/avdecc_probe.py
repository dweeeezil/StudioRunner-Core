#!/usr/bin/env python3
"""
A minimal AVDECC controller for bench checks (Phase 10). Linux, root (raw
sockets), standard library + avdecc_pdu / avdecc_model from this directory.

    avdecc_probe.py -i IF discover             ENTITY_DISCOVER; list who answers
    avdecc_probe.py -i IF read ENTITY_ID       enumerate the entity model the
                                               way a controller does, print it
    avdecc_probe.py -i IF connect TALKER LISTENER
                                               ACMP CONNECT_RX (talker stream 0
                                               -> listener stream 0)
    avdecc_probe.py -i IF disconnect TALKER LISTENER
    avdecc_probe.py -i IF rxstate LISTENER     ACMP GET_RX_STATE
    avdecc_probe.py -i IF dump [ENTITY_ID ...] [-o FILE]
                                               every descriptor and the state of
                                               every stream, raw, as JSON (all
                                               entities that answer if no id is
                                               given). Reads only: changes nothing.

ENTITY_ID etc. are 16 hex digits (as `discover` prints them). Used against
avb_entityd on a veth pair (the VM test) and, if needed, on the bench.
"""

import argparse
import json
import os
import random
import select
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import avdecc_model as M     # noqa: E402
import avdecc_pdu as P       # noqa: E402

CONTROLLER_ID = 0x0200000000C0FFEE     # locally administered, for the probe
NAMES = {v: k for k, v in vars(M).items() if k.isupper() and isinstance(v, int)
         and k in ("ENTITY", "CONFIGURATION", "AUDIO_UNIT", "STREAM_INPUT", "STREAM_OUTPUT",
                   "AVB_INTERFACE", "CLOCK_SOURCE", "LOCALE", "STRINGS", "STREAM_PORT_INPUT",
                   "STREAM_PORT_OUTPUT", "AUDIO_CLUSTER", "AUDIO_MAP", "CLOCK_DOMAIN")}


class Probe:
    def __init__(self, ifname, sock=None, mac=None):
        """sock and mac: for tests, a stand-in for the raw socket."""
        if sock is not None:
            self.s, self.mac = sock, mac
        else:
            self.s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW,
                                   socket.htons(P.AVTP_ETHERTYPE))
            self.s.bind((ifname, P.AVTP_ETHERTYPE))
            idx = socket.if_nametoindex(ifname)
            self.s.setsockopt(263, 1, struct.pack("iHH8s", idx, 0, 6, P.ADP_ACMP_MAC + b"\0\0"))
            with open(f"/sys/class/net/{ifname}/address") as f:
                self.mac = bytes.fromhex(f.read().strip().replace(":", ""))
        self.seq = random.randrange(0x10000)
        self.macs = {}                       # entity id -> MAC (from its ADP)

    def send(self, dst, pdu):
        self.s.send(P.eth_frame(dst, self.mac, pdu))

    def recv(self, timeout, want):
        """Frames until want(src, pdu) returns something, or the timeout."""
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            r, _, _ = select.select([self.s], [], [], left)
            if not r:
                return None
            data, addr = self.s.recvfrom(2048)
            if addr[2] == 4:                                  # our own
                continue
            pdu = data[14:]
            if pdu and pdu[0] == P.SUBTYPE_ADP:
                a = P.unpack_adp(pdu)
                self.macs[a["entity_id"]] = data[6:12]
            v = want(data[6:12], pdu)
            if v is not None:
                return v

    def discover(self, timeout=2.0):
        self.send(P.ADP_ACMP_MAC, P.pack_adp(P.ADP_ENTITY_DISCOVER, 0, 0, 0, 0, 0, 0, 0,
                                             0, 0, 0, 0, 0))
        found = {}

        def want(src, pdu):
            if pdu and pdu[0] == P.SUBTYPE_ADP:
                a = P.unpack_adp(pdu)
                if a["message_type"] == P.ADP_ENTITY_AVAILABLE:
                    found[a["entity_id"]] = a
        self.recv(timeout, want)
        return found

    def aem(self, target, cmd, payload, timeout=1.0):
        mac = self.macs.get(target)
        if mac is None:
            self.discover(1.0)
            mac = self.macs.get(target)
            if mac is None:
                raise SystemExit(f"entity {target:016x} not found")
        self.seq = (self.seq + 1) & 0xFFFF
        seq = self.seq
        self.send(mac, P.pack_aem(P.AECP_AEM_COMMAND, 0, target, CONTROLLER_ID, seq,
                                  P.CMD[cmd], payload))

        def want(src, pdu):
            if pdu and pdu[0] == P.SUBTYPE_AECP:
                d = P.unpack_aecp(pdu)
                if d["message_type"] == P.AECP_AEM_RESPONSE and d["sequence_id"] == seq \
                        and d["controller"] == CONTROLLER_ID:
                    return d
        r = self.recv(timeout, want)
        if r is None:
            raise SystemExit(f"no response to {cmd}")
        return r

    def read_descriptor(self, target, dtype, index):
        r = self.aem(target, "READ_DESCRIPTOR", struct.pack(">HHHH", 0, 0, dtype, index))
        return r["status"], r["payload"][4:]

    def acmp(self, name, talker=0, listener=0, timeout=5.0, **kw):
        self.seq = (self.seq + 1) & 0xFFFF
        seq = self.seq
        self.send(P.ADP_ACMP_MAC, P.pack_acmp(P.ACMP[name], controller=CONTROLLER_ID,
                                              talker=talker, listener=listener, sequence_id=seq,
                                              **kw))
        resp = P.ACMP[name.replace("COMMAND", "RESPONSE")]

        def want(src, pdu):
            if pdu and pdu[0] == P.SUBTYPE_ACMP:
                a = P.unpack_acmp(pdu)
                if a["message_type"] == resp and a["sequence_id"] == seq and \
                        a["controller"] == CONTROLLER_ID:
                    return a
        r = self.recv(timeout, want)
        if r is None:
            raise SystemExit(f"no {name.replace('COMMAND', 'RESPONSE')}")
        return r


# ------------------------------------------------------------------ dump
#
# D2 step 0 (discovery proposal sec. 14.6): a real entity's model, raw, as the
# test fixture for the controller. Only reads: READ_DESCRIPTOR, GET_* (AEM)
# and GET_RX_STATE / GET_TX_STATE (ACMP).

AEM_IN_PROGRESS = 9                     # a final response follows
MAX_DESCRIPTORS = 4096
TRIES = 2
# the audio unit's (number, base) pairs at 72 that are port descriptors:
# stream port input / output, external port input / output, internal port
# input / output (IEEE 1722.1-2013 descriptor types 0x0E-0x13)
AUDIO_UNIT_PORTS = (0x000E, 0x000F, 0x0010, 0x0011, 0x0012, 0x0013)


def type_name(t):
    return NAMES.get(t, f"0x{t:04x}")


class Dumper:
    """One entity: every descriptor reachable from its current configuration,
    then the read-only state commands. Nothing it sends changes the entity."""

    def __init__(self, probe, target, log=lambda s: None):
        self.p, self.target, self.log = probe, target, log
        self.descriptors = {}          # (type, index) -> {"status", "hex"} or {"status": None}
        self.commands = []
        self.config = 0
        self.timeout = 1.0

    def aem(self, cmd, payload, timeout=None):
        """The final response, or None after TRIES timeouts. No exceptions."""
        timeout = self.timeout if timeout is None else timeout
        for _ in range(TRIES):
            try:
                r = self.p.aem(self.target, cmd, payload, timeout)
            except SystemExit:
                continue
            while r is not None and r["status"] == AEM_IN_PROGRESS:
                seq = r["sequence_id"]
                r = self.p.recv(timeout, lambda src, pdu, seq=seq: (
                    P.unpack_aecp(pdu) if pdu and pdu[0] == P.SUBTYPE_AECP
                    and P.unpack_aecp(pdu)["sequence_id"] == seq
                    and P.unpack_aecp(pdu)["message_type"] == P.AECP_AEM_RESPONSE
                    and P.unpack_aecp(pdu)["status"] != AEM_IN_PROGRESS else None))
            if r is not None:
                return r
        return None

    def read(self, dtype, index):
        key = (dtype, index)
        if key in self.descriptors:
            return self.descriptors[key].get("bytes")
        if len(self.descriptors) >= MAX_DESCRIPTORS:
            return None
        cfg = 0 if dtype == M.ENTITY else self.config
        r = self.aem("READ_DESCRIPTOR", struct.pack(">HHHH", cfg, 0, dtype, index))
        if r is None:
            self.descriptors[key] = {"status": None}
            return None
        d = r["payload"][4:] if r["status"] == P.AEM_SUCCESS else None
        self.descriptors[key] = {"status": r["status"], "bytes": d}
        return d

    @staticmethod
    def pairs(d, count_at, offset_at):
        if d is None or len(d) < max(count_at, offset_at) + 2:
            return []
        n, off = struct.unpack_from(">H", d, count_at)[0], struct.unpack_from(">H", d, offset_at)[0]
        return [struct.unpack_from(">HH", d, off + 4 * i) for i in range(n)
                if off + 4 * i + 4 <= len(d)]

    def walk(self):
        ent = self.read(M.ENTITY, 0)
        if ent is None:
            return
        if len(ent) >= 312:
            self.config = struct.unpack_from(">H", ent, 310)[0]
        cfg = self.read(M.CONFIGURATION, self.config)
        for dtype, count in self.pairs(cfg, 70, 72):           # descriptor_counts
            for i in range(count):
                self.read(dtype, i)
        for (dtype, index), v in list(self.descriptors.items()):
            d = v.get("bytes")
            if dtype == M.AUDIO_UNIT and d is not None and len(d) >= 72 + 4 * len(AUDIO_UNIT_PORTS):
                for k, ptype in enumerate(AUDIO_UNIT_PORTS):
                    n, base = struct.unpack_from(">HH", d, 72 + 4 * k)
                    for i in range(base, base + n):
                        self.read(ptype, i)
        for (dtype, index), v in list(self.descriptors.items()):
            d = v.get("bytes")
            if dtype in (M.STREAM_PORT_INPUT, M.STREAM_PORT_OUTPUT) and d is not None and len(d) >= 20:
                nc, bc, nm, bm = struct.unpack_from(">HHHH", d, 12)
                for i in range(bc, bc + nc):
                    self.read(M.AUDIO_CLUSTER, i)
                for i in range(bm, bm + nm):
                    self.read(M.AUDIO_MAP, i)
            elif dtype == M.LOCALE and d is not None and len(d) >= 72:
                ns, bs = struct.unpack_from(">HH", d, 68)
                for i in range(bs, bs + ns):
                    self.read(M.STRINGS, i)
            elif dtype == M.CLOCK_DOMAIN and d is not None and len(d) >= 76:
                off, n = struct.unpack_from(">HH", d, 72)
                for i in range(n):
                    if off + 2 * i + 2 <= len(d):
                        self.read(M.CLOCK_SOURCE, struct.unpack_from(">H", d, off + 2 * i)[0])

    def state(self):
        def ask(cmd, payload):
            r = self.aem(cmd, payload)
            self.commands.append({"command": cmd, "payload": payload.hex(),
                                  "status": None if r is None else r["status"],
                                  "response": None if r is None else r["payload"].hex()})
        ask("GET_CONFIGURATION", b"")
        for (dtype, index) in sorted(self.descriptors):
            if self.descriptors[(dtype, index)].get("bytes") is None:
                continue
            one = struct.pack(">HH", dtype, index)
            if dtype in (M.STREAM_INPUT, M.STREAM_OUTPUT):
                ask("GET_STREAM_FORMAT", one)
                ask("GET_STREAM_INFO", one)
            elif dtype == M.CLOCK_DOMAIN:
                ask("GET_CLOCK_SOURCE", one)
            elif dtype == M.AUDIO_UNIT:
                ask("GET_SAMPLING_RATE", one)
            elif dtype == M.AVB_INTERFACE:
                ask("GET_AVB_INFO", one)
            elif dtype in (M.STREAM_PORT_INPUT, M.STREAM_PORT_OUTPUT):
                ask("GET_AUDIO_MAP", one + struct.pack(">HH", 0, 0))
        acmp = []
        for (dtype, index) in sorted(self.descriptors):
            if self.descriptors[(dtype, index)].get("bytes") is None:
                continue
            if dtype == M.STREAM_INPUT:
                name, kw = "GET_RX_STATE_COMMAND", {"listener": self.target, "listener_uid": index}
            elif dtype == M.STREAM_OUTPUT:
                name, kw = "GET_TX_STATE_COMMAND", {"talker": self.target, "talker_uid": index}
            else:
                continue
            try:
                r = self.p.acmp(name, timeout=self.timeout, **kw)
            except SystemExit:
                r = None
            acmp.append({"command": name, "index": index,
                         "response": None if r is None else
                         {k: (v.hex() if isinstance(v, bytes) else v) for k, v in r.items()}})
        return acmp

    def dump(self):
        self.walk()
        acmp = self.state() if self.descriptors.get((M.ENTITY, 0), {}).get("bytes") else []
        missing = sum(1 for v in self.descriptors.values() if v["status"] is None)
        self.log(f"entity {self.target:016x}: {len(self.descriptors)} descriptors"
                 f" ({missing} unanswered), {len(self.commands)} commands, {len(acmp)} stream states")
        return {"entity_id": f"{self.target:016x}",
                "configuration": self.config,
                "descriptors": [{"type": t, "type_name": type_name(t), "index": i,
                                 "status": v["status"],
                                 "hex": None if v.get("bytes") is None else v["bytes"].hex()}
                                for (t, i), v in sorted(self.descriptors.items())],
                "commands": self.commands,
                "acmp": acmp}


def cmd_dump(p, targets, log):
    found = p.discover()
    if not targets:
        targets = sorted(found)
    out = {"version": 1, "tool": "avdecc_probe.py dump", "entities": []}
    for t in targets:
        e = Dumper(p, t, log).dump()
        a = found.get(t)
        e["adp"] = None if a is None else {k: v for k, v in a.items()}
        e["mac"] = P.mac_str(p.macs[t]) if t in p.macs else None
        out["entities"].append(e)
    if not targets:
        log("no entity answered ENTITY_DISCOVER")
    return out


def name_of(desc):
    return desc[4:68].rstrip(b"\0").decode("utf-8", "replace")


def cmd_read(p, target):
    st, ent = p.read_descriptor(target, M.ENTITY, 0)
    if st:
        raise SystemExit(f"READ_DESCRIPTOR ENTITY: status {st}")
    print(f"ENTITY {target:016x}: '{ent[48:112].rstrip(bytes(1)).decode()}', "
          f"model {struct.unpack_from('>Q', ent, 12)[0]:016x}, "
          f"caps {struct.unpack_from('>I', ent, 20)[0]:#010x}, "
          f"{struct.unpack_from('>H', ent, 308)[0]} configuration(s)")
    st, cfg = p.read_descriptor(target, M.CONFIGURATION, 0)
    n, off = struct.unpack_from(">HH", cfg, 70)
    counts = [struct.unpack_from(">HH", cfg, off + 4 * i) for i in range(n)]
    total = 2
    for t, c in counts:
        for i in range(c):
            st, d = p.read_descriptor(target, t, i)
            total += 1
            tn = NAMES.get(t, f"{t:#06x}")
            if st:
                print(f"  {tn} {i}: status {st}")
                continue
            extra = ""
            if t in (M.STREAM_INPUT, M.STREAM_OUTPUT):
                fo, nf = struct.unpack_from(">HH", d, 82)
                fmts = [struct.unpack_from(">Q", d, fo + 8 * k)[0] for k in range(nf)]
                extra = (f": current {struct.unpack_from('>Q', d, 74)[0]:016x}, formats "
                         + ", ".join(f"{f:016x}" for f in fmts))
            if t == M.AUDIO_UNIT:
                extra = f": {struct.unpack_from('>I', d, 136)[0] & 0x1FFFFFFF} Hz"
                for pt, base_off in ((M.STREAM_PORT_INPUT, 72), (M.STREAM_PORT_OUTPUT, 76)):
                    np_, base = struct.unpack_from(">HH", d, base_off)
                    for k in range(np_):
                        st2, sp = p.read_descriptor(target, pt, base + k)
                        nc, bc, nm, bm = struct.unpack_from(">HHHH", sp, 12)
                        total += 1
                        for ci in range(bc, bc + nc):
                            st3, cl = p.read_descriptor(target, M.AUDIO_CLUSTER, ci)
                            total += 1
                        for mi in range(bm, bm + nm):
                            st4, am = p.read_descriptor(target, M.AUDIO_MAP, mi)
                            total += 1
                        extra += (f"; {NAMES[pt]} {base + k}: {nc} clusters "
                                  f"(last '{name_of(cl)}'), {nm} map(s)")
            if t == M.LOCALE:
                ns, bs = struct.unpack_from(">HH", d, 68)
                for k in range(ns):
                    st5, sd = p.read_descriptor(target, M.STRINGS, bs + k)
                    total += 1
                    extra = f": strings '{sd[4:68].rstrip(bytes(1)).decode()}', ..."
            label = name_of(d) if t not in (M.LOCALE,) else d[4:68].rstrip(b"\0").decode()
            print(f"  {tn} {i} '{label}'{extra}")
    print(f"{total} descriptors read, all answered")
    for cmd, pl in (("GET_STREAM_INFO", struct.pack(">HH", M.STREAM_INPUT, 0)),
                    ("GET_STREAM_INFO", struct.pack(">HH", M.STREAM_OUTPUT, 0)),
                    ("GET_AVB_INFO", struct.pack(">HH", M.AVB_INTERFACE, 0)),
                    ("GET_SAMPLING_RATE", struct.pack(">HH", M.AUDIO_UNIT, 0))):
        r = p.aem(target, cmd, pl)
        print(f"  {cmd} {struct.unpack_from('>H', pl, 0)[0]:#06x}: status {r['status']}, "
              f"{r['payload'][4:].hex()}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-i", "--interface", default="end0")
    ap.add_argument("cmd", choices=["discover", "read", "connect", "disconnect", "rxstate", "dump"])
    ap.add_argument("ids", nargs="*")
    ap.add_argument("-o", "--output", help="dump: write the JSON here (default: stdout)")
    a = ap.parse_args(argv)
    p = Probe(a.interface)
    ids = [int(x.replace(":", ""), 16) for x in a.ids]
    if a.cmd == "discover":
        for eid, e in p.discover().items():
            print(f"{eid:016x}  model {e['model_id']:016x}  caps {e['caps']:#010x}  "
                  f"talkers {e['talker_sources']} listeners {e['listener_sinks']}  "
                  f"gm {e['gm_id']:016x}  index {e['available_index']}")
    elif a.cmd == "read":
        cmd_read(p, ids[0])
    elif a.cmd == "dump":
        out = cmd_dump(p, ids, lambda s: print(s, file=sys.stderr, flush=True))
        text = json.dumps(out, indent=1) + "\n"
        if a.output:
            with open(a.output, "w") as f:
                f.write(text)
            print(f"written: {a.output}", file=sys.stderr)
        else:
            sys.stdout.write(text)
    elif a.cmd in ("connect", "disconnect"):
        name = "CONNECT_RX_COMMAND" if a.cmd == "connect" else "DISCONNECT_RX_COMMAND"
        r = p.acmp(name, ids[0], ids[1])
        print(f"{P.ACMP_NAME[r['message_type']]}: status {r['status']}, stream "
              f"{r['stream_id']:016x} -> {P.mac_str(r['dest_mac'])} vlan {r['vlan_id']}, "
              f"count {r['connection_count']}")
    elif a.cmd == "rxstate":
        r = p.acmp("GET_RX_STATE_COMMAND", 0, ids[0])
        print(f"GET_RX_STATE: status {r['status']}, stream {r['stream_id']:016x}, talker "
              f"{r['talker']:016x}, count {r['connection_count']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
