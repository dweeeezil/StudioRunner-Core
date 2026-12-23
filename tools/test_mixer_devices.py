#!/usr/bin/env python3
"""
Tests for mixer_devices.py (D1): the device table (endpoints numbered once
and kept, ports only while connected, the config block, the user's names,
forget, what is in use, the stored form), devd's report file and command
socket (FileDevices), and the simulator's devices (SimDevices).

    python3 -m unittest -v test_mixer_devices          (from tools/)
"""

import json
import os
import shutil
import socket
import tempfile
import time
import unittest
import unittest.mock

import devd_pool as P                                # noqa: E402
import mixer_devices as M


def chans(labels, first=None, stream=0):
    return [{"label": lab, "port": (first + i) if first else None, "stream": stream}
            for i, lab in enumerate(labels)]


def dev(ident, ins=(), outs=(), first_in=None, first_out=None, state="connected", kind="usbHost",
        name=None, **extra):
    return {"id": ident, "kind": kind, "name": name or ident.upper(), "state": state, "supported": True,
            "inputs": chans(ins, first_in), "outputs": chans(outs, first_out), **extra}


def report(*devices):
    return {"version": 1, "devices": list(devices)}


class Quiet(unittest.TestCase):
    def setUp(self):
        self.said = []
        self.t = M.DeviceTable(log=self.said.append)


class Endpoints(Quiet):
    def test_numbered_in_report_order_inputs_then_outputs(self):
        self.t.update(report(dev("a", ["1", "2"], ["L"], 1, 1), dev("b", ["x"], [], 3)))
        self.assertEqual(self.t.options("inputs"), [(1, "A \u00b7 1"), (2, "A \u00b7 2"), (4, "B \u00b7 x")])
        self.assertEqual(self.t.options("outputs"), [(3, "A \u00b7 L")])
        self.assertEqual(self.t.next, 5)

    def test_numbers_kept_when_a_device_returns_or_others_come_first(self):
        self.t.update(report(dev("a", ["1"], [], 1)))
        self.t.update(report(dev("b", ["x"], [], 1), dev("a", ["1"], [], 2)))
        self.assertEqual(self.t.options("inputs"), [(1, "A \u00b7 1"), (2, "B \u00b7 x")])
        self.t.update(report())
        self.t.update(report(dev("a", ["1"], [], 3)))
        self.assertEqual(self.t.port(1), 3)
        self.assertEqual(self.t.next, 3)

    def test_more_channels_get_new_numbers_and_the_old_keep_theirs(self):
        self.t.update(report(dev("a", ["1"], ["o"], 1, 1)))
        self.t.update(report(dev("a", ["1", "2"], ["o"], 1, 1)))
        self.assertEqual(self.t.options("inputs"), [(1, "A \u00b7 1"), (3, "A \u00b7 2")])
        self.t.update(report(dev("a", ["1"], [], 1)))            # fewer: none dropped
        self.assertEqual(len(self.t.options("inputs")), 2)
        self.assertEqual(self.t.options("outputs"), [(2, "A \u00b7 o")])

    def test_a_second_stream_counts_its_own_channels(self):
        d = dev("a", ["1"], [], 1)
        d["inputs"] += chans(["s1"], None, stream=1)
        self.t.update(report(d))
        d2 = dev("a", ["1", "2"], [], 1)
        d2["inputs"] += chans(["s1"], None, stream=1)
        self.t.update(report(d2))
        self.assertEqual(self.t.options("inputs"), [(1, "A \u00b7 1"), (3, "A \u00b7 2"), (2, "A \u00b7 s1")])

    def test_the_device_labels_follow_devd(self):
        self.t.update(report(dev("a", ["1"], [], 1, name="Old")))
        self.t.update(report(dev("a", ["Mic 1"], [], 1, name="New")))
        self.assertEqual(self.t.options("inputs"), [(1, "New \u00b7 Mic 1")])


class Ports(Quiet):
    def test_only_while_connected_and_only_channels_with_one(self):
        self.t.update(report(dev("a", ["1", "2", "3"], [], 5), dev("c", ["1"], [], 9, state="missing")))
        self.assertEqual(self.t.ports, {1: 5, 2: 6, 3: 7})
        self.assertEqual((self.t.state_of("a"), self.t.state_of("c")), ("connected", "missing"))   # reported missing
        self.assertEqual([d["state"] for d in self.t.config()], ["connected", "missing"])
        self.assertEqual((self.t.port(4), self.t.port(0), self.t.port(99)), (0, 0, 0))
        d = dev("a", ["1", "2", "3"], [])
        d["inputs"][0]["port"], d["inputs"][1]["port"] = 2, 0     # short: two have none
        self.t.update(report(d))
        self.assertEqual(self.t.ports, {1: 2})

    def test_what_changed(self):
        self.assertEqual(self.t.update(report(dev("a", ["1"], [], 1))), (True, True, True))
        self.assertEqual(self.t.update(report(dev("a", ["1"], [], 1))), (False, False, False))
        self.assertEqual(self.t.update(report(dev("a", ["1"], [], 2))), (False, True, False))
        self.assertEqual(self.t.update(report(dev("a", ["1"], []))), (True, True, False))   # active: no
        self.assertEqual(self.t.update(report(dev("a", ["1"], [], 2, room="ok"))), (True, True, False))
        self.assertEqual(self.t.update(None), (True, True, False))
        self.assertEqual(self.t.state_of("a"), "missing")


class Config(Quiet):
    def test_the_block(self):
        self.t.update(report(dev("a", ["1", "2"], ["o"], 1, None, clock="resampled", room="short", rate=44100),
                             {"id": "midi", "kind": "usbHost", "name": "Keys", "state": "connected",
                              "supported": False, "reason": "no audio streams", "inputs": [], "outputs": []}))
        self.t.label(2, "Snare")
        self.t.alias("a", "Rack")
        a, midi = self.t.config()
        self.assertEqual(a, {"id": "a", "kind": "usbHost", "name": "A", "alias": "Rack", "state": "connected",
                             "supported": True, "clock": {"mode": "resampled"}, "room": "short", "rate": 44100,
                             "inputs": [{"endpoint": 1, "label": "1", "ownLabel": "1", "active": True},
                                        {"endpoint": 2, "label": "Snare", "ownLabel": "2", "active": True}],
                             "outputs": [{"endpoint": 3, "label": "o", "ownLabel": "o", "active": False}]})
        self.assertEqual(midi, {"id": "midi", "kind": "usbHost", "name": "Keys", "alias": "", "state": "connected",
                                "supported": False, "reason": "no audio streams", "inputs": [], "outputs": []})
        self.assertEqual(self.t.options("inputs"), [(1, "Rack \u00b7 1"), (2, "Rack \u00b7 Snare")])
        self.t.update(report())
        self.assertEqual([d["id"] for d in self.t.config()], ["a"])          # the unsupported isn't kept
        self.assertEqual(self.t.config()[0]["state"], "missing")
        self.assertNotIn("clock", self.t.config()[0])

    def test_bad_entries_in_the_report_are_skipped_and_said(self):
        bad = [{"id": "x"}, "nope", dev("y", ["1"], [], 1, kind=""),
               {**dev("z", [], []), "inputs": [{"port": 1}]}]
        self.t.update({"version": 1, "devices": bad + [dev("ok", ["1"], [], 1)]})
        self.assertEqual([d["id"] for d in self.t.config()], ["ok"])
        self.assertEqual(sum("malformed" in m for m in self.said), 4)
        self.t.update({"version": 2, "devices": [dev("ok", ["1"], [], 1)]})
        self.assertEqual(self.t.ports, {})
        self.assertTrue(any("version" in m for m in self.said))


class UsersCommands(Quiet):
    def setUp(self):
        super().setUp()
        self.t.update(report(dev("a", ["1"], ["o"], 1, 1)))

    def test_alias_and_label_and_their_refusals(self):
        self.assertIsNone(self.t.alias("a", "Drums"))
        self.assertIsNone(self.t.label(1, "Kick"))
        self.assertEqual(self.t.options("inputs"), [(1, "Drums \u00b7 Kick")])
        self.assertIsNone(self.t.alias("a", ""))
        self.assertIsNone(self.t.label(1, ""))
        self.assertEqual(self.t.options("inputs"), [(1, "A \u00b7 1")])
        self.assertIn("no device", self.t.alias("b", "x"))
        self.assertIn("no endpoint", self.t.label(9, "x"))
        for bad in ("x" * 33, "tab\there", 5):
            self.assertIsNotNone(self.t.alias("a", bad), bad)
            self.assertIsNotNone(self.t.label(1, bad), bad)
        self.assertIsNone(self.t.alias("a", "\u00e9" * 16))                 # 32 bytes
        self.assertEqual(self.t.devices["a"].alias, "\u00e9" * 16)

    def test_forget_only_a_missing_device(self):
        self.assertEqual(self.t.forget("a")[0], None)
        self.assertIn("present", self.t.forget("a")[1])
        self.assertIn("no device", self.t.forget("b")[1])
        self.t.update(report())
        self.assertEqual(self.t.forget("a"), ({1, 2}, None))
        self.assertEqual(self.t.config(), [])
        self.t.update(report(dev("a", ["1"], ["o"], 1, 1)))
        self.assertEqual(self.t.options("inputs"), [(3, "A \u00b7 1")])    # new numbers

    def test_in_use(self):
        self.t.update(report(dev("a", ["1"], ["o"], 1, 1), dev("b", ["1"], [], 2)))
        self.assertEqual(self.t.in_use({2}), ["a"])
        self.assertEqual(self.t.in_use({3, 1, 0, 99}), ["a", "b"])
        self.assertEqual(self.t.in_use(set()), [])
        self.assertEqual(self.t.numbers(), {1, 2, 3})


class Stored(Quiet):
    def test_round_trip(self):
        self.t.update(report(dev("a", ["1"], ["o"], 1, 1)))
        self.t.alias("a", "Rack")
        self.t.label(2, "Out")
        st = json.loads(json.dumps(self.t.stored()))
        u = M.DeviceTable(st, log=self.said.append)
        self.assertEqual(u.stored(), st)
        self.assertEqual(u.options("outputs"), [(2, "Rack \u00b7 Out")])
        self.assertEqual(u.state_of("a"), "missing")
        u.update(report(dev("b", ["1"], [], 2)))
        self.assertEqual(u.options("inputs")[-1], (3, "B \u00b7 1"))

    def test_next_is_never_behind_the_numbers(self):
        self.t.update(report(dev("a", ["1"], [], 1)))
        st = self.t.stored()
        st["next"] = 1
        self.assertEqual(M.DeviceTable(st, log=self.said.append).next, 2)

    def test_an_unusable_table_starts_empty_and_is_said(self):
        good = (self.t.update(report(dev("a", ["1"], ["o"], 1, 1))), self.t.stored())[1]
        twice = json.loads(json.dumps(good))
        twice["devices"][0]["outputs"][0]["endpoint"] = 1
        dup = json.loads(json.dumps(good))
        dup["devices"].append(dup["devices"][0])
        zero = json.loads(json.dumps(good))
        zero["devices"][0]["inputs"][0]["endpoint"] = 0
        for bad in ({"version": 2, "devices": []}, {"version": 1}, twice, dup, zero, "text",
                    {"version": 1, "devices": [{"id": "a"}]}):
            said = []
            t = M.DeviceTable(bad, log=said.append)
            self.assertEqual((t.devices, t.next), ({}, 1), bad)
            self.assertTrue(any("unusable" in m for m in said), bad)


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="devices-")
        self.path = os.path.join(self.dir, "devices.json")
        self.said = []
        self.f = M.FileDevices(self.path, os.path.join(self.dir, "devd.sock"), log=self.said.append)

    def tearDown(self):
        if self.f.sock is not None:
            self.f.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, obj):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(obj, fh)
        os.replace(tmp, self.path)                    # as devd writes it

    def test_read_only_when_changed(self):
        self.assertEqual(self.f.read(), (True, None))     # none yet: the first look says so
        self.assertEqual(self.f.read(), (False, None))
        self.write(report(dev("a")))
        self.assertEqual(self.f.read(), (True, report(dev("a"))))
        self.assertEqual(self.f.read(), (False, None))
        self.write(report(dev("b")))
        self.assertEqual(self.f.read()[1], report(dev("b")))
        os.remove(self.path)
        self.assertEqual(self.f.read(), (True, None))

    def test_a_broken_file_is_said_and_read_again(self):
        with open(self.path, "w") as fh:
            fh.write("{")
        self.assertEqual(self.f.read(), (True, None))
        self.assertTrue(self.said)
        self.assertEqual(self.f.read(), (True, None))     # tried again, not taken as read

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name != "nt", "needs AF_UNIX datagrams")
    def test_commands_reach_devd_and_a_missing_devd_is_only_said(self):
        self.f.in_use(["a"])                           # nobody listening
        self.assertTrue(any("in-use" in m for m in self.said))
        devd = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        devd.bind(self.f.sock_path)
        self.addCleanup(devd.close)
        devd.settimeout(2)
        self.f.in_use(["a", "b"])
        self.f.in_use([])
        self.f.forget("c")
        self.assertEqual([devd.recv(100) for _ in range(3)], [b"in-use a b", b"in-use", b"forget c"])


class Simulated(unittest.TestCase):
    def ids(self, sim):
        return [d["id"] for d in sim.report()["devices"]]

    def test_the_default_is_the_boards_pool(self):
        sim = M.SimDevices()
        r = sim.report()
        self.assertEqual(self.ids(sim), ["computer", "sim:mac", "sim:interface"])
        ports = {d["id"]: [c["port"] for c in d["inputs"]] for d in r["devices"]}
        self.assertEqual(ports, {"computer": list(range(1, 9)), "sim:mac": list(range(9, 17)),
                                 "sim:interface": [17, 18, 19, 20]})
        t = M.DeviceTable(log=lambda m: None)
        t.update(r)
        self.assertEqual(len(t.ports), 40)

    def test_plug_unplug_and_no_room(self):
        sim = M.SimDevices(segments=P.TODAY)     # 4 ports for USB devices: room runs out
        self.assertEqual(sim.read()[0], True)
        self.assertEqual(sim.read(), (False, None))
        self.assertIsNone(sim.plug("sim:big"))
        big = sim.report()["devices"][-1]
        self.assertEqual((big["room"], {c["port"] for c in big["inputs"]}), ("none", {None}))
        self.assertIsNone(sim.unplug("sim:interface"))
        big = sim.report()["devices"][-1]
        self.assertEqual((big["room"], [c["port"] for c in big["inputs"][:5]]), ("short", [1, 2, 3, 4, None]))
        self.assertIn("isn't plugged", sim.unplug("sim:interface"))
        self.assertIn("is plugged", sim.plug("sim:big"))
        self.assertIn("no simulated device", sim.plug("usb:1234"))
        self.assertTrue(sim.read()[0])

    def test_in_use_keeps_a_device_from_growing(self):
        sim = M.SimDevices(("sim:interface", "sim:big"), segments=P.TODAY)
        sim.in_use(["sim:big"])                 # no ports yet: it may still get them
        sim.unplug("sim:interface")
        self.assertEqual(sim.report()["devices"][-1]["room"], "short")

    def test_an_unsupported_device_is_listed_with_its_reason(self):
        sim = M.SimDevices(("sim:unsupported",))
        d = sim.report()["devices"][-1]
        self.assertEqual((d["supported"], d["reason"], d["inputs"]), (False, "no audio streams", []))
        self.assertIsNone(sim.unplug("sim:unsupported"))

    def test_forget(self):
        sim = M.SimDevices()
        sim.unplug("sim:interface")
        sim.forget("sim:interface")
        self.assertNotIn("sim:interface", sim.pool.memory)



def avb(sim, ident):
    return next(d for d in sim.report()["devices"] if d["id"] == ident)


def ports(d, key):
    return [c["port"] for c in d[key]]


class SimulatedAvb(unittest.TestCase):
    """The simulator's AVB devices, on devd's own rules (D2, sec. 14.4)."""

    def setUp(self):
        p = unittest.mock.patch("devd.log", lambda m: None)
        p.start()
        self.addCleanup(p.stop)
        self.sim = M.SimDevices()

    def test_the_mac_comes_connected(self):
        d = avb(self.sim, "sim:mac")
        self.assertEqual((d["kind"], d["state"], d["clock"]), ("avb", "connected", "board"))
        self.assertEqual((ports(d, "inputs"), ports(d, "outputs")), ([*range(9, 17)], [*range(9, 17)]))
        self.assertEqual([(s["direction"], s["connected"]) for s in d["streams"]],
                         [("input", "board"), ("output", "board")])

    def test_routing_a_talker_takes_the_sink_and_feeds_it(self):
        self.sim.plug("sim:avb-interface")
        self.assertEqual(avb(self.sim, "sim:avb-interface")["state"], "available")
        self.sim.in_use(["sim:avb-interface", "sim:avb-interface@input:0"])
        d, mac = avb(self.sim, "sim:avb-interface"), avb(self.sim, "sim:mac")
        self.assertEqual((d["state"], d["clock"], ports(d, "inputs")), ("connected", "board", [*range(9, 17)]))
        self.assertEqual(ports(d, "outputs"), [*range(9, 17)])          # fed, to follow (U15)
        self.assertEqual((ports(mac, "inputs"), ports(mac, "outputs")), ([None] * 8, [*range(9, 17)]))

    def test_a_routed_talker_keeps_the_sink(self):
        """DQ2: the Mac's channels are routed: the interface waits."""
        self.sim.plug("sim:avb-interface")
        self.sim.in_use(["sim:mac@input:0", "sim:avb-interface@input:0"])
        self.assertEqual(ports(avb(self.sim, "sim:mac"), "inputs"), [*range(9, 17)])
        self.assertEqual(avb(self.sim, "sim:avb-interface")["room"], "none")

    def test_a_stagebox_heard_is_a_mismatch(self):
        self.sim.plug("sim:avb-stagebox")
        self.sim.in_use(["sim:avb-stagebox@input:0"])
        d = avb(self.sim, "sim:avb-stagebox")
        self.assertEqual((d["clock"], d["outputs"]), ("mismatch", []))

    def test_a_busy_speaker_needs_take(self):
        self.sim.plug("sim:avb-busy")
        self.sim.in_use(["sim:avb-busy@output:0"])
        self.assertEqual(ports(avb(self.sim, "sim:avb-busy"), "outputs"), [None] * 8)
        self.assertFalse(self.sim.avb.command("connect sim:avb-busy in 0"))     # as the controller: busy
        self.assertIsNone(self.sim.connect("connect", "sim:avb-busy", "output", 0, take=True))
        self.assertEqual(ports(avb(self.sim, "sim:avb-busy"), "outputs"), [*range(9, 17)])

    def test_another_format(self):
        self.sim.plug("sim:avb-24bit")
        d = avb(self.sim, "sim:avb-24bit")
        self.assertEqual({s["reason"] for s in d["streams"]}, {"format"})
        self.assertEqual(self.sim.connect("connect", "sim:avb-24bit", "input", 0), "format")
        self.sim.in_use(["sim:avb-24bit@input:0"])
        self.assertEqual(avb(self.sim, "sim:avb-24bit")["state"], "available")

    def test_connect_disconnect_and_unplug(self):
        self.sim.plug("sim:avb-speaker")
        self.assertIsNone(self.sim.connect("connect", "sim:avb-speaker", "output", 0))
        self.assertEqual(avb(self.sim, "sim:avb-speaker")["outputs"][0], {"label": "Left", "stream": 0, "port": 9})
        self.assertIsNone(self.sim.connect("disconnect", "sim:avb-speaker", "output", 0))
        self.assertEqual(avb(self.sim, "sim:avb-speaker")["state"], "available")
        self.assertEqual(self.sim.connect("disconnect", "sim:avb-speaker", "output", 0), "not connected")
        self.assertIsNone(self.sim.unplug("sim:mac"))
        self.assertNotIn("sim:mac", self.ids())
        self.assertEqual(self.sim.avb.sink, None)

    def ids(self):
        return [d["id"] for d in self.sim.report()["devices"]]

    def test_stable_entity_ids(self):
        self.assertEqual(M.SimAvb.eid("sim:mac"), M.SimAvb.eid("sim:mac"))
        self.assertEqual(M.SimAvb.eid("sim:mac"), "02" + f"{__import__('zlib').crc32(b'sim:mac'):014x}")


class AvbTable(unittest.TestCase):
    """The device table with AVB devices: states, streams, in-use, checks."""

    def setUp(self):
        p = unittest.mock.patch("devd.log", lambda m: None)
        p.start()
        self.addCleanup(p.stop)
        self.sim = M.SimDevices(("sim:mac", "sim:avb-interface", "sim:avb-busy", "sim:avb-24bit"))
        self.t = M.DeviceTable(log=lambda m: None)
        self.t.update(self.sim.report())

    def dev(self, ident):
        return next(d for d in self.t.config() if d["id"] == ident)

    def ep(self, ident, key, i=0):
        return self.dev(ident)[key][i]["endpoint"]

    def test_states_and_streams(self):
        self.assertEqual(self.dev("sim:mac")["state"], "connected")
        d = self.dev("sim:avb-interface")
        self.assertEqual((d["state"], d["clock"]), ("available", {"mode": "own"}))
        self.assertEqual(d["streams"], [
            {"direction": "input", "index": 0, "name": "Sim AVB Interface stream", "connected": None, "reason": None},
            {"direction": "output", "index": 0, "name": "Sim AVB Interface stream", "connected": None,
             "reason": None}])
        self.assertNotIn("streams", self.dev("computer"))
        self.assertEqual({e["active"] for e in d["inputs"]}, {False})

    def test_missing_after_it_goes(self):
        self.sim.unplug("sim:avb-interface")
        self.t.update(self.sim.report())
        self.assertEqual(self.dev("sim:avb-interface")["state"], "missing")
        self.assertNotIn("streams", self.dev("sim:avb-interface"))

    def test_in_use_names_avb_streams(self):
        used = [self.ep("sim:avb-interface", "inputs", 3), self.ep("sim:mac", "outputs"),
                self.ep("computer", "inputs")]
        self.assertEqual(self.t.in_use(used), ["computer", "sim:avb-interface", "sim:avb-interface@input:0",
                                               "sim:mac", "sim:mac@output:0"])

    def test_listeners_sharing_the_boards_talker(self):
        self.sim.connect("connect", "sim:avb-interface", "output", 0)
        self.t.update(self.sim.report())
        self.assertEqual(self.dev("sim:mac")["sharesOutputsWith"], ["sim:avb-interface"])
        self.assertEqual(self.dev("sim:avb-interface")["sharesOutputsWith"], ["sim:mac"])
        self.assertNotIn("sharesOutputsWith", self.dev("sim:avb-busy"))

    def test_connect_checks(self):
        mac_in = [self.ep("sim:mac", "inputs")]
        r = self.t.connect_refusal
        self.assertIn("not available", r("connect", "computer", "input", 0, ()))
        self.assertIn("not available", r("connect", "sim:nothing", "input", 0, ()))
        self.assertEqual(r("connect", "sim:mac", "input", 1, ()), "no input stream 1")
        self.assertEqual(r("connect", "sim:mac", "input", 0, ()), "connected already")
        self.assertIsNone(r("connect", "sim:avb-interface", "input", 0, ()))      # the Mac isn't routed
        self.assertIn("in use by Sim Computer (AVB)", r("connect", "sim:avb-interface", "input", 0, mac_in))
        self.assertIsNone(r("connect", "sim:avb-interface", "input", 0, mac_in, take=True))
        self.assertIn("another talker", r("connect", "sim:avb-busy", "output", 0, ()))
        self.assertIsNone(r("connect", "sim:avb-busy", "output", 0, (), take=True))
        self.assertEqual(r("connect", "sim:avb-24bit", "input", 0, ()), "can't be connected: format")
        self.assertIsNone(r("disconnect", "sim:mac", "output", 0, ()))
        self.assertEqual(r("disconnect", "sim:avb-interface", "output", 0, ()), "not connected to the board")


if __name__ == "__main__":
    unittest.main()
