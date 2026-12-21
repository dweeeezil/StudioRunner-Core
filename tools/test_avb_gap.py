#!/usr/bin/env python3
"""
Unit tests for avb_gap.py: the pauses, the verdict, and that the table is put
back. No network: runs anywhere.

    python3 -m unittest -v test_avb_gap          (from tools/)
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import avb_gap as G

TABLE = ("audio 96 4 2 500\nnet end0 end0.2 2 3 hardware\n"
         "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 0 x\n"
         "tx 0 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0 1151\nend\n")
SID = bytes.fromhex("0023a40d54940000")


class Gap(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="avbgap-")
        self.addCleanup(shutil.rmtree, self.d)
        p = mock.patch.object(G, "TABLE", os.path.join(self.d, "t"))
        p.start()
        self.addCleanup(p.stop)
        G.write(TABLE)
        self.sending = []           # at each count: (seconds, our stream in the table)
        self.dies_after = 99        # the Mac stops after a pause at least this long
        self.dead = False

    def read(self):
        with open(G.TABLE) as f:
            return f.read()

    def count(self, n):
        on = "\ntx " in self.read()
        if on and self.sending and not self.sending[-1][1] and \
                self.sending[-1][0] >= self.dies_after:
            self.dead = True
        self.sending.append((n, on))
        return [0 if self.dead else 8000] * n

    def main(self, *args, counter=None):
        with mock.patch.object(G, "Counter", return_value=mock.Mock(
                seconds=counter or self.count)) as c, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = G.main([str(a) for a in args])
        self.assertEqual(c.call_args, mock.call(SID))
        self.assertEqual(self.read(), TABLE)
        return rc, out.getvalue()

    def test_survives(self):
        rc, out = self.main()
        self.assertEqual((rc, self.sending), (0, [(3, True), (1, False), (10, True),
                                                  (5, False), (10, True), (30, False),
                                                  (10, True)]))
        self.assertIn("survived every pause", out)

    def test_stops_at_the_first_it_does_not_survive(self):
        self.dies_after = 5
        rc, out = self.main()
        self.assertEqual(len(self.sending), 5)
        self.assertIn("pause of 1 s: 8000; then 8000 x10: the Mac goes on", out)
        self.assertIn("pause of 5 s: 8000 x5; then 0 x10: THE MAC STOPPED", out)

    def test_nothing_changed_without_the_mac(self):
        self.dead = True
        rc, out = self.main()
        self.assertEqual((rc, self.sending), (1, [(3, True)]))

    def test_put_back_after_ctrl_c(self):
        def count(n):
            if "\ntx " not in self.read():
                raise KeyboardInterrupt
            return self.count(n)
        self.assertEqual(self.main(7, counter=count)[0], 1)

    def test_frames(self):
        aaf = b"\x22\xf0\x02\x81\x00\x00" + SID + bytes(40)
        self.assertTrue(G.is_stream(bytes(12) + b"\x81\x00\x60\x02" + aaf, SID))
        self.assertTrue(G.is_stream(bytes(12) + aaf, SID))
        self.assertFalse(G.is_stream(bytes(12) + aaf, bytes(8)))
        self.assertFalse(G.is_stream(bytes(12) + aaf.replace(b"\x02\x81", b"\xfa\x81"), SID))


if __name__ == "__main__":
    unittest.main()
