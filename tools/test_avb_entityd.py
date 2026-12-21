#!/usr/bin/env python3
"""
Unit tests for what avb_entityd does with the AVB engine (step E3): when it
lets it send, and that no change on one side disturbs the other. No sockets,
no ptp4l: runs anywhere.

    python3 -m unittest -v test_avb_entityd          (from tools/)
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

import avb_entityd as E
import avb_net
from test_avb_net import REPO_CONF

SLAVE, MASTER, LISTENING = ({"port_state": s} for s in ("SLAVE", "MASTER", "LISTENING"))


class Sending(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="avbent-")
        self.addCleanup(shutil.rmtree, self.d)
        self.table = os.path.join(self.d, "table")
        for name, value in (("RUNTIME", "runtime"), ("STREAM_TABLE", "table"),
                            ("ALSA_OUT", "alsa"), ("BRIDGE_ENV", "env")):
            p = mock.patch.object(avb_net, name, os.path.join(self.d, value))
            p.start()
            self.addCleanup(p.stop)
        self.popen = mock.patch.object(E.subprocess, "Popen").start()
        self.shape = mock.patch.object(avb_net, "shape_in_hardware",
                                       return_value="hardware").start()
        self.addCleanup(mock.patch.stopall)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.new()
        avb_net.write_stream_files(self.e.cfg)      # as at boot

    def new(self):
        """The daemon without its sockets."""
        e = self.e = E.Daemon.__new__(E.Daemon)
        e.cfg = avb_net.load_config(REPO_CONF)
        e.sending, e.master_polls, e.rx, e.apply_at = False, 0, None, None
        e.model = mock.Mock()
        e.model.current_format = {k: E.M.aaf_format("S32_BE")
                                  for k in (E.M.STREAM_INPUT, E.M.STREAM_OUTPUT)}
        e.decl = mock.Mock()
        e.tx_sid, e.tx_dest = 0x00183E0506480000, bytes.fromhex("91e0f000fe00")

    def lines(self, what):
        with open(self.table) as f:
            return [x for x in f.read().splitlines() if x.startswith(what)]

    def state(self):
        with open(self.table) as f:
            return os.stat(self.table).st_mtime_ns, f.read()

    def bind(self):
        self.e.on_listener({"stream_id": 0x0023A40D54940000, "talker": 0x5DE91E726AF9006F,
                            "dest_mac": bytes.fromhex("91e0f00030a1")})
        self.e.apply()

    def test_nothing_is_sent_before_the_clock_is_right(self):
        self.assertEqual(self.lines("tx"), [])
        for g in (None, LISTENING, {"port_state": "UNCALIBRATED"}, MASTER, MASTER):
            self.e.maybe_send(g)
        self.assertEqual(self.lines("tx"), [])
        self.shape.assert_not_called()                 # nor the shaper touched
        self.e.maybe_send(SLAVE)
        self.assertEqual(len(self.lines("tx 0 00:18:3E:05:06:48:0000")), 1)
        self.assertTrue(self.lines("net")[0].endswith(" hardware"))

    def test_as_master_after_a_while(self):
        for g in (MASTER, MASTER, LISTENING, MASTER, MASTER):   # counted in a row
            self.e.maybe_send(g)
        self.assertEqual(self.lines("tx"), [])
        self.e.maybe_send(MASTER)
        self.assertEqual(len(self.lines("tx")), 1)

    def test_without_the_chips_shaper(self):
        self.shape.return_value = "software"
        self.e.maybe_send(SLAVE)
        self.assertEqual(len(self.lines("tx")), 1)
        self.assertTrue(self.lines("net")[0].endswith(" software"))

    def test_nothing_takes_the_stream_away_again(self):
        self.e.maybe_send(SLAVE)
        tx = self.lines("tx")
        for g in (None, LISTENING, MASTER, SLAVE):
            self.e.maybe_send(g)
        self.assertEqual(self.shape.call_count, 1)
        self.bind()
        self.assertEqual(self.lines("tx"), tx)
        self.assertEqual(self.lines("rx"), [
            "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 0 device 5de91e726af9006f"])
        self.e.on_listener(None)
        self.e.apply()
        self.assertEqual(self.lines("tx"), tx)
        self.assertNotIn("00:23:A4", self.lines("rx")[0])

    def test_format_and_transit_time(self):
        self.e.maybe_send(SLAVE)
        self.e.on_format(E.M.STREAM_OUTPUT, "S32_BE")
        self.e.on_transit(150683)
        self.e.apply()
        self.assertEqual(self.lines("tx"),
                         ["tx 0 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0 1151"])

    def test_a_restart_of_this_program_changes_nothing(self):
        self.e.maybe_send(SLAVE)
        self.bind()
        before = self.state()
        self.new()
        avb_net.write_runtime(rx={}, path=avb_net.RUNTIME)      # as run() does
        self.e.maybe_send(SLAVE)
        self.assertEqual(self.state(), before)
        self.assertTrue(self.e.sending)

    def test_no_service_is_restarted(self):
        self.e.maybe_send(SLAVE)
        self.bind()
        for call in self.popen.call_args_list:      # only the old one, if it runs
            self.assertEqual(call.args[0], ["systemctl", "try-restart",
                                            "fpgamixer-avb-bridge.service"])


if __name__ == "__main__":
    unittest.main()
