#!/usr/bin/env python3
"""Tests for devd_pool (D1, discovery proposal sec. 13.1, 13.4): the rules,
against today's three fixed segments and against D3's 192-port pool, then a
long random plug / unplug run that checks they always hold.

    python -m unittest test_devd_pool
"""

import os
import random
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devd_pool as P                                # noqa: E402

M2, BIG, MIC, DAC = "usb:m2", "usb:big", "usb:mic", "usb:dac"


def blocks(a):
    return (a.segment, a.inp.as_list(), a.out.as_list())


class TodaysPool(unittest.TestCase):
    """tc1: ports 1-4 the USB host link (one interface), 5-12 the computer,
    13-20 the network."""

    def setUp(self):
        self.p = P.Pool(P.TODAY)

    def test_the_segments_are_tc1s_port_map(self):
        ports = [s for seg in P.TODAY for s in seg.ports()]
        self.assertEqual(ports, list(range(1, 21)))
        self.assertEqual([(s.name, s.first, s.count) for s in P.TODAY],
                         [("usbhost", 1, 4), ("computer", 5, 8), ("network", 13, 8)])

    def test_d3_is_the_tops_pool(self):
        """D3's one segment is every port of the pool: fpgamixer_top's P."""
        top = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "rtl",
                                "fpgamixer_top.sv")).read()
        n = int(re.search(r"localparam int P\s*=\s*(\d+);", top)[1])
        self.assertEqual([(s.first, s.count, s.link) for s in P.D3], [(1, n, "")])

    def test_the_fixed_devices(self):
        self.assertEqual(blocks(self.p.arrive("computer", "usbDevice", 8, 8)), ("computer", [5, 8], [5, 8]))
        self.assertEqual(blocks(self.p.arrive("network", "avb", 8, 8)), ("network", [13, 8], [13, 8]))

    def test_one_interface_and_the_next_gets_no_room(self):
        self.assertEqual(blocks(self.p.arrive(M2, "usbHost", 2, 2)), ("usbhost", [1, 2], [1, 2]))
        big = self.p.arrive(BIG, "usbHost", 20, 20)
        self.assertEqual((big.segment, big.total, big.short), (None, 0, True))
        self.assertEqual(blocks(self.p.present[M2]), ("usbhost", [1, 2], [1, 2]))   # untouched

    def test_when_the_first_leaves_the_second_gets_4(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.p.arrive(BIG, "usbHost", 20, 20)
        self.p.leave(M2)
        self.assertEqual(self.p.grow(), [BIG])
        self.assertEqual(blocks(self.p.present[BIG]), ("usbhost", [1, 4], [1, 4]))
        self.assertNotIn("in", self.p.memory[M2])             # its hold was taken
        m2 = self.p.arrive(M2, "usbHost", 2, 2)
        self.assertEqual((m2.segment, m2.total), (None, 0))   # back, but no room

    def test_an_interface_bigger_than_the_slot_gets_what_fits(self):
        big = self.p.arrive(BIG, "usbHost", 20, 20)
        self.assertEqual((blocks(big), big.short), (("usbhost", [1, 4], [1, 4]), True))
        self.assertEqual((big.port("in", 3), big.port("in", 4), big.port("out", 0)), (4, None, 1))

    def test_capture_only(self):
        mic = self.p.arrive(MIC, "usbHost", 1, 0)
        self.assertEqual(blocks(mic), ("usbhost", [1, 1], [0, 0]))
        self.assertFalse(mic.short)
        self.assertIsNone(mic.port("out", 0))

    def test_sticky_across_a_replug(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.p.leave(M2)
        self.assertEqual(blocks(self.p.arrive(M2, "usbHost", 2, 2)), ("usbhost", [1, 2], [1, 2]))

    def test_an_interface_doesnt_get_the_computers_ports(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.assertEqual(self.p.arrive(BIG, "usbHost", 20, 20).segment, None)
        self.assertEqual(self.p.arrive("computer", "usbDevice", 8, 8).segment, "computer")

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            self.p.arrive("x", "pci", 2, 2)
        self.p.arrive(M2, "usbHost", 2, 2)
        self.assertIs(self.p.arrive(M2, "usbHost", 4, 4), self.p.present[M2])    # already there


class D3Pool(unittest.TestCase):
    """One segment of 192 each way, every kind."""

    def setUp(self):
        self.p = P.Pool(P.D3)

    def test_everything_at_once_in_arrival_order(self):
        got = [blocks(self.p.arrive(i, k, n_in, n_out)) for i, k, n_in, n_out in
               ((M2, "usbHost", 2, 2), (BIG, "usbHost", 20, 20), ("computer", "usbDevice", 16, 8),
                ("network", "avb", 64, 64))]
        self.assertEqual(got, [("pool", [1, 2], [1, 2]), ("pool", [3, 20], [3, 20]),
                               ("pool", [23, 16], [23, 8]), ("pool", [39, 64], [31, 64])])

    def test_a_newcomer_leaves_a_missing_devices_block_alone_while_it_can(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.p.arrive(BIG, "usbHost", 20, 20)
        self.p.leave(M2)
        self.assertEqual(blocks(self.p.arrive(DAC, "usbHost", 0, 2)), ("pool", [0, 0], [23, 2]))
        self.assertEqual(blocks(self.p.arrive(M2, "usbHost", 2, 2)), ("pool", [1, 2], [1, 2]))

    def test_when_room_runs_out_a_hold_is_taken(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.p.arrive("fill", "avb", 190, 190)
        self.p.leave(M2)
        self.assertEqual(blocks(self.p.arrive(DAC, "usbHost", 2, 2)), ("pool", [1, 2], [1, 2]))
        m2 = self.p.arrive(M2, "usbHost", 2, 2)
        self.assertEqual((m2.total, m2.segment), (0, "pool"))     # full: listed, no ports
        self.assertEqual(self.p.memory[M2], {"segment": "pool"})       # nothing left to hold

    def test_full_gives_the_longest_free_run(self):
        self.p.arrive("a", "avb", 100, 0)
        self.p.arrive("b", "avb", 3, 0)
        self.p.arrive("c", "avb", 80, 0)
        self.p.leave("b")                                         # a gap of 3 at 101, 9 free at 184
        self.assertEqual(blocks(self.p.arrive("d", "avb", 12, 0))[1], [184, 9])
        self.assertEqual(blocks(self.p.arrive("e", "avb", 12, 0))[1], [101, 3])

    def test_grows_only_when_idle(self):
        self.p.arrive("fill", "avb", 188, 188)
        big = self.p.arrive(BIG, "usbHost", 20, 20)
        self.assertEqual(big.total, 8)
        self.assertEqual(self.p.grow(), [])                              # no room freed: nothing to gain
        self.p.leave("fill")
        self.assertEqual(self.p.grow(in_use=lambda i: True), [])         # routed: stays
        self.assertEqual(self.p.present[BIG].total, 8)
        self.assertEqual(self.p.grow(in_use=lambda i: False), [BIG])     # idle: grows
        self.assertFalse(self.p.present[BIG].short)

    def test_a_device_with_no_ports_grows_even_if_routed(self):
        self.p.arrive("fill", "avb", 192, 192)
        big = self.p.arrive(BIG, "usbHost", 20, 20)
        self.assertEqual(big.total, 0)
        self.p.leave("fill")
        self.assertEqual(self.p.grow(in_use=lambda i: True), [BIG])     # nothing playing to drop out

    def test_growing_goes_in_arrival_order(self):
        self.p.arrive("fill", "avb", 192, 192)
        self.p.arrive("first", "usbHost", 150, 0)
        self.p.arrive("second", "usbHost", 150, 0)
        self.p.leave("fill")
        self.assertEqual(self.p.grow(), ["first", "second"])
        self.assertEqual((self.p.present["first"].inp.n, self.p.present["second"].inp.n), (150, 42))
        self.assertEqual(list(self.p.present), ["first", "second"])

    def test_sticky_even_when_lower_ports_are_free(self):
        p = P.Pool(P.D3, {BIG: {"segment": "pool", "in": [100, 20], "out": [150, 20]}})
        self.assertEqual(blocks(p.arrive(BIG, "usbHost", 20, 20)), ("pool", [100, 20], [150, 20]))

    def test_growing_can_extend_into_its_own_ports(self):
        self.p.arrive("a", "avb", 180, 180)
        self.p.arrive("b", "avb", 4, 4)
        big = self.p.arrive(BIG, "usbHost", 20, 20)
        self.assertEqual(blocks(big), ("pool", [185, 8], [185, 8]))
        self.p.leave("b")
        self.assertEqual(self.p.grow(), [BIG])
        self.assertEqual(blocks(self.p.present[BIG]), ("pool", [181, 12], [181, 12]))

    def test_memory_survives_a_restart(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        self.p.arrive(BIG, "usbHost", 20, 20)
        again = P.Pool(P.D3, self.p.state())
        self.assertEqual(blocks(again.arrive(BIG, "usbHost", 20, 20)), ("pool", [3, 20], [3, 20]))

    def test_forget(self):
        self.p.arrive(M2, "usbHost", 2, 2)
        with self.assertRaises(ValueError):
            self.p.forget(M2)
        self.p.leave(M2)
        self.p.forget(M2)
        self.assertNotIn(M2, self.p.memory)
        self.p.forget("never-seen")                                      # nothing to drop


class TheRulesAlwaysHold(unittest.TestCase):
    """Random plugging, unplugging and growing, on both pools."""

    def run_pool(self, segments, seed, steps=600):
        rnd = random.Random(seed)
        p = P.Pool(segments)
        devices = [(f"dev{i}", rnd.choice(("usbHost", "usbHost", "usbHost", "usbDevice", "avb")),
                    rnd.choice((0, 1, 2, 4, 8, 20, 64)), rnd.choice((0, 1, 2, 4, 8, 20, 64)))
                   for i in range(14)]
        routed = set()
        for step in range(steps):
            before = {i: blocks(a) for i, a in p.present.items()}
            action = rnd.random()
            if action < 0.45:
                i, k, n_in, n_out = rnd.choice(devices)
                p.arrive(i, k, n_in, n_out)
                changed = set()
            elif action < 0.8 and p.present:
                i = rnd.choice(list(p.present))
                p.leave(i)
                routed.discard(i)
                changed = set()
            else:
                routed = {i for i in p.present if rnd.random() < 0.5}
                changed = set(p.grow(in_use=lambda i: i in routed))
                for i in changed:
                    self.assertTrue(i not in routed or before[i][1][1] + before[i][2][1] == 0, (seed, step))
            for i, b in before.items():                                   # rule 6
                if i in p.present and i not in changed:
                    self.assertEqual(blocks(p.present[i]), b, (seed, step, i))
            self.check(p, seed, step)

    def check(self, p, seed, step):
        for seg in p.segments:
            here = [a for a in p.present.values() if a.segment == seg.name]
            if seg.max_devices is not None:
                self.assertLessEqual(len(here), seg.max_devices, (seed, step))
            for direction in ("in", "out"):
                used = []
                for a in here:
                    b = a.inp if direction == "in" else a.out
                    self.assertLessEqual(b.n, a.want_in if direction == "in" else a.want_out)
                    if b.n:
                        self.assertIn(b.start, seg.ports())
                        self.assertIn(b.start + b.n - 1, seg.ports())
                    used += list(b.ports())
                self.assertEqual(len(used), len(set(used)), (seed, step, seg.name, direction))
        for a in p.present.values():
            if a.segment is not None:
                self.assertIn(a.kind, p.segment(a.segment).kinds)
            else:
                self.assertEqual(a.total, 0)

    def test_today(self):
        for seed in range(6):
            self.run_pool(P.TODAY, seed)

    def test_d3(self):
        for seed in range(6):
            self.run_pool(P.D3, seed)


if __name__ == "__main__":
    unittest.main()
