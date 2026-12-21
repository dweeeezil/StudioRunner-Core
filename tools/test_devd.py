#!/usr/bin/env python3
"""Tests for devd (D1, discovery proposal sec. 13.2): the service's decisions
on the fake board (the 18i20 and the M2 as captured, and made-up devices),
plugged and unplugged by editing the fake files; systemctl is recorded.

    python -m unittest test_devd
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devd                                          # noqa: E402
import devd_pool as P                                # noqa: E402
from test_devd_scan import BENCH, FakeFs, add_card, stream_text   # noqa: E402

BIG, M2 = "usb:1235:8215:X0000000000001", "usb:07fd:000b:X000000002"
BIG_LINK, M2_LINK = "/sys/class/sound/card0/device", "/sys/class/sound/card4/device"
UNIT = "fpgamixer-usbhost-bridge@{}.service"


class Case(unittest.TestCase):

    def setUp(self):
        self.run = tempfile.mkdtemp(prefix="devd-")
        self.addCleanup(shutil.rmtree, self.run)
        self.fs = FakeFs.from_fixture(BENCH)
        self.units, self.saved, self.asked = [], [], []
        self.d = self.make()

    def make(self, state=None, segments=P.TODAY, fs=None):
        return devd.Devd(fs=fs or self.fs, segments=segments, state=state, run_dir=self.run,
                         strings_for=self.strings, unit=lambda *a: self.units.append(a),
                         save=self.saved.append)

    def strings(self, card, idx):
        self.asked.append((card.id, tuple(idx)))
        return {i: f"name{i}" for i in idx}

    def report(self):
        with open(os.path.join(self.run, "devices.json")) as f:
            return json.load(f)

    def dev(self, ident):
        return next(d for d in self.report()["devices"] if d["id"] == ident)

    def env(self, inst):
        with open(os.path.join(self.run, "usbhost", f"{inst}.env")) as f:
            return f.read()

    def unplug(self, link):
        self.fs.links.pop(link)

    def plug(self, link, target):
        self.fs.links[link] = target


class TheBench(Case):
    """Both interfaces at boot: the one with the lower card number arrives
    first (the 18i20, card 0) and has today's 4 ports; the M2 has no room."""

    def test_the_report(self):
        self.assertTrue(self.d.reconcile())
        devs = self.report()["devices"]
        self.assertEqual([(d["id"], d["name"], d["state"]) for d in devs],
                         [("computer", "Computer (USB)", "connected"), ("network", "Network (AVB)", "connected"),
                          (BIG, "Scarlett 18i20 USB", "connected"), (M2, "M2", "connected")])
        big, m2 = self.dev(BIG), self.dev(M2)
        self.assertEqual((big["room"], m2["room"]), ("short", "none"))
        self.assertEqual([c["port"] for c in big["inputs"]], [1, 2, 3, 4] + [None] * 16)
        self.assertEqual(big["inputs"][0]["label"], "name39")
        self.assertEqual(big["outputs"][19]["label"], "name38")
        self.assertEqual([c["port"] for c in m2["outputs"]], [None, None])
        self.assertEqual([c["label"] for c in m2["inputs"]], ["In 1", "In 2"])
        self.assertEqual([c["port"] for c in self.dev("computer")["inputs"]], list(range(5, 13)))
        self.assertEqual([c["port"] for c in self.dev("network")["outputs"]], list(range(13, 21)))
        self.assertNotIn("rate", big)

    def test_one_bridge_for_the_device_with_ports(self):
        self.d.reconcile()
        self.assertEqual(self.units, [("restart", UNIT.format("1-1.2"))])
        self.assertEqual(self.env("1-1.2"), "USBHOST_ARGS=-c 0 -l hw:FPGAmixerLink3 -i 20 -f S32_LE -r 48000 -I 4 "
                                            "-o 20 -F S32_LE -R 48000 -O 4\n")

    def test_nothing_changes_nothing_is_done(self):
        self.d.reconcile()
        self.units.clear()
        n = len(self.saved)
        self.assertFalse(self.d.reconcile())
        self.assertEqual((self.units, len(self.saved)), ([], n))

    def test_unplug_the_first_and_the_second_gets_the_ports(self):
        self.d.reconcile()
        self.units.clear()
        target = self.fs.realpath(BIG_LINK)
        self.unplug(BIG_LINK)
        self.assertTrue(self.d.reconcile())
        self.assertEqual(self.units, [("stop", UNIT.format("1-1.2")), ("restart", UNIT.format("1-1.1"))])
        self.assertFalse(os.path.exists(os.path.join(self.run, "usbhost", "1-1.2.env")))
        self.assertEqual(self.env("1-1.1"), "USBHOST_ARGS=-c 4 -l hw:FPGAmixerLink3 -i 2 -f S32_LE -r 48000 -I 2 "
                                            "-o 2 -F S32_LE -R 48000 -O 2\n")
        self.assertEqual([d["id"] for d in self.report()["devices"]], ["computer", "network", M2])
        self.assertEqual(self.dev(M2)["room"], "ok")
        self.units.clear()
        self.plug(BIG_LINK, target)                                  # back: the M2 keeps the ports
        self.d.reconcile()
        self.assertEqual(self.units, [])
        self.assertEqual(self.dev(BIG)["room"], "none")

    def test_a_new_card_number_restarts_its_bridge(self):
        self.unplug(BIG_LINK)
        self.d.reconcile()
        self.units.clear()
        target = self.fs.realpath(M2_LINK)
        self.unplug(M2_LINK)
        self.fs.links["/sys/class/sound/card6/device"] = target
        self.fs.text["/proc/asound/card6/stream0"] = self.fs.text["/proc/asound/card4/stream0"]
        self.d.reconcile()                                           # one look: it went and came back
        self.assertEqual(self.units, [("restart", UNIT.format("1-1.1"))])
        self.assertIn("-c 6 ", self.env("1-1.1"))

    def test_the_computer_without_a_host(self):
        self.fs.text["/sys/class/udc/fe200000.usb/state"] = "not attached"
        self.d.reconcile()
        c = self.dev("computer")
        self.assertEqual((c["state"], c["inputs"][0]["port"]), ("missing", 5))   # its ports stay its own


class Names(Case):

    def test_read_once_per_device(self):
        self.d.reconcile()
        self.assertEqual([a[0] for a in self.asked], [BIG])          # the M2 has none
        target = self.fs.realpath(BIG_LINK)
        self.unplug(BIG_LINK)
        self.d.reconcile()
        self.plug(BIG_LINK, target)
        self.d.reconcile()
        self.assertEqual(len(self.asked), 1)

    def test_kept_across_a_restart(self):
        self.d.reconcile()
        again = self.make(state=json.loads(json.dumps(self.saved[-1])))
        again.reconcile()
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.dev(BIG)["inputs"][0]["label"], "name39")

    def test_unreadable_names_are_not_asked_for_again(self):
        self.d.strings_for = lambda card, idx: self.asked.append(card.id) or {}
        self.d.reconcile()
        self.d.cards.clear()
        self.d.reconcile()
        self.assertEqual(self.asked, [BIG])
        self.assertEqual(self.dev(BIG)["inputs"][0]["label"], "In 1")


class Ports(Case):

    def test_kept_across_a_restart(self):
        self.d.reconcile()
        st = json.loads(json.dumps(self.saved[-1]))
        self.assertEqual(st["blocks"][BIG], {"segment": "usbhost", "in": [1, 4], "out": [1, 4]})
        again = self.make(state=st, fs=self.fs)
        again.reconcile()
        self.assertEqual(self.dev(BIG)["room"], "short")

    def test_a_block_that_doesnt_start_the_link_isnt_bridged(self):
        seg = P.TODAY[0]
        card = self.d._scan()[1]                                    # the M2
        a = P.Allocation(M2, "usbHost", 2, 2, "usbhost", P.Block(2, 2), P.Block(1, 2))
        self.assertIsNone(devd.bridge_args(card, a, seg))
        a = P.Allocation(M2, "usbHost", 2, 2, "usbhost", P.Block(1, 2), P.Block(1, 2))
        self.assertEqual(devd.bridge_args(card, a, seg)[:4], ["-c", "4", "-l", "hw:FPGAmixerLink3"])
        self.assertIsNone(devd.bridge_args(card, P.Allocation(M2, "usbHost", 2, 2), seg))        # no room
        self.assertIsNone(devd.bridge_args(card, a, P.Segment("pool", P.KINDS, 1, 192)))         # D3: no link yet

    def test_grows_only_when_not_in_use(self):
        fs = FakeFs(text={"/sys/class/udc/x/state": "configured"})
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 100, [48000])], capture=[(2, 1, ("S32_LE",), 100, [48000])])}
        add_card(fs, 0, "1-1.1", serial="A", streams=st)
        add_card(fs, 1, "1-1.2", serial="B", streams=st)
        d = self.make(segments=P.D3, fs=fs)                         # 192 - 8 - 8 = 176 for the two
        d.reconcile()
        rooms = lambda: [(x["id"], x["room"]) for x in self.report()["devices"][2:]]   # noqa: E731
        self.assertEqual(rooms(), [("usb:abcd:0001:A", "ok"), ("usb:abcd:0001:B", "short")])
        self.assertEqual(d.command("in-use usb:abcd:0001:B"), "in use: 1")
        fs.links.pop("/sys/class/sound/card0/device")
        d.reconcile()
        self.assertEqual(rooms(), [("usb:abcd:0001:B", "short")])   # routed: doesn't grow
        d.command("in-use")
        d.reconcile()
        self.assertEqual(rooms(), [("usb:abcd:0001:B", "ok")])


class AnyDevice(Case):

    def fresh(self, **kw):
        fs = FakeFs()
        add_card(fs, 0, "1-1.3", **kw)
        return fs

    def test_a_microphone(self):
        d = self.make(fs=self.fresh(streams={0: stream_text(capture=[(1, 1, ("S16_LE",), 1, [44100])])}))
        d.reconcile()
        dev = self.dev("usb:abcd:0001:S1")
        self.assertEqual((dev["rate"], len(dev["inputs"]), dev["outputs"]), (44100, 1, []))
        self.assertEqual(self.env("1-1.3"), "USBHOST_ARGS=-c 0 -l hw:FPGAmixerLink3 -i 1 -f S16_LE -r 44100 -I 1\n")

    def test_not_supported_is_listed_without_ports_or_a_bridge(self):
        d = self.make(fs=self.fresh(iface_class="ff", streams={0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}))
        d.reconcile()
        dev = self.dev("usb:abcd:0001:S1")
        self.assertEqual((dev["supported"], dev["reason"], "room" in dev), (False, "not USB audio class", False))
        self.assertEqual(self.units, [])
        self.assertNotIn("usb:abcd:0001:S1", d.pool.present)

    def test_a_second_stream_is_listed_without_ports(self):
        d = self.make(fs=self.fresh(streams={0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])]),
                                             1: stream_text(playback=[(3, 1, ("S32_LE",), 2, [48000])])}))
        d.reconcile()
        outs = self.dev("usb:abcd:0001:S1")["outputs"]
        self.assertEqual([(c["stream"], c["port"]) for c in outs], [(0, 1), (0, 2), (1, None), (1, None)])


class Commands(Case):

    def test_forget(self):
        self.d.reconcile()
        self.assertEqual(self.d.command(f"forget {BIG}"), f"forget {BIG}: connected")
        self.unplug(BIG_LINK)
        self.d.reconcile()
        self.assertIn(BIG, self.d.pool.memory)
        self.assertEqual(self.d.command(f"forget {BIG}"), f"forgot {BIG}")
        self.assertNotIn(BIG, self.d.pool.memory)
        self.assertNotIn(BIG, self.d.names)
        self.assertNotIn(BIG, self.saved[-1]["blocks"])

    def test_others(self):
        self.assertEqual(self.d.command(""), "empty")
        self.assertEqual(self.d.command("reboot now"), "unknown: reboot")
        self.assertEqual(self.d.command("forget"), "unknown: forget")
        self.assertEqual(self.d.command("in-use a b"), "in use: 2")
        self.assertEqual(self.d.in_use, {"a", "b"})


class State(unittest.TestCase):

    def test_load(self):
        d = tempfile.mkdtemp(prefix="devd-")
        self.addCleanup(shutil.rmtree, d)
        p = os.path.join(d, "devd.json")
        self.assertEqual(devd.load_state(p), {})
        with open(p, "w") as f:
            f.write("{not json")
        self.assertEqual(devd.load_state(p), {})
        devd.write_json(p, {"version": 2})
        self.assertEqual(devd.load_state(p), {})
        devd.write_json(p, {"version": 1, "blocks": {}})
        self.assertEqual(devd.load_state(p), {"version": 1, "blocks": {}})


@unittest.skipUnless(sys.platform.startswith("linux"), "netlink and the service loop: Linux only")
class TheServiceLoop(unittest.TestCase):
    """The real loop for a few seconds: its sockets, the first report, a
    command answered, the state file. This host's own sound cards (if any)
    are its devices; no unit is started (--no-units)."""

    def test_it_runs(self):
        import socket
        import subprocess
        import time
        d = tempfile.mkdtemp(prefix="devd-")
        self.addCleanup(shutil.rmtree, d)
        proc = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "devd.py"),
                                 "--run", d, "--state", os.path.join(d, "state", "devd.json"), "--no-units"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            report = os.path.join(d, "devices.json")
            for _ in range(50):
                if os.path.exists(report) and os.path.exists(os.path.join(d, "devd.sock")):
                    break
                time.sleep(0.1)
            with open(report) as f:
                ids = [x["id"] for x in json.load(f)["devices"]]
            self.assertEqual(ids[:2], ["computer", "network"])
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.sendto(b"in-use usb:x", os.path.join(d, "devd.sock"))
            s.sendto(b"forget usb:gone", os.path.join(d, "devd.sock"))
            time.sleep(0.5)
            self.assertTrue(os.path.exists(os.path.join(d, "state", "devd.json")))
        finally:
            proc.terminate()
            out = proc.communicate(timeout=5)[0]
        self.assertIn("(not done) systemctl stop fpgamixer-usbhost-bridge@*.service", out)
        self.assertIn("in use: 1", out)
        self.assertIn("forgot usb:gone", out)


if __name__ == "__main__":
    unittest.main()
