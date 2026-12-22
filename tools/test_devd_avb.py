#!/usr/bin/env python3
"""
Tests for devd's AVB devices (D2 stage 2, discovery proposal sec. 14.4):
devd reading the board's AVDECC controller, with the controller itself
running on test_avdecc_controller's made-up network (the board's real
entity, controller and Host; remotes running our own entity code; the
Mac's dump; another controller). devd's requests go to the controller
exactly as avb_entityd passes them on (avb_entityd.command).

    python -m unittest test_devd_avb
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import avb_entityd as E                              # noqa: E402
import devd                                          # noqa: E402
import devd_pool as P                                # noqa: E402
from test_avdecc_controller import A, B, BOARD, Bench, OtherController, ClockEntity, ClockModel  # noqa: E402
from test_devd_scan import FakeFs                    # noqa: E402

AID, BID = f"avb:{A:016x}", f"avb:{B:016x}"


class Case(unittest.TestCase):
    def setUp(self):
        self.run = tempfile.mkdtemp(prefix="devd-avb-")
        self.addCleanup(shutil.rmtree, self.run)
        for p in (unittest.mock.patch.object(E, "log", lambda s: None),
                  unittest.mock.patch.object(devd, "log", self.logged.append)):
            p.start()
            self.addCleanup(p.stop)
        self.b = Bench()
        self.sent = []
        self.d = devd.Devd(fs=FakeFs({}, {}), segments=P.TODAY, run_dir=self.run,
                           strings_for=None, unit=lambda *a: None,
                           avb_read=lambda: json.loads(json.dumps(self.b.report())),
                           avb_send=self.send, clock=lambda: self.b.net.now)

    logged = []

    def send(self, text):
        self.sent.append(text)
        E.command(self.b.ctl, text, self.b.net.now)

    def settle(self, seconds=2.0):
        """The network runs, devd looks again (as on entityd's "avb")."""
        self.b.net.run(seconds)
        self.d.reconcile()
        self.b.net.run(seconds)
        self.d.reconcile()

    def report(self):
        with open(os.path.join(self.run, "devices.json")) as f:
            return json.load(f)

    def dev(self, ident):
        return next((d for d in self.report()["devices"] if d["id"] == ident), None)

    def ports(self, ident, key):
        return [c["port"] for c in self.dev(ident)[key]]

    def in_use(self, *tokens):
        return self.d.command(" ".join(("in-use",) + tokens))


class Listing(Case):
    def test_the_mac_as_macos_connected_it(self):
        e, _ = self.b.mac_fixture()
        mac = f"avb:{e.m.entity_id:016x}"
        self.b.net.run(1.0)
        macos = OtherController(self.b.net)
        macos.connect(e.m.entity_id, BOARD)                       # the Mac's talker -> the board
        macos.connect(BOARD, e.m.entity_id)                       # the board's talker -> the Mac
        self.settle()
        d = self.dev(mac)
        self.assertEqual((d["name"], d["kind"], d["state"], d["clock"], d["room"]),
                         ("StudioRunner AVB", "avb", "connected", "board", "ok"))
        self.assertEqual([c["label"] for c in d["inputs"]], [f"Out {i}" for i in range(1, 9)])
        self.assertEqual(self.ports(mac, "inputs"), list(range(13, 21)))
        self.assertEqual(self.ports(mac, "outputs"), list(range(13, 21)))
        self.assertEqual({c["stream"] for c in d["inputs"] + d["outputs"]}, {0})
        self.assertEqual(d["streams"], [
            {"direction": "input", "index": 0, "name": d["streams"][0]["name"], "connected": "board",
             "reason": None},
            {"direction": "output", "index": 0, "name": d["streams"][1]["name"], "connected": "board",
             "reason": None}])
        self.assertIsNone(self.dev("network"))
        self.in_use(mac, f"{mac}@input:0", f"{mac}@output:0")    # routed, and connected already
        self.settle(12.0)
        self.assertEqual(self.sent, [])

    def test_available_until_connected(self):
        self.b.remote(A, "Stage box")
        self.settle()
        d = self.dev(AID)
        self.assertEqual((d["state"], d["room"]), ("available", "ok"))
        self.assertEqual(self.ports(AID, "inputs"), [None] * 8)

    def test_no_room_while_another_talker_has_the_sink(self):
        self.b.remote(A, "First")
        self.b.remote(B, "Second")
        self.b.net.run(1.0)
        OtherController(self.b.net).connect(A, BOARD)
        self.settle()
        self.assertEqual((self.dev(AID)["room"], self.dev(BID)["room"]), ("ok", "none"))
        self.assertEqual(self.ports(BID, "inputs"), [None] * 8)

    def test_listeners_share_the_boards_talker(self):
        self.b.remote(A, "Speaker A")
        self.b.remote(B, "Speaker B")
        self.b.net.run(1.0)
        macos = OtherController(self.b.net)
        macos.connect(BOARD, A)
        macos.connect(BOARD, B)
        self.settle()
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))
        self.assertEqual(self.ports(BID, "outputs"), list(range(13, 21)))

    def test_a_device_that_doesnt_answer(self):
        import struct
        import avdecc_pdu as PDU
        net = self.b.net
        mac = struct.pack(">Q", A)[2:]
        net.add(mac, lambda src, pdu, now: None)
        net.sender(mac)(PDU.ADP_ACMP_MAC, PDU.pack_adp(PDU.ADP_ENTITY_AVAILABLE, 10, A, A | 1, 0, 1,
                                                       0, 1, 0, 0, 1, 0, 0))
        self.settle()
        d = self.dev(AID)
        self.assertEqual((d["supported"], d["inputs"]), (False, []))
        self.assertTrue(d["reason"])

    def test_without_a_controller(self):
        self.d.avb_read = lambda: None
        self.d.reconcile()
        self.assertEqual([d["id"] for d in self.report()["devices"]], ["computer"])


class Automatic(Case):
    def test_a_routed_talker_gets_the_free_sink(self):
        self.b.remote(A, "Stage box")
        self.settle()
        self.assertEqual(self.in_use(AID, f"{AID}@input:0"), "in use: 1, AVB streams 1")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))
        self.assertEqual(self.dev(AID)["state"], "connected")

    def test_a_routed_listener_is_fed(self):
        self.b.remote(A, "Speaker")
        self.settle()
        self.in_use(AID, f"{AID}@output:0")
        self.settle()
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))
        self.assertEqual(self.sent, [f"connect {AID} in 0"])

    def test_nothing_without_routing(self):
        self.b.remote(A, "Stage box")
        self.in_use(AID)                                          # in use, but no stream named
        self.settle(5.0)
        self.assertEqual(self.sent, [])

    def test_the_sink_is_handed_over_only_when_free_of_routing(self):
        """DQ2."""
        self.b.remote(A, "First")
        self.b.remote(B, "Second")
        self.settle()
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.in_use(f"{AID}@input:0", f"{BID}@input:0")           # both routed: A keeps it
        self.settle(12.0)
        self.assertEqual(self.b.report()["board"]["sink"]["id"], AID)
        self.in_use(f"{BID}@input:0")                             # A unrouted: B gets it
        self.settle()
        self.assertEqual(self.b.report()["board"]["sink"]["id"], BID)
        self.assertEqual(self.ports(BID, "inputs"), list(range(13, 21)))
        self.assertEqual(self.ports(AID, "inputs"), [None] * 8)

    def test_one_talker_at_a_time(self):
        self.b.remote(A, "First")
        self.b.remote(B, "Second")
        self.settle()
        self.in_use(f"{AID}@input:0", f"{BID}@input:0")
        self.settle()
        self.assertEqual(len([t for t in self.sent if t.startswith("connect")]), 1)

    def test_a_busy_listener_is_not_taken(self):
        r = self.b.remote(A, "Speaker")
        self.b.remote(B, "Someone's talker")
        self.b.net.run(1.0)
        OtherController(self.b.net).connect(B, A)
        self.settle()
        self.in_use(f"{AID}@output:0")
        self.settle()
        self.assertEqual((self.sent, r.bound[-1]["talker"]), ([], B))

    def test_a_format_it_cant_take(self):
        from test_avdecc_controller import TWO
        self.b.remote(A, "Two channels", formats=(TWO,), current=TWO)
        self.settle()
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.dev(AID)["streams"][0]["reason"], "format")

    def test_asked_again_only_after_a_while(self):
        r = self.b.remote(A, "Stage box")
        self.settle()
        r.quiet = True                                            # it won't answer now
        self.in_use(f"{AID}@input:0")
        start = self.b.net.now
        self.d.reconcile()
        while self.b.net.now < start + devd.CONNECT_RETRY_S - 0.5:
            self.b.net.run(0.5)
            self.d.reconcile()
        self.assertEqual(len(self.sent), 1)
        self.b.net.run(1.0)
        self.d.reconcile()
        self.assertEqual(len(self.sent), 2)

    def test_the_clock_follows_after_an_automatic_connect(self):
        r = self.b.remote(A, "Interface", entity_cls=ClockEntity, cls=ClockModel)
        self.settle()
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(r.e.sets, (1,))
        self.assertEqual(self.dev(AID)["clock"], "board")
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))   # fed, to follow


class Commands(Case):
    def setUp(self):
        super().setUp()
        self.r = self.b.remote(A, "Interface")
        self.b.remote(B, "Other")
        self.settle()

    def test_connect_and_disconnect(self):
        self.assertEqual(self.d.command(f"connect {AID} input 0"), f"connect {AID} input 0: asked")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))
        self.assertEqual(self.d.command(f"disconnect {AID} input 0"),
                         f"disconnect {AID} input 0: asked")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), [None] * 8)
        self.assertEqual(self.d.command(f"disconnect {AID} input 0"),
                         f"disconnect {AID} input 0: not connected")

    def test_a_routed_stream_the_user_disconnects_stays_disconnected(self):
        """§14.7 step 4: the routing stays and goes silent, until the user
        connects it or routes it afresh."""
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))
        self.d.command(f"disconnect {AID} input 0")
        self.settle(8.0)                                          # past CONNECT_RETRY_S
        self.assertEqual(self.ports(AID, "inputs"), [None] * 8)
        self.assertEqual(self.sent, [f"connect {AID} out 0", f"disconnect {AID} out 0"])
        self.in_use(f"{AID}@input:0")                             # the same routing again: still held
        self.settle(8.0)
        self.assertEqual(len(self.sent), 2)
        self.in_use()                                             # unrouted, routed again: connects
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))

    def test_connecting_ends_the_hold(self):
        self.in_use(f"{AID}@output:0")
        self.settle()
        self.d.command(f"disconnect {AID} output 0")
        self.settle()
        self.d.command(f"connect {AID} output 0")
        self.settle()
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))
        OtherController(self.b.net).connect(BOARD, A, name="DISCONNECT_RX_COMMAND")  # someone else: devd again
        self.settle(8.0)
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))
        self.assertEqual(self.sent[-1], f"connect {AID} in 0")

    def test_refusals(self):
        self.assertEqual(self.d.command("connect avb:0000000000000001 input 0"),
                         "connect avb:0000000000000001 input 0: not available")
        self.assertEqual(self.d.command(f"connect {AID} input 4"), f"connect {AID} input 4: no such stream")
        self.assertTrue(self.d.command(f"connect {AID} sideways 0").endswith("not a command"))
        self.assertTrue(self.d.command(f"connect {AID} input 0 please").endswith("not a command"))
        self.assertTrue(self.d.command(f"disconnect {AID} input 0 take").endswith("not a command"))
        self.assertEqual(self.sent, [])

    def test_a_format_it_cant_take(self):
        from test_avdecc_controller import TWO
        self.b.remote(0x02000000000000D1, "Two channels", formats=(TWO,), current=TWO)
        self.settle()
        line = "connect avb:02000000000000d1 input 0"
        self.assertEqual(self.d.command(line), f"{line}: format")
        self.assertEqual(self.sent, [])

    def test_the_sink_in_use_needs_take(self):
        self.in_use(f"{BID}@input:0")
        self.settle()
        line = f"connect {AID} input 0"
        self.assertEqual(self.d.command(line), f"{line}: the board's sink is in use")
        self.assertEqual(self.d.command(line + " take"), f"{line}: asked")
        self.settle()
        self.assertEqual(self.b.report()["board"]["sink"]["id"], AID)

    def test_take_a_busy_listener(self):
        OtherController(self.b.net).connect(B, A)
        self.settle()
        self.assertEqual(self.d.command(f"connect {AID} output 0 take"), f"connect {AID} output 0: asked")
        self.settle()
        self.assertEqual(self.r.bound[-1]["talker"], BOARD)
        self.assertEqual(self.sent[-1], f"connect {AID} in 0 take")

    def test_stream_tokens(self):
        self.assertEqual(devd.stream_token(f"{AID}@input:3"), (AID, "input", 3))
        for bad in (AID, f"{AID}@input", f"{AID}@sideways:0", f"{AID}@input:x", "@input:0"):
            self.assertIsNone(devd.stream_token(bad), bad)
        self.in_use("usb:1:2:X", f"{AID}@output:0")
        self.assertEqual(self.d.in_use, {"usb:1:2:X", AID})


if __name__ == "__main__":
    unittest.main()
