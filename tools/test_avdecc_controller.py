#!/usr/bin/env python3
"""
Tests for the board's AVDECC controller (avdecc_controller.py, D2 stage 1,
discovery proposal sec. 14) and the host that runs it beside the board's
entity (avb_entityd.Host). A made-up network carries the frames between:

    the board     avdecc_entity.Entity + the controller, through Host
    remotes       Entity with other models: our own code as someone else
    the Mac       Entity serving the descriptors of the Mac's dump
                  (testdata/avb_mac_2026-12-21.json, ids made up)
    macOS         another controller, sending its own ACMP commands

No sockets, no clock: time is a number the tests move on. Runs anywhere.

    python3 -m unittest -v test_avdecc_controller          (from tools/)
"""

import json
import os
import struct
import sys
import unittest
import unittest.mock

import avb_entityd as E
import avdecc_controller as C
import avdecc_model as M
import avdecc_pdu as P
from avdecc_entity import Entity

HERE = os.path.dirname(os.path.abspath(__file__))
MAC_FIXTURE = os.path.join(HERE, "testdata", "avb_mac_2026-12-21.json")

BOARD_MAC = bytes.fromhex("00183e050648")
BOARD = 0x00183EFFFE050648                       # the fixture's board id too
S32 = M.aaf_format("S32_BE")
S24 = M.aaf_format("S24_3BE")
TWO = M.aaf_format("S32_BE", channels=2)
READS = {P.CMD[c] for c in P.CMD if c == "READ_DESCRIPTOR" or c.startswith("GET_")} | \
        {P.CMD["REGISTER_UNSOLICITED_NOTIFICATION"]}


class Net:
    """Frames between nodes: multicast to everyone else, unicast by MAC."""

    def __init__(self):
        self.nodes = []                  # (mac, receive(src, pdu, now))
        self.frames = []
        self.now = 0.0
        self.log = []                    # (src mac, dst, pdu) of every frame

    def add(self, mac, receive):
        self.nodes.append((bytes(mac), receive))

    def sender(self, mac):
        return lambda dst, pdu: self.frames.append((bytes(mac), bytes(dst), pdu))

    def run(self, seconds=0.0, step=0.05):
        """Deliver until quiet, moving time on by `seconds` in steps."""
        end = self.now + seconds
        while True:
            for _ in range(10000):
                if not self.frames:
                    break
                src, dst, pdu = self.frames.pop(0)
                self.log.append((src, dst, pdu))
                for mac, rx in self.nodes:
                    if mac != src and (dst == P.ADP_ACMP_MAC or dst == mac):
                        rx(src, pdu, self.now)
            for t in self.tickers:
                t(self.now)
            if self.now >= end and not self.frames:
                return
            if not self.frames:
                self.now = round(self.now + step, 6)

    tickers = ()


def model(eid, name, formats=(S24, S32), current=S32, cls=M.Model):
    m = cls(eid, (eid & ~0xFFFF) | 1, struct.pack(">Q", eid)[2:], entity_name=name,
            formats=[M.decode_aaf_format(f)[0] for f in formats] if formats else ())
    m.formats = list(formats)
    m.current_format = {M.STREAM_INPUT: current, M.STREAM_OUTPUT: current}
    return m


class Remote:
    """Our own entity code, as somebody else on the network."""

    def __init__(self, net, eid, name, entity_cls=Entity, mac=None, **kw):
        mac = mac or struct.pack(">Q", eid)[2:]
        self.m = model(eid, name, **kw)
        self.bound = []
        self.e = entity_cls(self.m, tx_stream_id=int.from_bytes(mac, "big") << 16, tx_dest_mac=b"\x91\xe0\xf0\x00" + mac[-2:],
                            vlan_id=2, send=net.sender(mac), on_listener=self.bound.append,
                            log=lambda s: None)
        self.quiet = False
        self.hook = None                 # hook(src, pdu, now) -> True: taken, not answered
        net.add(mac, self.receive)
        net.tickers = tuple(net.tickers) + (self.e.tick,)
        self.e.start(net.now)
        self.eid, self.mac = eid, mac

    def receive(self, src, pdu, now):
        if self.quiet or (self.hook is not None and self.hook(src, pdu, now)):
            return
        self.e.handle(src, pdu, now)


class FixtureModel(M.Model):
    """The descriptors of a dump, served by our entity code."""

    def __init__(self, entity):
        self.dump = {(d["type"], d["index"]): bytes.fromhex(d["hex"]) for d in entity["descriptors"]}
        eid = int(entity["entity_id"], 16)
        ent = self.dump[(M.ENTITY, 0)]
        super().__init__(eid, struct.unpack_from(">Q", ent, 12)[0],
                         bytes.fromhex(entity["mac"].replace(":", "")), entity_name="unused")
        fmt = struct.unpack_from(">Q", self.dump[(M.STREAM_OUTPUT, 0)], 74)[0]
        self.formats = [fmt]
        self.current_format = {M.STREAM_INPUT: fmt, M.STREAM_OUTPUT: fmt}

    def descriptor(self, dtype, index):
        b = self.dump.get((dtype, index))
        if b is not None and dtype in (M.STREAM_INPUT, M.STREAM_OUTPUT):
            b = b[:74] + struct.pack(">Q", self.current_format[dtype]) + b[82:]
        return b


class OwnControllerEntity(Entity):
    """macOS's talker (bench 2026-12-22): it takes a connection from its own
    controller (OtherController here) only, ACMP 16 to anyone else's."""

    def _acmp(self, a, now):
        if P.ACMP_NAME.get(a["message_type"]) == "CONNECT_TX_COMMAND" and \
                a["talker"] == self.m.entity_id and a["controller"] != OtherController.ID:
            return self._reply_acmp(a, "CONNECT_TX_RESPONSE", P.ACMP_CONTROLLER_NOT_AUTHORIZED)
        return super()._acmp(a, now)


class ClockEntity(Entity):
    """An entity with two clock sources: 0 internal (current), 1 its stream
    input 0. Its model must describe them (ClockModel)."""
    current = 0
    sets = ()

    def _aem_get_clock_source(self, d, src, now):
        return P.AEM_SUCCESS, struct.pack(">HHHH", M.CLOCK_DOMAIN, 0, self.current, 0)

    def _aem_set_clock_source(self, d, src, now):
        _t, _i, idx = struct.unpack_from(">HHH", d["payload"], 0)
        self.sets = tuple(self.sets) + (idx,)
        self.current = idx
        return P.AEM_SUCCESS, struct.pack(">HHHH", M.CLOCK_DOMAIN, 0, idx, 0)


class ClockModel(M.Model):
    TOP_LEVEL = tuple((t, 2 if t == M.CLOCK_SOURCE else n) for t, n in M.Model.TOP_LEVEL)

    def clock_domain(self):
        return struct.pack(">HH64sHHHHHH", M.CLOCK_DOMAIN, 0, M.s64("Media clock"),
                           M.NO_STRING, 0, 76, 2, 0, 1)

    def descriptor(self, dtype, index):
        if dtype == M.CLOCK_SOURCE and index == 1:
            return struct.pack(">HH64sHHHQHH", M.CLOCK_SOURCE, 1, M.s64("Stream in"), M.NO_STRING,
                               0, C.CLOCK_SOURCE_INPUT_STREAM, self.entity_id, M.STREAM_INPUT, 0)
        return super().descriptor(dtype, index)


class OtherController:
    """macOS's controller, or Hive: ACMP commands of its own."""
    ID = 0x0A0B0C0D0E0F1011
    MAC = bytes.fromhex("0a0b0c0d0e0f")

    def __init__(self, net):
        self.send = net.sender(self.MAC)
        net.add(self.MAC, lambda src, pdu, now: None)
        self.seq = 100

    def connect(self, talker, listener, tuid=0, luid=0, name="CONNECT_RX_COMMAND"):
        self.seq += 1
        self.send(P.ADP_ACMP_MAC, P.pack_acmp(P.ACMP[name], controller=self.ID, talker=talker,
                                              talker_uid=tuid, listener=listener,
                                              listener_uid=luid, sequence_id=self.seq))

    def set_format(self, target, target_mac, dtype, index, fmt):
        """SET_STREAM_FORMAT, as macOS sends the board's talker before listening."""
        self.seq += 1
        self.send(target_mac, P.pack_aem(P.AECP_AEM_COMMAND, 0, target, self.ID, self.seq,
                                         P.CMD["SET_STREAM_FORMAT"],
                                         struct.pack(">HHQ", dtype, index, fmt)))


class Bench:
    """The board on the made-up network."""

    def __init__(self):
        self.net = Net()
        self.changes = 0
        self.bound = []
        self.host = E.Host(BOARD_MAC, self.net.sender(BOARD_MAC), log=lambda s: None)
        self.board_model = model(BOARD, "FPGAmixer")
        self.host.entity = Entity(self.board_model, tx_stream_id=0x00183E0506480000,
                                  tx_dest_mac=bytes.fromhex("91e0f000fe00"), vlan_id=2,
                                  send=self.host.entity_send, on_listener=self.bound.append,
                                  log=lambda s: None)
        self.ctl = self.host.controller = C.Controller(BOARD, send=self.host.controller_send,
                                                       on_change=self.changed, log=lambda s: None)
        self.net.add(BOARD_MAC, self.host.receive)
        self.net.tickers = (self.host.tick,)
        self.host.entity.start(0.0)

    def changed(self):
        self.changes += 1

    def remote(self, eid, name, **kw):
        r = Remote(self.net, eid, name, **kw)
        return r

    def mac_fixture(self):
        with open(MAC_FIXTURE, encoding="utf-8") as f:
            ent = json.load(f)["entities"][0]
        m = FixtureModel(ent)
        mac = m.mac
        bound = []
        e = Entity(m, tx_stream_id=0x020000000001 << 16, tx_dest_mac=bytes.fromhex("91e0f000b10e"),
                   vlan_id=2, send=self.net.sender(mac), on_listener=bound.append, log=lambda s: None)
        self.net.add(mac, e.handle)
        self.net.tickers = tuple(self.net.tickers) + (e.tick,)
        e.start(self.net.now)
        return e, bound

    def report(self):
        return self.ctl.report()

    def device(self, ident):
        return {d["id"]: d for d in self.report()["devices"]}.get(ident)

    def connect(self, *a, **kw):
        res = []
        why = self.ctl.connect(*a, self.net.now, done=res.append, **kw)
        self.net.run(6.0)
        return why if why is not None else (res[0] if res else "never finished")

    def disconnect(self, *a):
        res = []
        why = self.ctl.disconnect(*a, self.net.now, done=res.append)
        self.net.run(2.0)
        return why if why is not None else (res[0] if res else "never finished")

    def sent_by_board(self, subtype):
        return [pdu for src, dst, pdu in self.net.log if src == BOARD_MAC and pdu[0] == subtype]


A, B = 0x02000000000000A1, 0x02000000000000B1


def ident(eid):
    return C.device_id(eid)


class Finding(unittest.TestCase):
    def setUp(self):
        self.b = Bench()

    def test_the_board_is_read_but_not_listed(self):
        self.b.net.run(1.0)
        r = self.b.report()
        self.assertEqual((r["devices"], r["board"]["sink"]), ([], None))
        self.assertEqual(self.b.ctl.devices[BOARD].state, "ready")
        self.assertIsNotNone(self.b.ctl.board())

    def test_a_remote_by_name_with_its_streams_and_channels(self):
        self.b.remote(A, "Stage box")
        self.b.net.run(1.0)
        d = self.b.device(ident(A))
        self.assertEqual((d["name"], d["state"], d["clock"]), ("Stage box", "ready", "own"))
        out, inp = d["streams"]
        self.assertEqual((out["direction"], out["index"], out["connected"], out["reason"]),
                         ("out", 0, None, None))
        self.assertEqual(out["channels"], [f"AVB out {i}" for i in range(1, 9)])
        self.assertEqual(inp["channels"], [f"AVB in {i}" for i in range(1, 9)])

    def test_the_macs_dump(self):
        self.b.mac_fixture()
        self.b.net.run(1.0)
        (d,) = self.b.report()["devices"]
        self.assertEqual(d["name"], "StudioRunner AVB")
        out, inp = d["streams"]
        self.assertEqual(out["channels"], [f"Out {i}" for i in range(1, 9)])
        self.assertEqual(inp["channels"], [f"In {i}" for i in range(1, 9)])
        self.assertEqual((out["reason"], inp["reason"]), (None, None))
        self.assertEqual(d["clock"], "own")           # nothing feeds its stream input yet

    def test_departing_returning_restarting(self):
        r = self.b.remote(A, "Stage box")
        self.b.net.run(1.0)
        reads = len(self.b.sent_by_board(P.SUBTYPE_AECP))
        r.e.stop()
        self.b.net.run(0.1)
        self.assertIsNone(self.b.device(ident(A)))
        r.e.start(self.b.net.now)                     # a higher available_index: the same run
        self.b.net.run(0.5)
        self.assertEqual(self.b.device(ident(A))["state"], "ready")
        self.assertEqual(len(self.b.sent_by_board(P.SUBTYPE_AECP)), reads)
        r.m.available_index = 0                       # it restarted
        r.e._adp(P.ADP_ENTITY_AVAILABLE)
        self.b.net.run(1.0)
        self.assertGreater(len(self.b.sent_by_board(P.SUBTYPE_AECP)), reads)
        self.assertEqual(self.b.device(ident(A))["state"], "ready")

    def test_gone_when_not_heard_within_its_valid_time(self):
        r = self.b.remote(A, "Stage box")
        self.b.net.run(1.0)
        r.e.running = False                           # silent, no DEPARTING
        self.b.net.run(2 * 10 + 2)
        self.assertIsNone(self.b.device(ident(A)))

    def test_an_entity_that_doesnt_answer(self):
        net = self.b.net
        mac = struct.pack(">Q", A)[2:]
        send = net.sender(mac)
        net.add(mac, lambda src, pdu, now: None)      # announces, answers nothing
        send(P.ADP_ACMP_MAC, P.pack_adp(P.ADP_ENTITY_AVAILABLE, 10, A, A | 1, 0, 1, 0, 1, 0, 0,
                                        1, 0, 0))
        net.run(2.0)
        self.assertEqual(self.b.device(ident(A))["state"], "unreadable")
        aem = [P.unpack_aecp(p) for s, d, p in net.log if d == mac and p[0] == P.SUBTYPE_AECP]
        self.assertEqual(len(aem), C.TRIES)          # tried, once more, then left alone

    def test_in_progress_waits_for_the_answer(self):
        """A slow entity says IN_PROGRESS, again 0.2 s later (each restarts
        the 250 ms timer), and answers at 0.4 s: asked once, read."""
        r = self.b.remote(A, "Slow")
        plan = []                                         # (at, what, src, pdu)

        def slow(src, pdu, now):
            a = P.unpack_aecp(pdu)
            if a["message_type"] != P.AECP_AEM_COMMAND or a["command_type"] != P.CMD[
                    "READ_DESCRIPTOR"] or struct.unpack_from(">H", a["payload"], 4)[0] != M.ENTITY:
                return False
            busy = P.pack_aem(P.AECP_AEM_RESPONSE, C.AEM_IN_PROGRESS, A, a["controller"],
                              a["sequence_id"], a["command_type"], a["payload"])
            r.e.send(src, busy)
            plan.extend([(now + 0.2, busy, src, None), (now + 0.4, None, src, pdu)])
            return True

        def release(now):
            for x in [x for x in plan if now >= x[0]]:
                plan.remove(x)
                if x[1] is not None:
                    r.e.send(x[2], x[1])
                else:
                    r.e.handle(x[2], x[3], now)
        r.hook = slow
        self.b.net.tickers = tuple(self.b.net.tickers) + (release,)
        self.b.net.run(1.0)
        self.assertEqual(self.b.device(ident(A))["state"], "ready")
        asked = [p for s_, d, p in self.b.net.log if d == r.mac and p[0] == P.SUBTYPE_AECP and
                 P.unpack_aecp(p)["command_type"] == P.CMD["READ_DESCRIPTOR"] and
                 struct.unpack_from(">H", P.unpack_aecp(p)["payload"], 4)[0] == M.ENTITY]
        self.assertEqual(len(asked), 1)

    def test_answers_to_another_controller_are_not_ours(self):
        net = self.b.net
        mac = struct.pack(">Q", A)[2:]
        send = net.sender(mac)
        net.add(mac, lambda src, pdu, now: None)
        send(P.ADP_ACMP_MAC, P.pack_adp(P.ADP_ENTITY_AVAILABLE, 10, A, A | 1, 0, 1, 0, 1, 0, 0,
                                        1, 0, 0))
        net.run(0.05)
        seq = self.b.ctl.devices[A].inflight[0]
        ent = M.Model(A, A | 1, mac, entity_name="Not for us").descriptor(M.ENTITY, 0)
        send(BOARD_MAC, P.pack_aem(P.AECP_AEM_RESPONSE, P.AEM_SUCCESS, A, OtherController.ID, seq,
                                   P.CMD["READ_DESCRIPTOR"], struct.pack(">HH", 0, 0) + ent))
        net.run(2.0)
        self.assertEqual(self.b.device(ident(A))["state"], "unreadable")

    def test_finding_and_reading_only_reads(self):
        self.b.remote(A, "Stage box")
        self.b.mac_fixture()
        self.b.net.run(40.0)                          # reading, and a state refresh
        aem = {P.unpack_aecp(p)["command_type"] for p in self.b.sent_by_board(P.SUBTYPE_AECP)
               if P.unpack_aecp(p)["message_type"] == P.AECP_AEM_COMMAND}
        acmp = {P.unpack_acmp(p)["message_type"] for s, d, p in self.b.net.log
                if s == BOARD_MAC and p[0] == P.SUBTYPE_ACMP and
                P.unpack_acmp(p)["controller"] == BOARD and
                P.unpack_acmp(p)["message_type"] % 2 == 0}         # commands, not answers
        self.assertLessEqual(aem, READS)
        self.assertEqual(acmp, {P.ACMP["GET_RX_STATE_COMMAND"]})


class FormatChanges(unittest.TestCase):
    """The board starts its talker at the config's first format (24-bit);
    macOS sets it to 32-bit, the only one the Mac's listener takes (bench
    2026-12-22: the Mac's listener was shown "format" while it listened)."""

    def setUp(self):
        self.b = Bench()
        self.b.board_model.current_format[M.STREAM_OUTPUT] = S24

    def board_talker(self):
        return self.b.ctl.stream(self.b.ctl.board(), C.OUT, 0)["format"]

    def test_another_controller_sets_the_boards_talker(self):
        self.b.mac_fixture()
        self.b.net.run(40.0)
        mac = self.b.report()["devices"][0]
        self.assertEqual([s["reason"] for s in mac["streams"]], [None, "format"])
        OtherController(self.b.net).set_format(BOARD, BOARD_MAC, M.STREAM_OUTPUT, 0, S32)
        self.b.net.run(1.0)
        self.assertEqual(self.board_talker(), S32)
        mac = self.b.report()["devices"][0]
        self.assertEqual([s["reason"] for s in mac["streams"]], [None, None])

    def test_a_change_while_it_was_being_read(self):
        """Changed after its descriptor was read, before the controller
        registered for notifications: asked again after registering."""
        r = self.b.remote(A, "Interface", current=S24)
        read = r.e._aem_read_descriptor

        def then_changed(d, src, now):
            res = read(d, src, now)
            if struct.unpack_from(">HHHH", d["payload"], 0)[2] == M.STREAM_OUTPUT:
                r.e.m.current_format[M.STREAM_OUTPUT] = S32       # no notification: not registered
            return res
        r.e._aem_read_descriptor = then_changed
        self.b.net.run(2.0)
        ctl = self.b.ctl
        self.assertEqual(ctl.devices[A].state, "ready")
        self.assertEqual(ctl.stream(ctl.devices[A], C.OUT, 0)["format"], S32)

    def test_the_one_that_set_it_isnt_told(self):
        other = OtherController(self.b.net)
        self.b.net.run(1.0)
        other.send(BOARD_MAC, P.pack_aem(P.AECP_AEM_COMMAND, 0, BOARD, other.ID, 1,
                                         P.CMD["REGISTER_UNSOLICITED_NOTIFICATION"], b""))
        self.b.net.run(0.1)
        start = len(self.b.net.log)
        other.set_format(BOARD, BOARD_MAC, M.STREAM_OUTPUT, 0, S32)
        self.b.net.run(1.0)
        to_other = [P.unpack_aecp(pdu) for src, dst, pdu in self.b.net.log[start:]
                    if dst == other.MAC and pdu[0] == P.SUBTYPE_AECP]
        self.assertEqual([a.get("unsolicited", False) for a in to_other], [False])
        self.assertEqual(self.board_talker(), S32)                  # the board's controller was told


class OwnControllerOnly(unittest.TestCase):
    """A talker that refuses the board's controller (ACMP 16): marked, not
    asked again, until it restarts."""

    def setUp(self):
        self.b = Bench()
        self.r = self.b.remote(A, "Mac", entity_cls=OwnControllerEntity)
        self.b.net.run(1.0)

    def reason(self):
        return self.b.device(ident(A))["streams"][0]["reason"]

    def connects_sent(self):
        return sum(1 for s, d, p in self.b.net.log if s == BOARD_MAC and p[0] == P.SUBTYPE_ACMP and
                   P.unpack_acmp(p)["message_type"] == P.ACMP["CONNECT_TX_COMMAND"])

    def test_refused_then_marked(self):
        self.assertIsNone(self.reason())
        self.assertEqual(self.b.connect(ident(A), C.OUT, 0), "ACMP status 16")
        self.assertEqual(self.reason(), C.OWN_CONTROLLER)
        sent = self.connects_sent()
        self.assertEqual(self.b.connect(ident(A), C.OUT, 0, take=True), C.OWN_CONTROLLER)
        self.assertEqual(self.connects_sent(), sent)                  # not asked again

    def test_its_own_controller_connects_it(self):
        self.b.connect(ident(A), C.OUT, 0)
        other = OtherController(self.b.net)
        other.connect(A, BOARD)
        self.b.net.run(1.0)
        self.assertEqual(self.b.report()["board"]["sink"]["id"], ident(A))
        self.assertIsNone(self.reason())                              # connected: nothing to show
        other.connect(A, BOARD, name="DISCONNECT_RX_COMMAND")
        self.b.net.run(1.0)
        self.assertEqual(self.reason(), C.OWN_CONTROLLER)

    def test_a_restart_clears_it(self):
        self.b.connect(ident(A), C.OUT, 0)
        self.r.m.available_index = 0
        self.r.e._adp(P.ADP_ENTITY_AVAILABLE)
        self.b.net.run(2.0)
        self.assertIsNone(self.reason())

    def test_other_refusals_arent_marked(self):
        self.r.e._acmp = lambda a, now, e=self.r.e: (
            e._reply_acmp(a, "CONNECT_TX_RESPONSE", 5)                # TALKER_NO_BANDWIDTH
            if P.ACMP_NAME.get(a["message_type"]) == "CONNECT_TX_COMMAND" and a["talker"] == A
            else Entity._acmp(e, a, now))
        self.assertEqual(self.b.connect(ident(A), C.OUT, 0), "ACMP status 5")
        self.assertIsNone(self.reason())


class Labels(unittest.TestCase):
    def labels(self, name, count):
        b = Bench()
        e, _ = b.mac_fixture()
        c = bytearray(e.m.dump[(M.AUDIO_CLUSTER, 1)])            # the talker's cluster
        c[4:68] = M.s64(name)
        struct.pack_into(">H", c, 84, count)
        e.m.dump[(M.AUDIO_CLUSTER, 1)] = bytes(c)
        b.net.run(1.0)
        return b.report()["devices"][0]["streams"][0]["channels"]

    def test_a_cluster_of_several_named_with_plus(self):
        self.assertEqual(self.labels("Left+Right", 2), ["Left", "Right"] +
                         [f"Out {i}" for i in range(3, 9)])

    def test_a_name_that_doesnt_split_into_its_channels(self):
        self.assertEqual(self.labels("AVB out 1+AVB out 2+AVB ", 8), [f"Out {i}" for i in range(1, 9)])

    def test_a_name_that_fills_its_field_may_be_cut_off(self):
        name = "AVB in 1+AVB in 2+AVB in 3+AVB in 4+AVB in 5+AVB in 6+AVB in 7+A"
        self.assertEqual((len(name), len(name.split("+"))), (64, 8))     # the Mac's, exactly
        self.assertEqual(self.labels(name, 8), [f"Out {i}" for i in range(1, 9)])

    def test_a_cluster_of_one(self):
        self.assertEqual(self.labels("Kick", 1)[:2], ["Kick", "Kick"])


class Connecting(unittest.TestCase):
    def setUp(self):
        self.b = Bench()

    def test_hearing_a_talker(self):
        r = self.b.remote(A, "Stage box")
        self.b.net.run(1.0)
        self.assertIsNone(self.b.connect(ident(A), "out", 0))
        self.assertEqual(self.b.bound[-1]["talker"], A)
        self.assertEqual(self.b.report()["board"]["sink"]["id"], ident(A))
        self.assertEqual(self.b.device(ident(A))["streams"][0]["connected"], "board")
        self.assertEqual(r.bound, [])                 # no clock source to follow: not fed
        self.assertEqual(self.b.device(ident(A))["clock"], "mismatch")

    def test_feeding_a_listener(self):
        r = self.b.remote(A, "Speaker")
        self.b.net.run(1.0)
        self.assertIsNone(self.b.connect(ident(A), "in", 0))
        self.assertEqual(r.bound[-1]["talker"], BOARD)
        self.assertEqual(self.b.device(ident(A))["streams"][1]["connected"], "board")

    def test_the_mac_follows_the_boards_stream_by_itself(self):
        e, bound = self.b.mac_fixture()
        self.b.net.run(1.0)
        self.assertIsNone(self.b.connect(ident(e.m.entity_id), "in", 0))
        self.assertEqual(bound[-1]["talker"], BOARD)
        self.assertEqual(self.b.device(ident(e.m.entity_id))["clock"], "board")
        sets = [p for p in self.b.sent_by_board(P.SUBTYPE_AECP)
                if P.unpack_aecp(p)["command_type"] == P.CMD["SET_CLOCK_SOURCE"]]
        self.assertEqual(sets, [])                    # its one source is that stream already

    def test_a_device_the_board_hears_is_fed_and_follows(self):
        r = self.b.remote(A, "Interface", entity_cls=ClockEntity, cls=ClockModel)
        self.b.net.run(1.0)
        self.assertEqual(self.b.device(ident(A))["clock"], "own")
        self.assertIsNone(self.b.connect(ident(A), "out", 0))
        self.assertEqual(r.bound[-1]["talker"], BOARD)        # fed, so it can follow
        self.assertEqual(r.e.sets, (1,))
        self.assertEqual(self.b.device(ident(A))["clock"], "board")

    def test_the_sink_handed_over(self):
        self.b.remote(A, "First")
        self.b.remote(B, "Second")
        macos = OtherController(self.b.net)
        self.b.net.run(1.0)
        macos.connect(A, BOARD)
        self.b.net.run(1.0)
        self.assertEqual(self.b.report()["board"]["sink"]["id"], ident(A))   # seen, not made
        self.assertIsNone(self.b.connect(ident(B), "out", 0))
        self.assertEqual(self.b.report()["board"]["sink"]["id"], ident(B))
        self.assertEqual(self.b.device(ident(A))["streams"][0]["connected"], None)
        names = [P.ACMP_NAME[P.unpack_acmp(p)["message_type"]]
                 for p in self.b.sent_by_board(P.SUBTYPE_ACMP)
                 if P.unpack_acmp(p)["controller"] == BOARD and
                 P.unpack_acmp(p)["message_type"] in (6, 8)]
        self.assertEqual(names, ["DISCONNECT_RX_COMMAND", "CONNECT_RX_COMMAND"])

    def test_a_listener_connected_elsewhere_is_busy(self):
        r = self.b.remote(A, "Speaker")
        self.b.remote(B, "Other talker")
        macos = OtherController(self.b.net)
        self.b.net.run(1.0)
        macos.connect(B, A)
        self.b.net.run(1.0)
        self.assertEqual(self.b.device(ident(A))["streams"][1]["connected"], "other")
        self.assertEqual(self.b.connect(ident(A), "in", 0), "busy")
        self.assertEqual(r.bound[-1]["talker"], B)
        self.assertIsNone(self.b.connect(ident(A), "in", 0, take=True))
        self.assertEqual(r.bound[-1]["talker"], BOARD)

    def test_formats(self):
        self.b.remote(A, "Two channels", formats=(TWO,), current=TWO)
        r = self.b.remote(B, "24-bit now", current=S24)
        self.b.net.run(1.0)
        self.assertEqual(self.b.device(ident(A))["streams"][0]["reason"], "format")
        self.assertEqual(self.b.connect(ident(A), "out", 0), "format")
        self.assertIsNone(self.b.connect(ident(B), "in", 0))          # set to S32, then connected
        self.assertEqual((r.m.current_format[M.STREAM_INPUT], r.bound[-1]["talker"]), (S32, BOARD))

    def test_disconnecting_both_ways(self):
        r = self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.b.connect(ident(A), "out", 0)
        self.b.connect(ident(A), "in", 0)
        self.assertIsNone(self.b.disconnect(ident(A), "out", 0))
        self.assertIsNone(self.b.report()["board"]["sink"])
        self.assertIsNone(self.b.disconnect(ident(A), "in", 0))
        self.assertEqual(r.bound[-1], None)
        self.assertEqual(self.b.disconnect(ident(A), "in", 0), "not connected")

    def test_refusals(self):
        self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.assertEqual(self.b.connect("avb:0000000000000001", "out", 0), "not available")
        self.assertEqual(self.b.connect(ident(A), "out", 3), "no such stream")
        self.assertIsNone(self.b.ctl.connect(ident(A), "out", 0, self.b.net.now))
        self.assertEqual(self.b.ctl.connect(ident(A), "out", 0, self.b.net.now),
                         "busy: another connect is running")

    def test_a_talker_that_doesnt_answer(self):
        r = self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        r.quiet = True                                # answers nothing, still announced
        self.assertEqual(self.b.connect(ident(A), "out", 0), "ACMP status 7")   # listener: talker timeout
        self.assertEqual(self.b.ctl.ops, {})


class Hosting(unittest.TestCase):
    def test_a_loop_is_cut(self):
        sent = []
        h = E.Host(BOARD_MAC, lambda d, p: sent.append(p), log=lambda s: None)

        class Echo:
            def __init__(self, send):
                self.send = send

            def handle(self, src, pdu, now):
                self.send(P.ADP_ACMP_MAC, pdu)

            def tick(self, now):
                pass
        h.entity, h.controller = Echo(h.entity_send), Echo(h.controller_send)
        h.receive(b"\x02" * 6, b"\xfa" + b"\0" * 67, 0.0)
        self.assertEqual(h.queue, [])
        self.assertLessEqual(len(sent), 2 * h.LOOP_LIMIT + 2)

    def test_only_what_the_other_would_receive(self):
        got, wire = [], []
        h = E.Host(BOARD_MAC, lambda d, p: wire.append(p), log=lambda s: None)

        class Sink:
            def handle(self, src, pdu, now):
                got.append((src, pdu))

            def tick(self, now):
                pass
        h.entity, h.controller = Sink(), Sink()
        h.controller_send(b"\x02\0\0\0\0\x01", b"unicast elsewhere")
        h.controller_send(P.ADP_ACMP_MAC, b"multicast")
        h.entity_send(BOARD_MAC, b"to the board")
        h.drain(0.0)
        self.assertEqual(got, [(BOARD_MAC, b"multicast"), (BOARD_MAC, b"to the board")])
        self.assertEqual(wire, [b"unicast elsewhere", b"multicast"])

    def test_a_controller_fault_never_reaches_the_entity(self):
        b = Bench()
        b.net.run(1.0)
        b.ctl.handle = b.ctl.tick = lambda *a: 1 / 0
        b.remote(A, "Interface")
        b.net.run(1.0)                                # ticks and frames: no exception
        OtherController(b.net).connect(A, BOARD)
        b.net.run(1.0)
        self.assertEqual(b.bound[-1]["talker"], A)    # the entity still works


class Commands(unittest.TestCase):
    def setUp(self):
        self.b = Bench()
        self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.logged = []
        self.log = unittest.mock.patch.object(E, "log", self.logged.append)
        self.log.start()
        self.addCleanup(self.log.stop)

    def test_connect_and_disconnect_lines(self):
        ctl, now = self.b.ctl, self.b.net.now
        self.assertEqual(E.command(ctl, f"connect {ident(A)} out 0", now),
                         f"connect {ident(A)} out 0: started")
        self.b.net.run(2.0)
        self.assertEqual(self.b.report()["board"]["sink"]["id"], ident(A))
        self.assertIn(f"avb_entityd: connect {ident(A)} out 0: done", self.logged)
        self.assertEqual(E.command(ctl, f"connect {ident(A)} in 0 take", now),
                         f"connect {ident(A)} in 0 take: started")
        self.assertEqual(E.command(ctl, f"disconnect {ident(A)} out 0", self.b.net.now),
                         f"disconnect {ident(A)} out 0: started")
        self.b.net.run(2.0)
        self.assertIsNone(self.b.report()["board"]["sink"])

    def test_take(self):
        r = self.b.remote(B, "Speaker")
        self.b.net.run(1.0)
        OtherController(self.b.net).connect(A, B)
        self.b.net.run(1.0)
        line = f"connect {ident(B)} in 0"
        self.assertEqual(E.command(self.b.ctl, line, self.b.net.now), f"{line}: busy")
        self.assertEqual(E.command(self.b.ctl, line + " take", self.b.net.now),
                         f"{line} take: started")
        self.b.net.run(2.0)
        self.assertEqual(r.bound[-1]["talker"], BOARD)

    def test_not_commands(self):
        for line in ("", "connect", f"connect {ident(A)} sideways 0", f"connect {ident(A)} out x",
                     f"connect {ident(A)} out 0 please", "forget everything"):
            self.assertTrue(E.command(self.b.ctl, line, 0.0).endswith("not a command"), line)
        self.assertEqual(E.command(self.b.ctl, "connect avb:0000000000000001 out 0", 0.0),
                         "connect avb:0000000000000001 out 0: not available")

    def test_the_report_file(self):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        path = os.path.join(d, "avb-devices.json")
        E.write_report(self.b.report(), path)
        with open(path) as f:
            r = json.load(f)
        self.assertEqual((r["version"], [x["name"] for x in r["devices"]]), (1, ["Interface"]))
        self.assertEqual(os.listdir(d), ["avb-devices.json"])



class InTheDaemon(unittest.TestCase):
    """avb_entityd.Daemon's own glue: the debounced report, the command
    socket, the controller ticked from housekeeping. Sockets are local."""

    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d))
        for name, value in (("AVB_DEVICES", "avb-devices.json"), ("AVB_SOCK", "avb.sock"),
                            ("DEVD_SOCK", "devd.sock")):
            p = unittest.mock.patch.object(E, name, os.path.join(self.d, value))
            p.start()
            self.addCleanup(p.stop)
        p = unittest.mock.patch.object(E, "log", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        self.b = Bench()
        e = self.e = E.Daemon.__new__(E.Daemon)
        e.host, e.entity = self.b.host, self.b.host.entity
        e.controller, e.report_at, e.apply_at = self.b.ctl, None, None
        self.b.ctl.on_change = e.devices_changed
        e.decl = unittest.mock.Mock()
        e.decl.due.return_value = False
        e.gptp = unittest.mock.Mock()
        e.gptp.get.return_value = None
        e.gptp_seen = e.last_gptp = None
        self.b.net.tickers = (self.housekeeping,)

    def housekeeping(self, now):
        self.e.housekeeping(now)

    def read(self):
        with open(E.AVB_DEVICES) as f:
            return json.load(f)

    def test_the_report_follows_the_network(self):
        self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.assertEqual([d["name"] for d in self.read()["devices"]], ["Interface"])
        self.assertIsNone(self.e.report_at)

    @unittest.skipUnless(sys.platform.startswith("linux"), "AF_UNIX datagrams")
    def test_commands_on_the_socket(self):
        import socket
        self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.e.cmd_s = self.e.open_command_socket()
        self.addCleanup(self.e.cmd_s.close)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as c:
            c.sendto(f"connect {ident(A)} out 0".encode(), E.AVB_SOCK)
        self.e.commands(self.b.net.now)
        self.b.net.run(2.0)
        self.assertEqual(self.read()["board"]["sink"]["id"], ident(A))
        self.assertEqual(oct(os.stat(E.AVB_SOCK).st_mode & 0o777), "0o660")

    @unittest.skipUnless(sys.platform.startswith("linux"), "AF_UNIX datagrams")
    def test_devd_is_told(self):
        import socket
        devd = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        devd.bind(E.DEVD_SOCK)
        self.addCleanup(devd.close)
        devd.settimeout(1.0)
        self.b.remote(A, "Interface")
        self.b.net.run(1.0)
        self.assertEqual(devd.recv(64), b"avb")


if __name__ == "__main__":
    unittest.main()
