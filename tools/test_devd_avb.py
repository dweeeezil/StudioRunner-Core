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
from test_avdecc_controller import (A, B, BOARD, Bench, OtherController, ClockEntity,  # noqa: E402
                                    ClockModel, OwnControllerEntity)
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

    def test_a_talker_that_refuses_the_board_is_tried_once(self):
        """macOS's talker (ACMP 16): no retry every CONNECT_RETRY_S."""
        self.b.remote(A, "Mac", entity_cls=OwnControllerEntity)
        self.settle()
        self.in_use(f"{AID}@input:0")
        for _ in range(4):
            self.settle(8.0)
        self.assertEqual(self.sent, [f"connect {AID} out 0"])
        stream = next(s for s in self.dev(AID)["streams"] if s["direction"] == "input")
        self.assertEqual(stream["reason"], "own controller")
        line = f"connect {AID} input 0"
        self.assertEqual(self.d.command(line + " take"), f"{line}: own controller")

    def test_the_clock_follows_after_an_automatic_connect(self):
        r = self.b.remote(A, "Interface", entity_cls=ClockEntity, cls=ClockModel)
        self.settle()
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(r.e.sets, (1,))
        self.assertEqual(self.dev(AID)["clock"], "board")
        self.assertEqual(self.ports(AID, "outputs"), list(range(13, 21)))   # fed, to follow


class ComingBack(Case):
    """macOS gives itself a new entity id and model id each time the board is
    enabled on the Mac (bench 2026-12-22): a device is known by its MAC."""

    A2 = A + 1                                   # the same model id (model() keeps the top 48 bits)

    def test_back_with_a_new_entity_id_keeps_its_id_and_routing(self):
        r = self.b.remote(A, "Mac")
        self.settle()
        self.in_use(f"{AID}@input:0")
        self.settle()
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))
        r.e.stop()                                                # unticked in the browser
        self.settle()
        self.assertIsNone(self.dev(AID))
        self.b.remote(self.A2, "Mac", mac=r.mac)                  # ticked again: a new entity id
        self.settle()
        self.settle()                                             # found, then connected
        self.assertIsNone(self.dev(f"avb:{self.A2:016x}"))
        self.assertEqual(self.ports(AID, "inputs"), list(range(13, 21)))
        self.assertEqual(self.sent[-1], f"connect avb:{self.A2:016x} out 0")   # in its own terms
        line = f"disconnect {AID} input 0"
        self.assertEqual(self.d.command(line), f"{line}: asked")
        self.assertEqual(self.sent[-1], f"disconnect avb:{self.A2:016x} out 0")

    def fake(self, *devs, sink=None):
        return {"version": 1, "board": {"entity_id": f"{BOARD:016x}", "sink": sink},
                "devices": [{"id": i, "entity_id": i[4:], "name": "Mac", "mac": mac[0],
                             "model_id": mac[1], "state": "ready", "clock": "board",
                             "streams": [{"direction": "out", "index": 0, "name": "", "reason": None,
                                          "channels": ["Out 1"], "format": "0", "connected": None}]}
                            for i, *mac in ((d[0], d[1], d[2] if len(d) > 2 else "0200000000000001")
                                            for d in devs)]}

    def devd_with(self, avb, state=None, saved=None):
        return devd.Devd(fs=FakeFs({}, {}), segments=P.TODAY, run_dir=self.run, state=state,
                         strings_for=None, unit=lambda *a: None, avb_read=lambda: avb[0],
                         avb_send=self.sent.append, clock=lambda: 0.0,
                         save=saved.append if saved is not None else None)

    def ids(self, d):
        d.reconcile()
        return [x["id"] for x in d.avb_devices()]

    def test_known_across_a_restart_of_devd(self):
        avb, saved = [self.fake(("avb:00000000000000a1", "02:00:00:00:00:a1"))], []
        self.ids(self.devd_with(avb, saved=saved))
        avb[0] = self.fake(("avb:00000000000000a2", "02:00:00:00:00:a1"),
                             sink={"talker": "00000000000000a2", "stream": 0, "id": "avb:00000000000000a2"})
        d = self.devd_with(avb, state=saved[-1])
        self.assertEqual(self.ids(d), ["avb:00000000000000a1"])
        self.assertEqual(d._sink(), ("avb:00000000000000a1", 0))

    def test_two_at_once_with_one_mac_and_model(self):
        for order in ((0, 1), (1, 0)):                        # whatever order the controller lists them in
            devs = [("avb:00000000000000a1", "02:00:00:00:00:a1"), ("avb:00000000000000a2", "02:00:00:00:00:a1")]
            avb = [self.fake(*(devs[i] for i in order))]
            d = self.devd_with(avb, state={"version": 1, "avb": {"02:00:00:00:00:a1": "avb:00000000000000a1"}})
            self.assertEqual(sorted(self.ids(d)), ["avb:00000000000000a1", "avb:00000000000000a2"])
            self.assertEqual(d._cid("avb:00000000000000a1"), "avb:00000000000000a1")   # the original keeps it

    def test_back_with_a_new_model_id_too(self):
        """The bench: entity …0134 / model …0025, then …0135 / model …0026."""
        avb = [self.fake(("avb:00000000000000a1", "02:00:00:00:00:A1", "0200000000000025"))]
        d = self.devd_with(avb)
        self.ids(d)
        avb[0] = self.fake(("avb:00000000000000a2", "02:00:00:00:00:a1", "0200000000000026"))
        self.assertEqual(self.ids(d), ["avb:00000000000000a1"])
        self.assertEqual(d._cid("avb:00000000000000a1"), "avb:00000000000000a2")

    def test_another_mac_is_another_device(self):
        avb = [self.fake(("avb:00000000000000a1", "02:00:00:00:00:a1"))]
        d = self.devd_with(avb)
        self.ids(d)
        avb[0] = self.fake(("avb:00000000000000b1", "02:00:00:00:00:b1"))
        self.assertEqual(self.ids(d), ["avb:00000000000000b1"])

    def test_old_mac_and_model_keys_are_dropped(self):
        d = self.devd_with([self.fake()], state={"version": 1, "avb": {
            "02:00:00:00:00:a1/0200000000000001": "avb:00000000000000a1"}})
        self.assertEqual(d.avb_known, {})

    def test_forgotten_it_comes_back_new(self):
        avb = [self.fake(("avb:00000000000000a1", "02:00:00:00:00:a1"))]
        d = self.devd_with(avb)
        self.ids(d)
        avb[0] = self.fake()
        self.ids(d)
        self.assertEqual(d.command("forget avb:00000000000000a1"), "forgot avb:00000000000000a1")
        avb[0] = self.fake(("avb:00000000000000a2", "02:00:00:00:00:a1"))
        self.assertEqual(self.ids(d), ["avb:00000000000000a2"])

    def test_a_device_without_mac_or_model_keeps_the_controllers_id(self):
        avb = [{"version": 1, "board": {"sink": None}, "devices": [{"id": "sim:x", "name": "X", "streams": []}]}]
        self.assertEqual(self.ids(self.devd_with(avb)), ["sim:x"])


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
