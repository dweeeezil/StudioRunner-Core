"""Tests of avb_load's pacing: python -m unittest test_avb_load (in tools/)."""
import unittest

from avb_load import PAYLOAD, Pacer


def count(p, start, seconds, step=1e-5, refresh=True):
    n, groups = 0, []
    for i in range(int(seconds / step)):
        now = start + i * step
        if refresh:
            p.heard = now
        k = p.due(now)
        if k:
            groups.append((now, k))
        n += k
    return n, groups


class PacerTest(unittest.TestCase):
    def test_packet_size(self):
        # Ethernet 14 + IP 20 + UDP 8 = Ethernet 14 + VLAN 4 + AVTP 24 less ...
        self.assertEqual(14 + 20 + 8 + len(PAYLOAD), 14 + 4 + 24 + 6 * 8 * 4)

    def test_quiet_until_told(self):
        self.assertEqual(count(Pacer(), 1.0, 0.1)[0], 0)

    def test_rate_and_spacing(self):
        p = Pacer()
        self.assertTrue(p.command("send 8000 1", 1.0))
        n, g = count(p, 1.0, 0.5)
        self.assertAlmostEqual(n, 4000, delta=3)
        gaps = [b[0] - a[0] for a, b in zip(g, g[1:])]
        self.assertLess(max(gaps), 150e-6)

    def test_bunched(self):
        p = Pacer()
        p.command("send 64000 8", 1.0)
        n, g = count(p, 1.0, 0.1)
        self.assertAlmostEqual(n, 6400, delta=16)
        self.assertEqual({k for _, k in g}, {8})

    def test_stops_unheard(self):
        p = Pacer()
        p.command("send 8000 1", 1.0)
        n, g = count(p, 1.0, 3.0, step=5e-5, refresh=False)
        self.assertLessEqual(g[-1][0], 2.001)
        self.assertAlmostEqual(n, 8000, delta=10)

    def test_repeat_doesnt_restart(self):
        p = Pacer()
        p.command("send 1000 1", 1.0)
        self.assertEqual(p.due(1.0), 1)
        p.command("send 1000 1", 1.0001)        # the board repeats itself
        self.assertEqual(p.due(1.0002), 0)

    def test_no_burst_after_a_pause(self):
        p = Pacer()
        p.command("send 8000 1", 1.0)
        p.heard = 1.5
        p.due(1.5)
        self.assertLessEqual(sum(p.due(1.5 + i * 1e-6) for i in range(100)), 2)

    def test_limits_and_stop(self):
        p = Pacer()
        self.assertTrue(p.command("send 9999999 999", 1.0))
        self.assertEqual((p.rate, p.bunch), (100_000, 64))
        self.assertTrue(p.command("nonsense", 1.0))
        self.assertFalse(p.command("stop", 1.0))


if __name__ == "__main__":
    unittest.main()
