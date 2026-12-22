#!/usr/bin/env python3
"""
The board's AVDECC controller (IEEE 1722.1), D2 of the discovery proposal
(docs/discovery_proposal_2026-12-15.md sec. 14): finds the AVB entities on the
network, reads their names, streams and clocks, and connects their streams
to and from the board's own entity.

No sockets and no clock of its own, like avdecc_entity.Entity: the host
(avb_entityd.Host) feeds handle(src_mac, pdu, now) and tick(now), and gets:

    send(dst_mac, pdu)       a PDU to transmit (AVTP ethertype)
    on_change()              report() has changed

The board's own entity is reached like any other: the host loops the frames
each one sends that the other would receive (sec. 14.2), so a CONNECT_RX to
the board's listener goes through the entity's normal ACMP code.

    find      ADP. An entity that departs or isn't heard within its valid
              time is gone; one whose available_index went down restarted,
              and is read again. The board's own entity isn't listed.
    read      AEM, reads only: the entity, its configuration, audio units,
              streams, stream ports, clusters, maps, locale strings, clock
              domains and sources; then GET_CLOCK_SOURCE. One command at a
              time per entity, the standard's 250 ms timeout, one retry.
    state     ACMP: every RX response anyone's controller gets is multicast,
              so the listeners' connections are known as they change;
              GET_RX_STATE for each stream input after reading, and now and
              then.
    board     the board's own entity is read like the others (through the
              host's loopback) and kept out of the report: the formats its
              listener takes and its talker sends come from it.
    connect   connect() / disconnect(), the only commands that change
              anything, and only when the host asks: the board's sink (one
              talker at a time: the old one is disconnected first) or a
              listener of the board's talker. Formats are set where needed,
              after reading the listener's stream again;
              a listener that follows the board's stream is set to take its
              clock from it (U15), and a device the board hears is also fed
              the board's stream if it has a free listener, so it can.

Names: the entity's own name, else its model name, else "AVB device" and the
end of its id. A channel's label comes from its audio cluster: a cluster of
one channel gives its name; a cluster of several only if its name splits on
"+" into exactly that many names; otherwise "Out 1"... / "In 1"..., numbered
across the device's streams (sec. 14.10).
"""

import collections
import struct

import avdecc_model as M
from avdecc_pdu import (
    ACMP, ACMP_CONTROLLER_NOT_AUTHORIZED, ACMP_NAME, ACMP_SUCCESS, ADP_ACMP_MAC, ADP_ENTITY_AVAILABLE, ADP_ENTITY_DEPARTING,
    ADP_ENTITY_DISCOVER, AECP_AEM_COMMAND, AECP_AEM_RESPONSE, AEM_SUCCESS, CMD,
    SUBTYPE_ACMP, SUBTYPE_ADP, SUBTYPE_AECP, pack_acmp, pack_adp, pack_aem,
    unpack_acmp, unpack_adp, unpack_aecp,
)

AEM_TIMEOUT_S = 0.25            # 1722.1 sec. 9.2.1.2.5
AEM_IN_PROGRESS = 9
OWN_CONTROLLER = "own controller"   # a stream's reason: it takes connections from its own controller only
TRIES = 2
ACMP_TIMEOUT_S = {"CONNECT_RX_COMMAND": 4.5, "DISCONNECT_RX_COMMAND": 0.5,
                  "GET_RX_STATE_COMMAND": 0.2}            # 1722.1 Table 8.1
RX_REFRESH_S = 30.0
MAX_DESCRIPTORS = 1024
CLOCK_SOURCE_INPUT_STREAM = 0x0002
NO_STRING = 0xFFFF

READ_TOP = (M.AUDIO_UNIT, M.STREAM_INPUT, M.STREAM_OUTPUT, M.CLOCK_SOURCE,
            M.CLOCK_DOMAIN, M.LOCALE)

OUT, IN = "out", "in"           # a device's stream outputs (talker) / inputs (listener)


def text(b, at, n=64):
    return b[at:at + n].split(b"\0", 1)[0].decode("utf-8", "replace").strip()


def device_id(eid):
    return f"avb:{eid:016x}"


class Device:
    def __init__(self, eid, mac, adp, now, hidden=False):
        self.eid, self.mac = eid, bytes(mac)
        self.hidden = hidden                 # the board's own entity
        self.model_id = adp["model_id"]
        self.index = adp["available_index"]
        self.valid_until = now + 2 * max(1, adp["valid_time"]) + 1.0
        self.present = True
        self.reset()

    def reset(self):
        self.state = "reading"
        self.desc = {}                       # (type, index) -> bytes (None: no answer)
        self.queue = collections.deque()     # AEM commands: (name, payload, done)
        self.inflight = None                 # (seq, sent_at, tries, item)
        self.config = 0
        self.clock_current = {}              # clock domain index -> clock source index
        self.next_rx = None
        self.refused = set()                 # (direction, index): ACMP 16 to our connect

    def streams(self, direction):
        t = M.STREAM_OUTPUT if direction == OUT else M.STREAM_INPUT
        return sorted(i for (dt, i), d in self.desc.items() if dt == t and d)


class Controller:
    def __init__(self, own_id, *, send, on_change=None, log=print, controller_id=None):
        self.own = own_id
        self.cid = own_id if controller_id is None else controller_id
        self.send = send
        self.on_change = on_change or (lambda: None)
        self.now = 0.0
        self.log = log
        self.devices = {}                    # eid -> Device (remembered after departing)
        self.rx = {}                         # (listener eid, uid) -> (talker eid, uid)
        self.acmp_pending = {}               # seq -> (name, fields, sent_at, tries, done)
        self.ops = {}                        # listener key -> the connect / disconnect running
        self.seq = 0
        self.started = False

    # ------------------------------------------------------------ helpers
    def _seq(self):
        self.seq = (self.seq + 1) & 0xFFFF
        return self.seq

    def _changed(self):
        self.on_change()

    def start(self, now):
        self.started = True
        self.send(ADP_ACMP_MAC, pack_adp(ADP_ENTITY_DISCOVER, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        self.acmp("GET_RX_STATE_COMMAND", now, listener=self.own, listener_uid=0)

    # ------------------------------------------------------------ input
    def handle(self, src_mac, pdu, now):
        self.now = now
        if len(pdu) < 12:
            return
        if pdu[0] == SUBTYPE_ADP:
            self._adp(src_mac, unpack_adp(pdu), now)
        elif pdu[0] == SUBTYPE_AECP:
            self._aecp(unpack_aecp(pdu), now)
        elif pdu[0] == SUBTYPE_ACMP:
            self._acmp(unpack_acmp(pdu), now)

    def _adp(self, src, a, now):
        eid = a["entity_id"]
        if eid == 0 or a["message_type"] == ADP_ENTITY_DISCOVER:
            return
        d = self.devices.get(eid)
        if a["message_type"] == ADP_ENTITY_DEPARTING:
            if d is not None and d.present:
                d.present = False
                self.log(f"avdecc-ctl: {eid:016x} departed")
                self._changed()
            return
        if a["message_type"] != ADP_ENTITY_AVAILABLE:
            return
        if d is None:
            d = self.devices[eid] = Device(eid, src, a, now, hidden=(eid == self.own))
            self.log(f"avdecc-ctl: found {eid:016x}{' (the board)' if d.hidden else ''}")
            self._read(d)
            self._changed()
            return
        restarted = a["available_index"] < d.index or a["model_id"] != d.model_id
        came_back = not d.present
        d.index, d.model_id, d.mac = a["available_index"], a["model_id"], bytes(src)
        d.valid_until = now + 2 * max(1, a["valid_time"]) + 1.0
        d.present = True
        if restarted or d.state == "unreadable":
            self.log(f"avdecc-ctl: {eid:016x} restarted: reading it again")
            d.reset()
            self._read(d)
        if restarted or came_back:
            self._changed()

    def _aecp(self, r, now):
        if r["message_type"] != AECP_AEM_RESPONSE or r["controller"] != self.cid:
            return
        d = self.devices.get(r["target"])
        if d is None:
            return
        if r.get("unsolicited"):
            self._unsolicited(d, r)
            return
        if d.inflight is None or d.inflight[0] != r["sequence_id"]:
            return
        if r["status"] == AEM_IN_PROGRESS:
            seq, _t, tries, item = d.inflight
            d.inflight = (seq, now, tries, item)          # the timer starts again
            return
        item = d.inflight[3]
        d.inflight = None
        item[2](r["status"], r.get("payload", b""))
        self._pump(d, now)

    def _unsolicited(self, d, r):
        ct, p = r["command_type"], r.get("payload", b"")
        if ct in (CMD["SET_CLOCK_SOURCE"], CMD["GET_CLOCK_SOURCE"]) and len(p) >= 6:
            t, i, src = struct.unpack_from(">HHH", p, 0)
            if t == M.CLOCK_DOMAIN and d.clock_current.get(i) != src:
                d.clock_current[i] = src
                self._changed()
        elif ct in (CMD["SET_STREAM_FORMAT"], CMD["GET_STREAM_FORMAT"]):
            self._got_format(d, p)          # another controller changed it (macOS: the board's talker)
        elif ct == CMD["SET_NAME"] and d.state == "ready":
            d.reset()                       # names live in many places: read it again
            self._read(d)

    def _acmp(self, a, now):
        name = ACMP_NAME.get(a["message_type"])
        if name is None:
            return
        if name.endswith("_RESPONSE") and a["status"] == ACMP_SUCCESS:
            key = (a["listener"], a["listener_uid"])
            before = self.rx.get(key)
            if name == "CONNECT_RX_RESPONSE":
                self.rx[key] = (a["talker"], a["talker_uid"])
            elif name == "DISCONNECT_RX_RESPONSE":
                self.rx.pop(key, None)
            elif name == "GET_RX_STATE_RESPONSE":
                if a["connection_count"] and a["talker"]:
                    self.rx[key] = (a["talker"], a["talker_uid"])
                else:
                    self.rx.pop(key, None)
            if self.rx.get(key) != before:
                self._changed()
        if name.endswith("_RESPONSE") and a["controller"] == self.cid:
            p = self.acmp_pending.pop(a["sequence_id"], None)
            if p is not None and p[0] == name.replace("RESPONSE", "COMMAND"):
                p[4](a["status"], a)

    # ------------------------------------------------------------ time
    def tick(self, now):
        self.now = now
        if not self.started:
            self.start(now)
        for d in self.devices.values():
            if d.present and now > d.valid_until:
                d.present = False
                self.log(f"avdecc-ctl: {d.eid:016x} not heard within its valid time: gone")
                self._changed()
            if d.inflight is not None and now - d.inflight[1] >= AEM_TIMEOUT_S:
                seq, _t, tries, item = d.inflight
                d.inflight = None
                if tries < TRIES and d.present:
                    self._send_aem(d, item, now, tries + 1)
                else:
                    item[2](None, b"")
                    self._pump(d, now)
            elif d.inflight is None:
                self._pump(d, now)
            if d.present and d.state == "ready" and d.next_rx is not None and now >= d.next_rx:
                self._ask_rx(d, now)
        for seq, (name, fields, t, tries, done) in list(self.acmp_pending.items()):
            if now - t < ACMP_TIMEOUT_S.get(name, 0.2):
                continue
            del self.acmp_pending[seq]
            if tries < TRIES:
                self._send_acmp(name, fields, now, tries + 1, done)
            else:
                done(None, None)

    # ------------------------------------------------------------ AEM
    def _aem(self, d, name, payload, done):
        d.queue.append((name, payload, done))

    def _send_aem(self, d, item, now, tries):
        seq = self._seq()
        d.inflight = (seq, now, tries, item)
        self.send(d.mac, pack_aem(AECP_AEM_COMMAND, 0, d.eid, self.cid, seq,
                                  CMD[item[0]], item[1]))

    def _pump(self, d, now):
        if d.inflight is None and d.queue and d.present:
            self._send_aem(d, d.queue.popleft(), now, 1)

    # ----- reading
    def _read(self, d):
        self._read_desc(d, M.ENTITY, 0)

    def _read_desc(self, d, dtype, index):
        if (dtype, index) in d.desc or len(d.desc) >= MAX_DESCRIPTORS:
            return
        d.desc[(dtype, index)] = None                     # asked
        cfg = 0 if dtype == M.ENTITY else d.config
        self._aem(d, "READ_DESCRIPTOR", struct.pack(">HHHH", cfg, 0, dtype, index),
                  lambda st, p, d=d, t=dtype, i=index: self._got_desc(d, t, i, st, p))

    def _got_desc(self, d, dtype, index, status, payload):
        b = payload[4:] if status == AEM_SUCCESS else None
        d.desc[(dtype, index)] = b
        if b is None:
            if dtype == M.ENTITY:
                d.state = "unreadable"
                self.log(f"avdecc-ctl: {d.eid:016x} doesn't answer READ_DESCRIPTOR: unreadable")
                self._changed()
            else:
                self._maybe_done(d)
            return
        try:
            self._follow(d, dtype, b)
        except struct.error:
            self.log(f"avdecc-ctl: {d.eid:016x}: a short descriptor {dtype:#06x}/{index}")
        self._maybe_done(d)

    def _follow(self, d, dtype, b):
        if dtype == M.ENTITY:
            if len(b) >= 312:
                d.config = struct.unpack_from(">H", b, 310)[0]
            self._read_desc(d, M.CONFIGURATION, d.config)
        elif dtype == M.CONFIGURATION:
            n, off = struct.unpack_from(">HH", b, 70)
            for k in range(n):
                t, count = struct.unpack_from(">HH", b, off + 4 * k)
                if t in READ_TOP:
                    for i in range(count):
                        self._read_desc(d, t, i)
        elif dtype == M.AUDIO_UNIT:
            for k, t in enumerate((M.STREAM_PORT_INPUT, M.STREAM_PORT_OUTPUT)):
                n, base = struct.unpack_from(">HH", b, 72 + 4 * k)
                for i in range(base, base + n):
                    self._read_desc(d, t, i)
        elif dtype in (M.STREAM_PORT_INPUT, M.STREAM_PORT_OUTPUT):
            nc, bc, nm, bm = struct.unpack_from(">HHHH", b, 12)
            for i in range(bc, bc + nc):
                self._read_desc(d, M.AUDIO_CLUSTER, i)
            for i in range(bm, bm + nm):
                self._read_desc(d, M.AUDIO_MAP, i)
        elif dtype == M.LOCALE:
            ns, bs = struct.unpack_from(">HH", b, 68)
            for i in range(bs, bs + ns):
                self._read_desc(d, M.STRINGS, i)
        elif dtype == M.CLOCK_DOMAIN:
            cur, off, n = struct.unpack_from(">HHH", b, 70)
            index = struct.unpack_from(">H", b, 2)[0]
            d.clock_current.setdefault(index, cur)
            for k in range(n):
                self._read_desc(d, M.CLOCK_SOURCE, struct.unpack_from(">H", b, off + 2 * k)[0])

    def _maybe_done(self, d):
        if d.state != "reading" or d.queue or d.inflight is not None:
            return
        if any(v is None and k == (M.ENTITY, 0) for k, v in d.desc.items()):
            return
        d.state = "ready"
        self.log(f"avdecc-ctl: {d.eid:016x} read: '{self.name(d)}', "
                 f"{len(d.streams(OUT))} talker / {len(d.streams(IN))} listener stream(s)")
        for (t, i), b in list(d.desc.items()):
            if t == M.CLOCK_DOMAIN and b:
                self._aem(d, "GET_CLOCK_SOURCE", struct.pack(">HHHH", t, i, 0, 0),
                          lambda st, p, d=d, i=i: self._got_clock(d, i, st, p))
        self._aem(d, "REGISTER_UNSOLICITED_NOTIFICATION", b"",
                  lambda st, p, d=d: self._formats_again(d))
        d.next_rx = 0.0                     # at the next tick
        self._changed()

    def _formats_again(self, d):
        """After registering: each stream's format now, in case another
        controller changed one after its descriptor was read; from here on
        the notifications tell."""
        for t, direction in ((M.STREAM_OUTPUT, OUT), (M.STREAM_INPUT, IN)):
            for i in d.streams(direction):
                self._aem(d, "GET_STREAM_FORMAT", struct.pack(">HHQ", t, i, 0),
                          lambda st, p, d=d: st == AEM_SUCCESS and self._got_format(d, p))

    def _got_format(self, d, p):
        if len(p) < 12:
            return
        t, i, fmt = struct.unpack_from(">HHQ", p, 0)
        b = d.desc.get((t, i))
        if t not in (M.STREAM_INPUT, M.STREAM_OUTPUT) or not b or len(b) < 82:
            return
        if struct.unpack_from(">Q", b, 74)[0] != fmt:
            d.desc[(t, i)] = b[:74] + struct.pack(">Q", fmt) + b[82:]
            self._changed()

    def _got_clock(self, d, index, status, p):
        if status == AEM_SUCCESS and len(p) >= 6:
            src = struct.unpack_from(">H", p, 4)[0]
            if d.clock_current.get(index) != src:
                d.clock_current[index] = src
                self._changed()

    def _ask_rx(self, d, now):
        d.next_rx = now + RX_REFRESH_S
        for i in d.streams(IN):
            self.acmp("GET_RX_STATE_COMMAND", now, listener=d.eid, listener_uid=i)

    # ------------------------------------------------------------ ACMP
    def acmp(self, name, now, done=None, **fields):
        self._send_acmp(name, fields, now, 1, done or (lambda st, a: None))

    def _send_acmp(self, name, fields, now, tries, done):
        seq = self._seq()
        self.acmp_pending[seq] = (name, fields, now, tries, done)
        self.send(ADP_ACMP_MAC, pack_acmp(ACMP[name], controller=self.cid, sequence_id=seq,
                                          **fields))

    # ------------------------------------------------------------ the model
    def string_field(self, d, ref):
        """A localized string's 64 bytes (b"" if none): ref = STRINGS
        descriptor offset << 3 | string index, from the locale's base."""
        if ref in (None, NO_STRING):
            return b""
        loc = d.desc.get((M.LOCALE, 0))
        if not loc:
            return b""
        _n, base = struct.unpack_from(">HH", loc, 68)
        s = d.desc.get((M.STRINGS, base + (ref >> 3)))
        at = 4 + 64 * (ref & 7)
        return s[at:at + 64] if s else b""

    def strings(self, d, ref):
        return self.string_field(d, ref).split(b"\0", 1)[0].decode("utf-8", "replace").strip()

    def name(self, d):
        e = d.desc.get((M.ENTITY, 0))
        if e:
            n = text(e, 48)
            if n:
                return n
            n = self.strings(d, struct.unpack_from(">H", e, 114)[0])
            if n:
                return n
        return f"AVB device {d.eid & 0xFFFF:04x}"

    def object_name(self, d, b, with_full=False):
        """Its object name, else its localized description. with_full: also
        whether the name fills its whole 64-byte field (it may be cut off)."""
        raw = b[4:68]
        if not text(b, 4):
            ref = struct.unpack_from(">H", b, 68)[0]
            raw = self.string_field(d, ref)
        n = raw.split(b"\0", 1)[0].decode("utf-8", "replace").strip()
        return (n, b"\0" not in raw and len(raw) == 64) if with_full else n

    def stream(self, d, direction, index):
        b = d.desc[(M.STREAM_OUTPUT if direction == OUT else M.STREAM_INPUT, index)]
        fo, nf = struct.unpack_from(">HH", b, 82)
        formats = [struct.unpack_from(">Q", b, fo + 8 * k)[0] for k in range(nf)
                   if fo + 8 * k + 8 <= len(b)]
        cur = struct.unpack_from(">Q", b, 74)[0]
        dec = M.decode_aaf_format(cur)
        channels = dec[1] if dec else self._format_channels(cur)
        return {"name": self.object_name(d, b), "format": cur, "formats": formats,
                "channels": channels, "clock_domain": struct.unpack_from(">H", b, 70)[0]}

    @staticmethod
    def _format_channels(fmt):
        """Channels of a format we don't take (for the labels only): AAF's
        field where it is AAF, else 0 (labels from the clusters alone)."""
        return (fmt >> 22) & 0x3FF if (fmt >> 56) & 0x7F == M.AAF_SUBTYPE else 0

    def cluster_labels(self, d, direction):
        """{(stream index, channel): label} from the stream ports' maps."""
        port_t = M.STREAM_PORT_OUTPUT if direction == OUT else M.STREAM_PORT_INPUT
        out = {}
        for (t, _i), p in d.desc.items():
            if t != port_t or not p:
                continue
            _nc, bc, nm, bm = struct.unpack_from(">HHHH", p, 12)
            for mi in range(bm, bm + nm):
                m = d.desc.get((M.AUDIO_MAP, mi))
                if not m:
                    continue
                off, n = struct.unpack_from(">HH", m, 4)
                for k in range(n):
                    if off + 8 * k + 8 > len(m):
                        break
                    s, sc, co, cc = struct.unpack_from(">HHHH", m, off + 8 * k)
                    c = d.desc.get((M.AUDIO_CLUSTER, bc + co))
                    if not c:
                        continue
                    name, full = self.object_name(d, c, with_full=True)
                    count = struct.unpack_from(">H", c, 84)[0] if len(c) >= 86 else 1
                    parts = name.split("+")
                    if count == 1 and name:
                        out[(s, sc)] = name
                    elif count > 1 and not full and len(parts) == count and \
                            all(x.strip() for x in parts) and 0 <= cc < count:
                        out[(s, sc)] = parts[cc].strip()
        return out

    def board(self):
        d = self.devices.get(self.own)
        return d if d is not None and d.present and d.state == "ready" and \
            0 in d.streams(IN) and 0 in d.streams(OUT) else None

    def connectable(self, d, direction, index):
        """None, or why that stream can't be connected to the board."""
        b = self.board()
        if b is None:
            return "the board's own entity isn't read yet"
        if (direction, index) in d.refused and not self._connected(d, direction, index):
            return OWN_CONTROLLER
        s = self.stream(d, direction, index)
        if direction == OUT:
            return None if s["format"] in self.stream(b, IN, 0)["formats"] else "format"
        return None if self.stream(b, OUT, 0)["format"] in s["formats"] else "format"

    def _connected(self, d, direction, index):
        if direction == OUT:
            return self.rx.get((self.own, 0)) == (d.eid, index)
        return self.rx.get((d.eid, index), (None,))[0] == self.own

    def clock(self, d):
        """'board' if a clock domain of d takes its clock from a stream input
        the board's talker feeds; else 'mismatch' if the board hears it (its
        samples come at its own rate, not the board's), else 'own'."""
        sink = self.rx.get((self.own, 0))
        theirs = "mismatch" if sink is not None and sink[0] == d.eid else "own"
        if not d.clock_current:
            return theirs
        for dom, src in d.clock_current.items():
            cs = d.desc.get((M.CLOCK_SOURCE, src))
            if not cs or len(cs) < 86:
                continue
            ctype, loc_t, loc_i = struct.unpack_from(">H", cs, 72)[0], \
                *struct.unpack_from(">HH", cs, 82)
            if ctype == CLOCK_SOURCE_INPUT_STREAM and loc_t == M.STREAM_INPUT and \
                    self.rx.get((d.eid, loc_i), (None,))[0] == self.own:
                return "board"
        return theirs

    def _input_stream_source(self, d, index):
        """(clock domain, clock source) that follows stream input `index`, or None."""
        for (t, si), cs in d.desc.items():
            if t != M.CLOCK_SOURCE or not cs or len(cs) < 86:
                continue
            ctype = struct.unpack_from(">H", cs, 72)[0]
            loc_t, loc_i = struct.unpack_from(">HH", cs, 82)
            if ctype == CLOCK_SOURCE_INPUT_STREAM and (loc_t, loc_i) == (M.STREAM_INPUT, index):
                for (t2, di), dom in d.desc.items():
                    if t2 != M.CLOCK_DOMAIN or not dom:
                        continue
                    _c, off, n = struct.unpack_from(">HHH", dom, 70)
                    if si in [struct.unpack_from(">H", dom, off + 2 * k)[0] for k in range(n)]:
                        return di, si
        return None

    def report(self):
        """What's on the network, for devd (sec. 14.3)."""
        sink = self.rx.get((self.own, 0))
        devs = []
        for d in self.devices.values():
            if not d.present or d.hidden:
                continue
            e = {"id": device_id(d.eid), "entity_id": f"{d.eid:016x}", "name": self.name(d),
                 "mac": d.mac.hex(":"), "model_id": f"{d.model_id:016x}",
                 "state": d.state, "streams": [], "clock": "unknown"}
            if d.state == "ready":
                for direction in (OUT, IN):
                    labels = self.cluster_labels(d, direction)
                    n = 0
                    for i in d.streams(direction):
                        s = self.stream(d, direction, i)
                        chans = []
                        for ch in range(s["channels"]):
                            n += 1
                            chans.append(labels.get((i, ch)) or
                                         f"{'Out' if direction == OUT else 'In'} {n}")
                        if direction == OUT:
                            conn = "board" if sink == (d.eid, i) else None
                        else:
                            t = self.rx.get((d.eid, i))
                            conn = None if t is None else ("board" if t[0] == self.own else "other")
                        e["streams"].append({"direction": direction, "index": i, "name": s["name"],
                                             "channels": chans, "format": f"{s['format']:016x}",
                                             "reason": self.connectable(d, direction, i),
                                             "connected": conn})
                e["clock"] = self.clock(d)
            devs.append(e)
        return {"version": 1, "board": {
            "entity_id": f"{self.own:016x}",
            "sink": None if sink is None else {"talker": f"{sink[0]:016x}", "stream": sink[1],
                                               "id": device_id(sink[0])}},
            "devices": devs}

    # ------------------------------------------------------------ commands
    def _find(self, ident):
        for d in self.devices.values():
            if device_id(d.eid) == ident and not d.hidden:
                return d
        return None

    def connect(self, ident, direction, index, now, take=False, done=None):
        """Connect a device's stream to the board: OUT (its talker) into the
        board's sink, IN (its listener) from the board's talker. -> None
        (started; done(None) or done(reason) when it ends) or why not."""
        done = done or (lambda why: None)
        d = self._find(ident)
        if d is None or not d.present:
            return "not available"
        if d.state != "ready":
            return "not read yet"
        if index not in d.streams(direction):
            return "no such stream"
        why = self.connectable(d, direction, index)
        if why:
            return why
        if direction == OUT:
            lkey, talker = (self.own, 0), (d.eid, index)
        else:
            lkey, talker = (d.eid, index), (self.own, 0)
            other = self.rx.get(lkey)
            if other is not None and other != talker and not take:
                return "busy"
        if lkey in self.ops:
            return "busy: another connect is running"
        if self.rx.get(lkey) == talker:
            done(None)
            self._after_connect(d, direction, index, now)
            return None
        self.ops[lkey] = "connect"
        steps = []
        old = self.rx.get(lkey)
        if old is not None:
            steps.append(("disconnect", old))
        fmt = self.stream(d, OUT, index)["format"] if direction == OUT else \
            self.stream(self.board(), OUT, 0)["format"]
        steps.append(("format", fmt))
        steps.append(("connect", talker))
        self._run(steps, lkey, d, direction, index, now, done)
        return None

    def disconnect(self, ident, direction, index, now, done=None):
        done = done or (lambda why: None)
        d = self._find(ident)
        if d is None:
            return "unknown device"
        lkey = (self.own, 0) if direction == OUT else (d.eid, index)
        talker = (d.eid, index) if direction == OUT else (self.own, 0)
        if self.rx.get(lkey) != talker:
            return "not connected"
        if lkey in self.ops:
            return "busy: another connect is running"
        self.ops[lkey] = "disconnect"
        self._run([("disconnect", talker)], lkey, d, direction, index, now, done)
        return None

    def _run(self, steps, lkey, d, direction, index, now, done):
        """Run the steps in order; done(None) after the last, done(why) at
        the first that fails. Each step's answer arrives in a callback."""
        kind, arg = steps[0]
        rest = steps[1:]

        def next_step(why):
            if why:
                self.ops.pop(lkey, None)
                self.log(f"avdecc-ctl: {kind} for {lkey[0]:016x}/{lkey[1]} failed: {why}")
                done(why)
            elif rest:
                self._run(rest, lkey, d, direction, index, self.now, done)
            else:
                self.ops.pop(lkey, None)
                done(None)
                if kind == "connect":
                    self._after_connect(d, direction, index, self.now)

        def acmp_done(st, a):
            if kind == "connect" and st == ACMP_CONTROLLER_NOT_AUTHORIZED:
                d.refused.add((direction, index))      # until it restarts: no retries
                self._changed()
            next_step(None if st == ACMP_SUCCESS else self._status(st))

        if kind in ("disconnect", "connect"):
            self.acmp("DISCONNECT_RX_COMMAND" if kind == "disconnect" else "CONNECT_RX_COMMAND",
                      now, acmp_done, talker=arg[0], talker_uid=arg[1],
                      listener=lkey[0], listener_uid=lkey[1])
            return
        # "format": read the listener's stream again, set the format if it differs
        ld = self.devices[lkey[0]]
        key = (M.STREAM_INPUT, lkey[1])

        def got_set(st, p):
            if st == AEM_SUCCESS:
                ld.desc[key] = ld.desc[key][:74] + struct.pack(">Q", arg) + ld.desc[key][82:]
            next_step(None if st == AEM_SUCCESS else "format refused")

        def got_desc(st, p):
            if st != AEM_SUCCESS or len(p) < 4 + 90:
                return next_step("no answer")
            ld.desc[key] = p[4:]
            if struct.unpack_from(">Q", ld.desc[key], 74)[0] == arg:
                return next_step(None)
            self._aem(ld, "SET_STREAM_FORMAT", struct.pack(">HHQ", M.STREAM_INPUT, lkey[1], arg),
                      got_set)

        self._aem(ld, "READ_DESCRIPTOR", struct.pack(">HHHH", ld.config, 0, *key), got_desc)
        self._pump(ld, now)

    @staticmethod
    def _status(st):
        return "no answer" if st is None else f"ACMP status {st}"

    def _after_connect(self, d, direction, index, now):
        """U15: a listener fed by the board takes its clock from that stream;
        a device the board hears is fed the board's stream too, if it has a
        free listener that can take it."""
        if direction == IN:
            src = self._input_stream_source(d, index)
            if src is not None and d.clock_current.get(src[0]) != src[1]:
                dom, s = src

                def got(st, p, d=d, dom=dom, s=s):
                    if st == AEM_SUCCESS:
                        d.clock_current[dom] = s
                        self._changed()
                    else:
                        self.log(f"avdecc-ctl: {d.eid:016x} refused SET_CLOCK_SOURCE ({st})")
                self._aem(d, "SET_CLOCK_SOURCE", struct.pack(">HHHH", M.CLOCK_DOMAIN, dom, s, 0), got)
                self._pump(d, now)
            return
        if self.clock(d) == "board":
            return
        for i in d.streams(IN):
            if self.rx.get((d.eid, i)) is None and self.connectable(d, IN, i) is None \
                    and self._input_stream_source(d, i) is not None:
                self.connect(device_id(d.eid), IN, i, now)
                return
