#!/usr/bin/env python3
"""
Tests for osc_mixer_server.py through its sockets: the real server runs as a
subprocess (simulated backends, a temporary state file) and the tests talk
OSC to it, as a controller would. Standard library only; runs on Windows too.

    python3 -m unittest -v test_osc_mixer_server        (from tools/)

The fuller protocol suite against a running server or the board is
osc_mixer_test.py; these tests pin down server behaviour precisely and are
the ones mutation-tested.
"""

import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from mixer_params import float32
from osc_codec import (Len32Framer, TCPLink, UDPLink, encode_bundle, encode_message,
                       osc_string)

HERE = os.path.dirname(os.path.abspath(__file__))
SIM_MAX_DB = 20.0 * math.log10(((1 << 17) - 1) / (1 << 16))   # the simulator's Q2.16 ceiling
XP = "/mixer/set/inputMatrix/{}_{}/level"


def ep(port, out=False):
    """D1: the endpoint of one of the simulator's default devices' channels,
    named by the I/O port it had before D3 (1-4 the USB host interface,
    sim:interface; 5-12 the computer; 13-20 sim:mac, the AVB device
    connected both ways as macOS connects the Mac), as an input (or an
    output, out). Numbered in the order the server first sees them (the
    computer, sim:mac, then the interface), each device's inputs then its
    outputs: the same on D3's pool, where the ports are 1-8 the computer,
    9-16 sim:mac, 17-20 the interface (d3_port). Checked against the
    config by Devices.test_the_default_devices_and_their_endpoints."""
    if port <= 4:
        return 33 + (port - 1) + (4 if out else 0)
    if port <= 12:
        return 1 + (port - 5) + (8 if out else 0)
    return 17 + (port - 13) + (8 if out else 0)


def d3_port(port):
    """The port that channel (named as ep names it) has on D3's pool."""
    return port + 16 if port <= 4 else port - 4


def sim_table(plugged=("sim:interface",), alias=None):
    """The stored device table of a server that has seen the simulator's
    sim:mac and `plugged` devices (for a STATE), aliases {id: text} given."""
    from mixer_devices import DeviceTable, SimDevices
    t = DeviceTable(log=lambda m: None)
    t.update(SimDevices(("sim:mac",) + tuple(plugged)).report())
    for ident, text in (alias or {}).items():
        t.alias(ident, text)
    return t.stored()


def free_port(kind):
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerCase(unittest.TestCase):
    """Starts one server per test. Subclasses set SERVER_ARGS."""

    SERVER_ARGS = []
    FRAMING = "len32"
    STATE = None        # a state tree to start from (written as the state file)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="oscsrv-")
        if self.STATE is not None:
            with open(os.path.join(self.dir, "state.json"), "w") as f:
                json.dump(self.STATE, f)
        self.tcp_port = free_port(socket.SOCK_STREAM)
        self.udp_port = free_port(socket.SOCK_DGRAM)
        self.log_path = os.path.join(self.dir, "server.log")
        self.log_file = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "osc_mixer_server.py"),
             "--host", "127.0.0.1", "--tcp-port", str(self.tcp_port),
             "--udp-port", str(self.udp_port), "--matrix-size", "4",
             "--state-file", os.path.join(self.dir, "state.json")] + self.SERVER_ARGS,
            cwd=HERE, env=dict(os.environ, PYTHONUNBUFFERED="1"),
            stdout=self.log_file, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.tcp_port), timeout=0.2).close()
                break
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    self.fail(f"server did not start:\n{self.log()}")
                time.sleep(0.05)
        self.links = []

    def tearDown(self):
        for link in self.links:
            link.close()
        self.proc.kill()
        self.proc.wait(timeout=10)
        self.log_file.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def log(self):
        with open(self.log_path, "rb") as f:
            return f.read().decode(errors="replace")

    def tcp(self, framing=None):
        link = TCPLink("127.0.0.1", self.tcp_port, timeout=2.0,
                       framing=framing or self.FRAMING).connect()
        self.links.append(link)
        return link

    def udp(self):
        link = UDPLink("127.0.0.1", self.udp_port)
        self.links.append(link)
        return link

    def roundtrip(self, link, address, value):
        """Set, and return the echo's value (the echo must be for `address`)."""
        link.send_message(address, [value])
        reply = link.read_message()
        self.assertEqual(reply.address, address)
        return reply.args[0]

    def get(self, link, tail):
        link.send_message(f"/mixer/get/{tail}")
        return link.read_message().args[0]


class Len32Framing(ServerCase):
    def test_echo_is_framed(self):
        c = self.tcp()
        c.send_message(XP.format(0, 1), [-6.0])
        c.sock.settimeout(2)
        data = c.sock.recv(4096)
        expected = encode_message(XP.format(0, 1), [-6.0])
        self.assertEqual(data, Len32Framer.frame(expected))

    def test_bundle_runs_in_order(self):
        c = self.tcp()
        c.send_packet(encode_bundle([encode_message(XP.format(0, 1), [-3.0]),
                                     encode_message(XP.format(0, 1), [-4.0]),
                                     encode_message(XP.format(1, 0), [-5.0])]))
        got = [(m.address, m.args[0]) for m in (c.read_message() for _ in range(3))]
        self.assertEqual(got, [(XP.format(0, 1), -3.0), (XP.format(0, 1), -4.0),
                               (XP.format(1, 0), -5.0)])

    def test_truncated_packet_is_dropped_and_the_stream_stays_in_step(self):
        c = self.tcp()
        c.send_packet(osc_string(XP.format(0, 1)) + osc_string(",f") + b"\0\0")
        self.assertEqual(self.roundtrip(c, XP.format(0, 1), -8.25), -8.25)
        self.assertIn("truncated", self.log())

    def test_bad_type_tag_drops_only_that_packet(self):
        c = self.tcp()
        bad = osc_string(XP.format(0, 1)) + osc_string(",z") + b"\0\0\0\0"
        c.send_raw(Len32Framer.frame(bad) + Len32Framer.frame(encode_message(XP.format(1, 1), [-2.0])))
        reply = c.read_message()
        self.assertEqual((reply.address, reply.args), (XP.format(1, 1), [-2.0]))

    def test_bad_message_in_a_bundle_drops_the_whole_bundle(self):
        c = self.tcp()
        bad = osc_string(XP.format(0, 1)) + osc_string(",z") + b"\0\0\0\0"
        c.send_packet(encode_bundle([encode_message(XP.format(2, 3), [-1.0]), bad]))
        self.assertEqual(self.roundtrip(c, XP.format(3, 3), -2.0), -2.0)   # first reply: no -1.0 echo
        self.assertEqual(self.get(c, "inputMatrix/2_3/level"), -90.0)     # still the seeded "off"

    def test_impossible_size_closes_the_connection_only(self):
        c = self.tcp()
        c.send_raw(struct.pack(">I", 0x7FFFFFFF) + b"abcd")
        c.sock.settimeout(2)
        self.assertEqual(c.sock.recv(100), b"")             # the server closed it
        self.assertIn("stream position lost", self.log())
        self.assertEqual(self.roundtrip(self.tcp(), XP.format(0, 1), -7.0), -7.0)

    def test_unframed_bytes_are_not_a_valid_stream(self):
        """An old unframed controller on a len32 port: its first 4 bytes ('/mix')
        read as a ~800 MB size, so the connection is closed, not misparsed."""
        c = self.tcp(framing="none")
        c.send_message(XP.format(0, 1), [-6.0])
        c.sock.settimeout(2)
        self.assertEqual(c.sock.recv(100), b"")


class UnframedFraming(ServerCase):
    SERVER_ARGS = ["--tcp-framing", "none"]
    FRAMING = "none"

    def test_messages_back_to_back(self):
        c = self.tcp()
        c.send_raw(encode_message(XP.format(0, 1), [-1.0]) + encode_message(XP.format(0, 1), [-2.0]))
        self.assertEqual([c.read_message().args[0] for _ in range(2)], [-1.0, -2.0])

    def test_echo_is_not_framed(self):
        c = self.tcp()
        c.send_message(XP.format(0, 1), [-6.0])
        c.sock.settimeout(2)
        self.assertEqual(c.sock.recv(4096), encode_message(XP.format(0, 1), [-6.0]))

    def test_messages_before_a_malformed_one_still_run(self):
        c = self.tcp()
        bad = osc_string(XP.format(0, 1)) + osc_string(",z") + b"\0\0\0\0"
        c.send_raw(encode_message(XP.format(1, 2), [-9.0]) + bad)
        reply = c.read_message()
        self.assertEqual((reply.address, reply.args), (XP.format(1, 2), [-9.0]))
        self.assertEqual(self.roundtrip(c, XP.format(0, 1), -3.0), -3.0)   # recovered

    def test_framing_is_logged(self):
        self.assertIn("TCP framing: none", self.log())

    def test_config_reply_unframed(self):
        """The reply is one long OSC string (here ~600 bytes over 4 x 4; a
        20 x 20 board is larger); an unframed reader must wait for its NUL."""
        c = self.tcp()
        c.send_message("/mixer/get/system/config")
        text = c.read_message().args[0]
        self.assertGreater(len(text), 500)
        self.assertEqual(json.loads(text)["schemaVersion"], 1)


class Udp(ServerCase):
    def test_bundle_in_one_datagram(self):
        watcher = self.tcp()
        self.get(watcher, "inputMatrix/0_0/level")          # the server has this client now
        self.udp().send_raw(encode_bundle([encode_message(XP.format(1, 2), [-11.0]),
                                           encode_message(XP.format(2, 1), [-12.0])]))
        got = [(m.address, m.args[0]) for m in (watcher.read_message() for _ in range(2))]
        self.assertEqual(got, [(XP.format(1, 2), -11.0), (XP.format(2, 1), -12.0)])

    def test_two_messages_in_one_datagram_are_dropped(self):
        watcher = self.tcp()
        self.get(watcher, "inputMatrix/0_0/level")
        self.udp().send_raw(encode_message(XP.format(1, 2), [-11.0]) + encode_message(XP.format(2, 1), [-12.0]))
        with self.assertRaises(TimeoutError):
            watcher.read_message(timeout=0.5)
        self.assertIn("after the message", self.log())


def silent(test, link, wait=0.4):
    """Assert nothing arrives on `link` for `wait` seconds."""
    try:
        msg = link.read_message(timeout=wait)
    except TimeoutError:
        return
    test.fail(f"expected silence, got {msg}")


class Names(ServerCase):
    """The /mixer/ alias and the name rules (F2, F9; standard: "Mixer name
    and the /mixer/ alias", "The system zone")."""

    SERVER_ARGS = ["--mixer-name", "FOH"]
    NAME = "/FOH/set/system/deviceName"

    def synced(self):
        """A connection the server certainly has (one round trip done)."""
        c = self.tcp()
        self.get(c, "system/deviceName")
        return c

    def test_alias_and_name_both_answer_replies_use_the_name(self):
        c = self.tcp()
        for root in ("mixer", "FOH"):
            c.send_message(f"/{root}/set/inputMatrix/0_1/level", [-6.0])
            self.assertEqual(c.read_message().address, "/FOH/set/inputMatrix/0_1/level", root)
            c.send_message(f"/{root}/get/system/deviceName")
            self.assertEqual(c.read_message().args, ["FOH"], root)

    def test_other_roots_are_ignored(self):
        c = self.tcp()
        for address in ("/other/set/inputMatrix/0_1/level", "/FO/set/inputMatrix/0_1/level",
                        "/mixerX/set/inputMatrix/0_1/level", "mixer/set/inputMatrix/0_1/level",
                        "/mixer"):
            c.send_message(address, [-6.0])
        silent(self, c)

    def test_alias_over_udp(self):
        c = self.synced()
        self.udp().send_message("/mixer/set/inputMatrix/1_2/level", [-4.0])
        m = c.read_message()
        self.assertEqual((m.address, m.args), ("/FOH/set/inputMatrix/1_2/level", [-4.0]))

    def test_rename_confirmed_under_old_name_then_new_name_and_alias(self):
        a, b = self.synced(), self.synced()
        a.send_message("/mixer/set/system/deviceName/", ["Stage.L-2_b"])
        for link in (a, b):
            m = link.read_message()
            self.assertEqual((m.address, m.args), (self.NAME, ["Stage.L-2_b"]))
        a.send_message("/FOH/get/system/deviceName")                 # old name: ignored
        silent(self, a)
        for root in ("Stage.L-2_b", "mixer"):
            a.send_message(f"/{root}/get/system/deviceName")
            m = a.read_message()
            self.assertEqual((m.address, m.args), ("/Stage.L-2_b/set/system/deviceName", ["Stage.L-2_b"]))

    def test_63_bytes_is_allowed(self):
        c = self.synced()
        c.send_message(self.NAME, ["n" * 63])
        self.assertEqual(c.read_message().args, ["n" * 63])

    def test_refused_rename_answers_the_sender_only(self):
        a, b = self.synced(), self.synced()
        for bad in ("mixer", "", "two words", "a/b", "n" * 64, "café", -1.0, 3):
            a.send_message(self.NAME, [bad])
            name = a.read_message()
            self.assertEqual((name.address, name.args), (self.NAME, ["FOH"]), repr(bad))
            err = a.read_message()
            self.assertEqual(err.address, "/FOH/error", repr(bad))
            self.assertEqual(err.args[0], "system/deviceName", repr(bad))
            self.assertIsInstance(err.args[1], str)
        silent(self, b)
        self.assertEqual(self.get(a, "system/deviceName"), "FOH")    # unchanged
        self.assertIn("reserved", self.log())
        self.assertIn("can't be empty", self.log())

    def test_refused_rename_over_udp_is_only_logged(self):
        c = self.synced()
        self.udp().send_message(self.NAME, ["two words"])
        silent(self, c)
        self.assertEqual(self.get(c, "system/deviceName"), "FOH")
        self.assertIn("refused system/deviceName", self.log())

    def test_rename_survives_a_restart(self):
        c = self.synced()
        c.send_message(self.NAME, ["Monitor"])
        c.read_message()
        time.sleep(0.6)                      # past the batched save
        with open(os.path.join(self.dir, "state.json")) as f:
            self.assertEqual(json.load(f)["system"]["deviceName"], "Monitor")


class ErrorsAndValues(ServerCase):
    """Error reply (F8, amendment G) and value rules (F9, D37) on a 4 x 4
    simulated matrix: inputMatrix with level only, plus system settings."""

    def expect_error(self, link, path):
        m = link.read_message()
        self.assertEqual(m.address, "/mixer/error", m)
        self.assertEqual(m.args[0], path)
        self.assertEqual(len(m.args), 2)
        self.assertIsInstance(m.args[1], str)
        return m.args[1]

    def test_unknown_paths_refused_for_set_and_get(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "system/deviceName")
        for tail, path in [("auxChannel/0/level", "auxChannel/0/level"),         # zone not advertised
                           ("inputChannel/4/level", "inputChannel/4/level"),     # channel out of range
                           ("inputMatrix/4_0/level", "inputMatrix/4_0/level"),   # out of range
                           ("busMatrix/0_4/level", "busMatrix/0_4/level"),
                           ("inputMatrix/0_0/delay/", "inputMatrix/0_0/delay"),  # module not there
                           ("inputMatrix/0_0", "inputMatrix/0_0"),
                           ("system/location", "system/location"),
                           ("test", "test")]:
            a.send_message(f"/mixer/set/{tail}", [-6.0])
            self.expect_error(a, path)
            a.send_message(f"/mixer/get/{tail}")              # no more 0.0 for a missing path
            self.expect_error(a, path)
        silent(self, b)                                        # nothing was broadcast

    def test_wrong_kind_and_missing_value(self):
        c = self.tcp()
        c.send_message(XP.format(0, 1), ["-6"])
        self.assertIn("string", self.expect_error(c, "inputMatrix/0_1/level"))
        c.send_message(XP.format(0, 1), [b"\x01\x02"])
        self.expect_error(c, "inputMatrix/0_1/level")
        c.send_message(XP.format(0, 1))
        self.assertIn("needs a value", self.expect_error(c, "inputMatrix/0_1/level"))
        self.assertEqual(self.get(c, "inputMatrix/0_1/level"), -90.0)   # untouched

    def test_read_only_and_enum(self):
        c = self.tcp()
        self.assertEqual(self.get(c, "system/sampleRate"), 48000.0)
        c.send_message("/mixer/set/system/sampleRate", [48000.0])
        self.assertIn("read-only", self.expect_error(c, "system/sampleRate"))

    def test_clamping_is_not_an_error_and_the_echo_carries_the_applied_value(self):
        c = self.tcp()
        for sent, applied in ((-120.0, -90.0), (50.0, float32(SIM_MAX_DB)), (float("nan"), -90.0),
                              (float("inf"), float32(SIM_MAX_DB)), (-3, -3.0), (True, 1.0)):
            self.assertEqual(self.roundtrip(c, XP.format(1, 2), sent), applied, sent)
        self.assertEqual(self.get(c, "inputMatrix/1_2/level"), 1.0)

    def test_canonical_path_in_echo_get_and_state(self):
        c = self.tcp()
        c.send_message("/mixer/set/inputMatrix/01_002/level/", [-7.0])
        m = c.read_message()
        self.assertEqual((m.address, m.args), (XP.format(1, 2), [-7.0]))
        c.send_message("/mixer/get/inputMatrix/1_2/level/")
        self.assertEqual(c.read_message().address, XP.format(1, 2))
        time.sleep(0.6)
        with open(os.path.join(self.dir, "state.json")) as f:
            matrix = json.load(f)["inputMatrix"]
        self.assertEqual(matrix["1_2"], {"level": -7.0})
        self.assertNotIn("01_002", matrix)

    def test_fresh_start_has_the_reset_routing(self):
        c = self.tcp()
        self.assertEqual([self.get(c, f"inputMatrix/{i}_{o}/level") for i, o in ((0, 0), (3, 3), (0, 1), (3, 2))],
                         [0.0, 0.0, -90.0, -90.0])
        # Phase 12 (L7): bus matrix identity, every channel level at unity
        self.assertEqual([self.get(c, f"busMatrix/{b}_{o}/level") for b, o in ((0, 0), (3, 3), (1, 0), (2, 3))],
                         [0.0, 0.0, -90.0, -90.0])
        for zone in ("inputChannel", "busChannel", "outputChannel"):
            self.assertEqual([self.get(c, f"{zone}/{n}/level") for n in range(4)], [0.0] * 4, zone)

    def test_udp_refusals_are_only_logged(self):
        c = self.tcp()
        self.get(c, "system/deviceName")
        u = self.udp()
        u.send_message("/mixer/set/inputChannel/9/level", [-6.0])
        u.send_message(XP.format(0, 1), ["x"])
        u.send_message("/mixer/set/system/sampleRate", [44100.0])
        silent(self, c)
        log = self.log()
        for path in ("inputChannel/9/level", "inputMatrix/0_1/level", "system/sampleRate"):
            self.assertIn(f"refused {path}", log)

    def test_float32_echo(self):
        c = self.tcp()
        self.assertEqual(self.roundtrip(c, XP.format(2, 2), 2.39), float32(2.39))


class OldStateFile(ServerCase):
    """An old state file keeps loading; the format doesn't change (§4.2)."""

    STATE = {"system": {"deviceName": "mixer"},
             "inputChannel": {"0": {"level": -12.0}},
             "auxChannel": {"0": {"level": -3.0}},
             "inputMatrix": {"0_0": {"level": -99.9, "delay": 2.39},
                             "0_1": {"level": 50.0},
                             "1_0": {"level": "loud"},
                             "1_1": {"level": -6.0}}}

    def state(self):
        time.sleep(0.6)                      # past the batched save
        with open(os.path.join(self.dir, "state.json")) as f:
            return json.load(f)

    def test_values_brought_inside_the_rules_and_unadvertised_ones_kept(self):
        c = self.tcp()
        self.assertEqual(self.get(c, "inputMatrix/0_0/level"), -90.0)            # was -99.9
        self.assertEqual(self.get(c, "inputMatrix/0_1/level"), float32(SIM_MAX_DB))  # was 50
        self.assertEqual(self.get(c, "inputMatrix/1_0/level"), -90.0)            # unusable: reset routing
        self.assertEqual(self.get(c, "inputMatrix/1_1/level"), -6.0)             # kept
        # Phase 12: inputChannel is served now, so a stored level is live
        # (and not reseeded); a zone the mixer doesn't have stays unreachable
        self.assertEqual(self.get(c, "inputChannel/0/level"), -12.0)
        self.assertEqual(self.get(c, "inputChannel/1/level"), 0.0)               # seeded: unity
        c.send_message("/mixer/get/auxChannel/0/level")
        self.assertEqual(c.read_message().address, "/mixer/error")               # unreachable...
        tree = self.state()
        self.assertEqual(tree["auxChannel"], {"0": {"level": -3.0}})             # ...but kept
        self.assertEqual(tree["inputChannel"]["0"], {"level": -12.0})
        self.assertEqual(tree["inputMatrix"]["0_0"]["delay"], 2.39)
        self.assertEqual(tree["inputMatrix"]["0_0"]["level"], -90.0)
        self.assertEqual(tree["inputMatrix"]["1_0"]["level"], -90.0)

    def test_new_values_land_in_the_same_tree(self):
        c = self.tcp()
        self.roundtrip(c, XP.format(3, 2), -20.0)
        self.assertEqual(self.state()["inputMatrix"]["3_2"], {"level": -20.0})


class ConflictingStateFile(ServerCase):
    """A hand-edited file with a value where the tree needs a branch: the
    crosspoint can't be stored, so a set of it is refused, not lost."""

    STATE = {"inputMatrix": {"0_1": -3.0}}

    def test_set_refused_with_a_reason(self):
        c = self.tcp()
        c.send_message(XP.format(0, 1), [-6.0])
        m = c.read_message()
        self.assertEqual((m.address, m.args[0]), ("/mixer/error", "inputMatrix/0_1/level"))
        self.assertIn("can't store", m.args[1])
        self.assertEqual(self.roundtrip(c, XP.format(0, 2), -6.0), -6.0)   # the rest works


class FakeMatrixHW:
    """Records what a MatrixBackend writes; set_db clamps like mixer_hw."""

    def __init__(self):
        self.writes, self.banks = [], []

    def set_db(self, out, inp, db):
        self.writes.append((out, inp, db))
        return max(db, -90.0)

    def set_bank_db(self, levels):
        self.banks.append(dict(levels))
        return {k: max(db, -90.0) for k, db in levels.items()}

    def status(self):
        return "fake"


class FakeGainHW:
    """Records what a GainBackend writes; set_db clamps like mixer_hw."""

    def __init__(self):
        self.writes, self.banks = [], []

    def set_db(self, ch, db):
        self.writes.append((ch, db))
        return max(db, -90.0)

    def set_bank_db(self, levels):
        self.banks.append(dict(levels))
        return {k: max(db, -90.0) for k, db in levels.items()}

    def status(self):
        return "fake"


class InProcess(unittest.TestCase):
    """Backend and server functions called directly (no sockets)."""

    def setUp(self):
        import osc_mixer_server as srv
        from mixer_state import MixerState
        self.srv = srv
        self.state = MixerState("mixer", None, log=lambda m: None)
        srv.log = lambda m: None

    def test_matrix_backend_drives_hw_with_out_and_in_in_that_order(self):
        hw = FakeMatrixHW()
        b = self.srv.MatrixBackend("inputMatrix", hw, 3, 2, max_db=6.0)
        self.assertEqual(b.apply("2_1", "level", -6.0), -6.0)
        self.assertEqual(hw.writes, [(1, 2, -6.0)])                 # out 1, in 2

    def test_seed_pushes_the_whole_bank_with_the_reset_routing(self):
        hw = FakeMatrixHW()
        self.state.set("inputMatrix/1_0/level", -12.0)
        self.srv.MatrixBackend("inputMatrix", hw, 2, 2, max_db=6.0).seed_and_push(self.state)
        self.assertEqual(hw.banks, [{(0, 0): 0.0, (1, 1): 0.0, (1, 0): -90.0, (0, 1): -12.0}])

    def test_seed_identity_from_leaves_the_first_inputs_off_but_keeps_stored(self):
        """Phase 11 H5: the USB host's inputs (0-3 on the board) start off;
        a level the user stored there is still restored."""
        hw = FakeMatrixHW()
        self.state.set("inputMatrix/1_1/level", -6.0)
        self.srv.MatrixBackend("inputMatrix", hw, 3, 3, max_db=6.0,
                               identity_from=2).seed_and_push(self.state)
        bank = hw.banks[0]
        self.assertEqual((bank[(0, 0)], bank[(1, 1)], bank[(2, 2)]), (-90.0, -6.0, 0.0))
        self.assertEqual(self.state.get("inputMatrix/0_0/level"), -90.0)   # seeded into the store

    def test_apply_many_is_one_bank_per_window_with_the_applied_values(self):
        """Phase 14: a recall pushes each window once (one COMMIT), and the
        values it echoes are what the hardware applied."""
        mhw, ghw = FakeMatrixHW(), FakeGainHW()
        m = self.srv.MatrixBackend("inputMatrix", mhw, 3, 2, max_db=6.0)
        got = m.apply_many({("2_1", "level"): -6.0, ("0_0", "level"): -120.0})
        self.assertEqual(mhw.banks, [{(1, 2): -6.0, (0, 0): -120.0}])   # (out, in), one bank
        self.assertEqual(got, {("2_1", "level"): -6.0, ("0_0", "level"): -90.0})
        self.assertEqual(mhw.writes, [])                                 # no per-crosspoint commits
        g = self.srv.GainBackend("busChannel", ghw, 4, max_db=6.0)
        got = g.apply_many({("3", "level"): -2.0, ("1", "level"): -99.0})
        self.assertEqual(ghw.banks, [{3: -2.0, 1: -99.0}])
        self.assertEqual(got, {("3", "level"): -2.0, ("1", "level"): -90.0})
        self.assertEqual(self.srv.MatrixBackend("inputMatrix", None, 2, 2).apply_many(
            {("0_1", "level"): -3.0}), {("0_1", "level"): -3.0})        # simulator: as given

    def test_linked_set_is_one_bank_and_vgroup_never_reaches_the_hardware(self):
        """Phase 14: a set on a grouped channel writes every member in one
        bank (one COMMIT), and the stored/echoed values are the hardware's."""
        srv, hw = self.srv, FakeGainHW()
        sent = []

        class Registry:
            lock = threading.RLock()

            def broadcast(self, packet):
                sent.append(packet)

        b = srv.GainBackend("outputChannel", hw, 4, max_db=6.0)
        old = srv.BACKENDS.copy(), srv.MODEL
        srv.BACKENDS.clear()
        srv.BACKENDS["outputChannel"] = b
        srv.MODEL = srv.build_model(srv.BACKENDS, srv.SYSTEM_SETTINGS)
        try:
            for ch in (0, 2):
                srv.apply_set(f"outputChannel/{ch}/vgroup", 4, self.state, Registry(), None, "test")
            self.assertEqual((hw.writes, hw.banks), ([], []))            # vgroup: no hardware
            srv.apply_set("outputChannel/2/level", -120.0, self.state, Registry(), None, "test")
        finally:
            srv.BACKENDS.clear()
            srv.BACKENDS.update(old[0])
            srv.MODEL = old[1]
        self.assertEqual(hw.writes, [])                                   # no per-channel commits
        self.assertEqual(hw.banks, [{2: -90.0, 0: -90.0}])               # one bank, both members
        self.assertEqual((self.state.get("outputChannel/0/level"),
                          self.state.get("outputChannel/2/level")), (-90.0, -90.0))
        self.assertEqual(len(sent), 4)                                    # 2 vgroup echoes + 2 levels
        self.assertEqual(b.apply_many({("1", "level"): -1.0, ("1", "vgroup"): 3.0}),
                         {("1", "level"): -1.0, ("1", "vgroup"): 3.0})
        self.assertEqual(hw.banks[-1], {1: -1.0})                         # the level only

    def test_identity_from_reaches_the_input_matrix_only(self):
        backends = self.srv.build_backends(False, 6, identity_from=4)
        self.assertEqual(backends["inputMatrix"].identity_from, 4)
        self.assertEqual(backends["busMatrix"].identity_from, 0)
        self.assertEqual(self.srv.build_backends(False, 6, bus_layer=False,
                                                 identity_from=4)["inputMatrix"].identity_from, 4)

    def test_describe(self):
        spec, modules = self.srv.MatrixBackend("inputMatrix", None, 3, 2, max_db=6.0).describe()
        self.assertEqual((spec.kind, spec.rows, spec.cols, spec.modules), ("matrix", 3, 2, ("level",)))
        self.assertEqual((modules["level"].min, modules["level"].max, modules["level"].default),
                         (-90.0, 6.0, -90.0))

    def test_gain_backend_drives_hw_by_channel(self):
        hw = FakeGainHW()
        b = self.srv.GainBackend("busChannel", hw, 4, max_db=6.0)
        self.assertEqual(b.apply("3", "level", -6.0), -6.0)
        self.assertEqual(hw.writes, [(3, -6.0)])

    def test_gain_seed_is_unity_keeps_stored_and_normalises(self):
        hw = FakeGainHW()
        self.state.set("outputChannel/1/level", -12.0)
        self.state.set("outputChannel/2/level", -120.0)           # an older server's -inf
        self.srv.GainBackend("outputChannel", hw, 3, max_db=6.0).seed_and_push(self.state)
        self.assertEqual(hw.banks, [{0: 0.0, 1: -12.0, 2: -90.0}])  # one bank, one commit
        self.assertEqual(self.state.get("outputChannel/0/level"), 0.0)   # seeded into the store
        self.assertEqual(self.state.get("outputChannel/2/level"), -90.0)

    def test_gain_describe_shares_the_level_module(self):
        spec, modules = self.srv.GainBackend("inputChannel", None, 5, max_db=6.0).describe()
        self.assertEqual((spec.kind, spec.count, spec.modules), ("channels", 5, ("level", "vgroup", "name", "color")))
        _mspec, mmodules = self.srv.MatrixBackend("inputMatrix", None, 5, 5, max_db=6.0).describe()
        self.assertEqual(modules["level"], mmodules["level"])     # one module (D77)

    def test_simulated_bus_layer_builds_one_model(self):
        backends = self.srv.build_backends(False, 6)
        self.assertEqual(list(backends), ["inputChannel", "inputMatrix", "busChannel",
                                          "busMatrix", "outputChannel"])
        model = self.srv.build_model(backends, self.srv.SYSTEM_SETTINGS)
        self.assertEqual(set(model.zones), set(backends))
        self.assertEqual(list(self.srv.build_backends(False, 6, bus_layer=False)), ["inputMatrix"])

    def test_hw_ceiling_comes_from_the_window_geometry(self):
        self.assertAlmostEqual(self.srv.q_ceiling_db(18, 16), 6.02053, places=5)   # Q2.16
        self.assertAlmostEqual(self.srv.q_ceiling_db(24, 16), 42.144, places=3)

    def test_apply_set_goes_through_the_backend_and_echoes_its_value(self):
        """The backend may adjust further (e.g. hardware quantisation): the
        stored value and the echo are the backend's."""
        srv = self.srv

        class Quantising(srv.MatrixBackend):
            def apply(self, index, module, value):
                self.seen = (index, module, value)
                return -6.5

        sent = []

        class Registry:
            lock = threading.RLock()

            def broadcast(self, packet):
                sent.append(packet)

        b = Quantising("inputMatrix", None, 2, 2, max_db=6.0)
        old = srv.BACKENDS.copy(), srv.MODEL
        srv.BACKENDS.clear()
        srv.BACKENDS["inputMatrix"] = b
        srv.MODEL = srv.build_model(srv.BACKENDS, srv.SYSTEM_SETTINGS)
        try:
            srv.apply_set("inputMatrix/1_0/level", -6.4, self.state, Registry(), None, "test")
        finally:
            srv.BACKENDS.clear()
            srv.BACKENDS.update(old[0])
            srv.MODEL = old[1]
        self.assertEqual(b.seen, ("1_0", "level", float32(-6.4)))
        self.assertEqual(self.state.get("inputMatrix/1_0/level"), -6.5)
        self.assertEqual(sent, [encode_message("/mixer/set/inputMatrix/1_0/level", [-6.5])])

    def with_model(self, backend):
        srv = self.srv
        old = srv.BACKENDS.copy(), srv.MODEL
        srv.BACKENDS.clear()
        srv.BACKENDS[backend.zone] = backend
        srv.MODEL = srv.build_model(srv.BACKENDS, srv.SYSTEM_SETTINGS)

        def restore():
            srv.BACKENDS.clear()
            srv.BACKENDS.update(old[0])
            srv.MODEL = old[1]
        self.addCleanup(restore)

    def test_snapshot_and_a_concurrent_set_are_never_interleaved(self):
        """F3, deterministic: the snapshot is slowed down after it has read
        the state; a set that arrives meanwhile must wait, so its echo comes
        after the snapshot (which doesn't contain it)."""
        srv = self.srv
        self.with_model(srv.MatrixBackend("inputMatrix", None, 2, 2, max_db=6.0))
        registry = srv.ClientRegistry("len32")
        server_side, client_side = socket.socketpair()
        self.addCleanup(server_side.close)
        self.addCleanup(client_side.close)
        registry.add(server_side)
        build = srv.MODEL.config

        def slow_config(*args, **kwargs):
            body = build(*args, **kwargs)
            time.sleep(0.4)                 # state already read; the reply not yet sent
            return body
        srv.MODEL.config = slow_config
        snap = threading.Thread(target=srv.reply_config, args=(self.state, registry, server_side, "t"))
        snap.start()
        time.sleep(0.1)
        srv.apply_set("inputMatrix/0_1/level", -6.0, self.state, registry, None, "t")
        snap.join()
        link = TCPLink("unused", 0, timeout=2.0)
        link.sock = client_side
        first, second = link.read_message(), link.read_message()
        self.assertEqual(first.address, "/mixer/set/system/config")
        self.assertNotIn("inputMatrix/0_1/level", json.loads(first.args[0])["values"])
        self.assertEqual((second.address, second.args), ("/mixer/set/inputMatrix/0_1/level", [-6.0]))

    def test_echoes_follow_the_store_order(self):
        """Two changes to one parameter from two threads: the last echo is the
        stored value (apply, store and echo are one step under the lock). The
        first change dawdles between its store and its echo, the window in
        which an unlocked second change would store and echo in between."""
        srv = self.srv
        from mixer_state import MixerState

        class SlowStore(MixerState):
            def set(self, tail, value):
                why = super().set(tail, value)
                if value == -1.0:
                    time.sleep(0.3)
                return why
        self.state = SlowStore("mixer", None, log=lambda m: None)
        self.with_model(srv.MatrixBackend("inputMatrix", None, 2, 2, max_db=6.0))
        registry = srv.ClientRegistry("len32")
        server_side, client_side = socket.socketpair()
        self.addCleanup(server_side.close)
        self.addCleanup(client_side.close)
        registry.add(server_side)
        first = threading.Thread(target=srv.apply_set,
                                 args=("inputMatrix/0_1/level", -1.0, self.state, registry, None, "a"))
        first.start()
        time.sleep(0.1)
        srv.apply_set("inputMatrix/0_1/level", -2.0, self.state, registry, None, "b")
        first.join()
        link = TCPLink("unused", 0, timeout=2.0)
        link.sock = client_side
        echoes = [link.read_message().args[0], link.read_message().args[0]]
        self.assertEqual(echoes[-1], self.state.get("inputMatrix/0_1/level"))

    def test_a_stalled_controller_is_dropped_and_closed(self):
        srv = self.srv
        registry = srv.ClientRegistry("len32")
        registry.SEND_TIMEOUT = 0.2
        stalled, peer = socket.socketpair()
        self.addCleanup(stalled.close)
        self.addCleanup(peer.close)
        registry.add(stalled)
        big = encode_message("/mixer/set/x", ["y" * 60000])
        t0 = time.monotonic()
        for _ in range(200):                 # the peer never reads: buffers fill, sendall times out
            registry.broadcast(big)
            if stalled not in registry.clients:
                break
        self.assertNotIn(stalled, registry.clients)
        self.assertLess(time.monotonic() - t0, 10)
        peer.settimeout(2)                   # and its connection is closed: EOF after the backlog
        while True:
            chunk = peer.recv(1 << 16)
            if not chunk:
                break

    def test_sends_from_two_threads_never_interleave(self):
        """A get reply (reader thread) and a broadcast (another thread) to one
        socket: whole packets, one after the other."""
        srv = self.srv
        registry = srv.ClientRegistry("len32")
        written = []

        class SlowSocket:
            def settimeout(self, t):
                pass

            def sendall(self, data):
                half = len(data) // 2
                written.append(data[:half])
                time.sleep(0.2)              # another thread could write here
                written.append(data[half:])
        sock = SlowSocket()
        registry.add(sock)
        a = encode_message("/mixer/set/a", [1.0])
        b = encode_message("/mixer/set/b", [2.0])
        for first, then in ((lambda: registry.send(sock, a), lambda: registry.broadcast(b)),
                            (lambda: registry.broadcast(b), lambda: registry.send(sock, a))):
            written.clear()
            t = threading.Thread(target=first)
            t.start()
            time.sleep(0.05)
            then()
            t.join()
            stream = b"".join(written)
            self.assertIn(stream, (Len32Framer.frame(a) + Len32Framer.frame(b),
                                   Len32Framer.frame(b) + Len32Framer.frame(a)))

    def test_reply_config_carries_the_firmware_and_goes_to_the_requester(self):
        srv = self.srv
        self.with_model(srv.MatrixBackend("inputMatrix", None, 2, 2, max_db=6.0))
        old = srv.FIRMWARE
        srv.FIRMWARE = "abc1234-dirty"
        self.addCleanup(setattr, srv, "FIRMWARE", old)
        registry = srv.ClientRegistry("len32")
        server_side, client_side = socket.socketpair()
        self.addCleanup(server_side.close)
        self.addCleanup(client_side.close)
        srv.reply_config(self.state, registry, server_side, "t")
        link = TCPLink("unused", 0, timeout=2.0)
        link.sock = client_side
        self.assertEqual(json.loads(link.read_message().args[0])["firmware"], "abc1234-dirty")

    def test_firmware_version_sources(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertEqual(self.srv.firmware_version(d), "dev")          # no VERSION, not a checkout
        with open(os.path.join(d, "VERSION"), "w") as f:
            f.write("071aadb-dirty\n")
        self.assertEqual(self.srv.firmware_version(d), "071aadb-dirty")
        in_checkout = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=HERE,
                                     capture_output=True).returncode == 0
        if in_checkout:                       # a copy outside git (e.g. the board) has no git
            self.assertNotEqual(self.srv.firmware_version(HERE), "dev")

    def test_unset_parameter_reads_as_its_default(self):
        from mixer_params import ModuleSpec, Param
        p = Param("inputChannel", "0", "level", ModuleSpec("float", default=-12.0))
        self.assertEqual(self.srv.current_value(p, self.state), -12.0)
        self.state.set("inputChannel/0/level", -3.0)
        self.assertEqual(self.srv.current_value(p, self.state), -3.0)


APP_ZONES = {"inputChannel": "channel", "busChannel": "channel", "outputChannel": "channel",
             "inputMatrix": "matrix", "busMatrix": "matrix", "system": "system"}
APP_TYPES = ("float", "int", "bool", "enum", "string")
# LF8 (2026-10-31): the controller after the Inserts amendment
# (docs/inserts_controller_spec_2026-10-31.md) also takes any zone whose
# object says "kind": "pool", indexed like a channel zone (by slot).


def app_config_problems(d):
    """Everything the app's DeviceConfig (StudioRunnerProtocol/DeviceConfig.swift,
    controller repo, 2026-10-04) would throw on or warn about, ported rule by
    rule, so the reply can be checked without a Mac. Empty = decodes cleanly."""
    problems = []
    kinds = dict(APP_ZONES)
    if isinstance(d.get("zones"), dict):
        for name, z in d["zones"].items():
            if isinstance(z, dict) and z.get("kind") == "pool" and name not in kinds:
                kinds[name] = "channel"

    def is_int(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and float(v).is_integer()

    def is_num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def module(ctx, m):
        if not isinstance(m, dict):
            return problems.append(f"{ctx} is not an object")
        t = m.get("type")
        if t is None:
            problems.append(f"{ctx} has no type")
        elif t not in APP_TYPES:
            problems.append(f"{ctx} has unknown type {t!r}")
        for key in ("min", "max"):
            if key in m and not is_num(m[key]):
                problems.append(f"{ctx}.{key} not numeric")
        if is_num(m.get("min")) and is_num(m.get("max")) and m["min"] > m["max"]:
            problems.append(f"{ctx} min > max")
        if "default" in m:
            numeric_type = t != "string"
            v = m["default"]
            numeric_value = is_num(v) or isinstance(v, bool)
            if isinstance(v, (dict, list)) or v is None or numeric_type != numeric_value:
                problems.append(f"{ctx}.default doesn't match its type")
        if t == "enum" and not m.get("options"):
            problems.append(f"{ctx} is an enum without options")

    def parses(key):
        parts = key.split("/")
        while parts and parts[-1] == "":
            parts.pop()
        if len(parts) < 2 or "" in parts or parts[0] not in kinds:
            return False
        kind = kinds[parts[0]]
        if kind == "system":
            return len(parts) <= 3
        if len(parts) != 3:
            return False
        idx = parts[1].split("_") if kind == "matrix" else [parts[1]]
        return len(idx) == (2 if kind == "matrix" else 1) and all(
            i and len(i) <= 9 and i.isascii() and i.isdigit() for i in idx)

    v = d.get("schemaVersion")
    if not is_int(v) or v < 1 or v > 1:
        problems.append(f"schemaVersion {v!r} (the app supports 1)")
    for key in ("deviceName", "firmware"):
        if key in d and not isinstance(d[key], str):
            problems.append(f"{key} not a string")
    if "sampleRate" in d and not is_int(d["sampleRate"]):
        problems.append("sampleRate not an integer")
    modules = d.get("modules")
    if not isinstance(modules, dict):
        problems.append("modules missing or not an object")
        modules = {}
    for name, m in modules.items():
        module(f"modules.{name}", m)
    zones = d.get("zones")
    if not isinstance(zones, dict):
        problems.append("zones missing or not an object")
        zones = {}
    for name, z in zones.items():
        kind = kinds.get(name)
        if kind in (None, "system"):
            problems.append(f"zone {name!r} ignored")
            continue
        dims = ("count",) if kind == "channel" else ("rows", "cols")
        limit = 1024 if kind == "channel" else 256
        for dim in dims:
            if not (is_int(z.get(dim)) and 0 <= z[dim] <= limit):
                problems.append(f"zones.{name}.{dim} invalid")
        mods = z.get("modules")
        if mods is None:
            problems.append(f"zones.{name} has no modules")
        elif not isinstance(mods, list):
            problems.append(f"zones.{name}.modules not an array")
        else:
            for m in mods:
                if not (isinstance(m, str) and m and "/" not in m):
                    problems.append(f"zones.{name} module name {m!r}")
                elif m not in modules:
                    problems.append(f"zones.{name} lists {m!r} without metadata")
    system = d.get("system", {})
    if not isinstance(system, dict):
        problems.append("system not an object")
        system = {}
    for name, m in system.items():
        module(f"system.{name}", m)
    if isinstance(system.get("deviceName"), dict) and system["deviceName"].get("type") != "string":
        problems.append("system.deviceName must be a string")
    values = d.get("values", {})
    if not isinstance(values, dict):
        problems.append("values not an object")
        values = {}
    for key, value in values.items():
        if not parses(key):
            problems.append(f"values key {key!r} doesn't parse")
        elif isinstance(value, (dict, list)) or value is None:
            problems.append(f"values[{key!r}] not a number, bool or string")
    return problems


# MockProfile.hardwareToday (MockDevice/MockProfile.swift, controller repo),
# as its configJSON writes it: the shape the app was built against.
HARDWARE_TODAY_LEVEL = {"type": "float", "unit": "dB", "min": -90, "max": 6.02, "default": -90,
                        "group": "level", "linked": True}
VGROUP = {"type": "int", "min": 0, "max": 64, "default": 0, "group": "link"}   # Phase 14
NAME = {"type": "string", "default": "", "maxLength": 32}                       # Phase 14
# D1: the patch's options are the simulator's default devices' endpoints, by device
SIM_IN = ([(ep(p), f"Computer (USB) \u00b7 {p - 4}") for p in range(5, 13)]
          + [(ep(p), f"Sim Computer (AVB) \u00b7 Out {p - 12}") for p in range(13, 21)]
          + [(ep(p), f"Sim USB Interface \u00b7 Input {p}") for p in range(1, 5)])
SIM_OUT = ([(ep(p, True), f"Computer (USB) \u00b7 {p - 4}") for p in range(5, 13)]
           + [(ep(p, True), f"Sim Computer (AVB) \u00b7 In {p - 12}") for p in range(13, 21)]
           + [(ep(p, True), f"Sim USB Interface \u00b7 Output {p}") for p in range(1, 5)])
PATCH_IN, PATCH_OUT = ({"type": "enum", "default": 0.0, "group": "patch",
                        "options": [0.0] + [float(n) for n, _l in opts], "optionLabels": ["None"] + [l for _n, l in opts]}
                       for opts in (SIM_IN, SIM_OUT))
EQ_MODULES = ["eq_on"] + [f"eq_band{n}_{p}" for n in range(1, 9)
                          for p in ("on", "type", "freq", "gain", "q")]           # the EQ (2026-11-17)
# the dynamics pool's modules (mixer_dyn.module_specs), in order
DYN_MODULES = ["dyn_on", "dyn_mode", "dyn_threshold", "dyn_ratio", "dyn_knee", "dyn_attack",
               "dyn_hold", "dyn_release", "dyn_range", "dyn_makeup", "dyn_key", "dyn_key_hpf"]


class Config(ServerCase):
    """F1: get/system/config -> set/system/config "<json>", to the requester only."""

    SERVER_ARGS = ["--mixer-name", "FOH"]

    def config(self, link, address="/mixer/get/system/config"):
        link.send_message(address)
        m = link.read_message()
        self.assertEqual(m.address, "/FOH/set/system/config")
        self.assertIsInstance(m.args[0], str)
        return json.loads(m.args[0])

    def test_reply_decodes_in_the_app_without_warnings(self):
        d = self.config(self.tcp())
        self.assertEqual(app_config_problems(d), [])

    def test_shape_matches_the_mocks_standard_profile(self):
        """Phase 12: the five zones of MockProfile.standard (8 there, 4 here),
        level only, the shared level module as the large profiles have it
        (default off, D77), and the reset state listed explicitly: both
        diagonals and every channel level at 0 dB."""
        d = self.config(self.tcp())
        self.assertEqual(set(d), {"schemaVersion", "deviceName", "firmware", "sampleRate", "zones",
                                  "modules", "system", "values", "capabilities", "inserts", "devices"})
        self.assertEqual(d["capabilities"], ["snapshots", "inserts", "devices"])   # Phase 14; LF8; D1
        self.assertEqual(d["inserts"], {"maxPerChannel": 8, "types": ["gain", "eq", "dyn"],
                                        "delayFrames": 9})        # dyn: dynamics step C
        ch = {"count": 4, "modules": ["level", "inserts", "vgroup", "name", "color"]}   # vgroup, name: Phase 14
        mx = {"rows": 4, "cols": 4, "modules": ["level"]}
        self.assertEqual(d["zones"], {"inputChannel": dict(ch, modules=["level", "source", "inserts",
                                                                        "vgroup", "name", "color"]),
                                      "inputMatrix": mx, "busChannel": ch, "busMatrix": mx,
                                      "outputChannel": dict(ch, modules=["level", "destination", "inserts",
                                                                         "vgroup", "name", "color"]),  # Phase 15
                                      "gain": {"count": 32, "modules": ["gain_level"], "kind": "pool"},
                                      "eq": {"count": 32, "modules": EQ_MODULES, "kind": "pool"},
                                      "dyn": {"count": 32, "modules": DYN_MODULES, "kind": "pool"}})
        self.assertEqual(list(d["zones"]), ["inputChannel", "inputMatrix", "busChannel",
                                            "busMatrix", "outputChannel", "gain", "eq", "dyn"])   # signal flow, then pools
        self.assertEqual(set(d["modules"]), {"level", "vgroup", "name", "color", "source", "destination",
                                             "inserts", "gain_level"} | set(EQ_MODULES) | set(DYN_MODULES))
        self.assertEqual(d["modules"]["eq_band1_type"]["optionLabels"],
                         ["Peak", "Low shelf", "High shelf", "High-pass", "Low-pass"])
        self.assertEqual((d["modules"]["eq_band5_freq"]["default"], d["modules"]["eq_band5_freq"]["unit"]),
                         (1200.0, "Hz"))
        self.assertEqual(d["modules"]["inserts"], {"type": "string", "default": "", "maxLength": 255,
                                                   "group": "inserts", "linked": True})
        self.assertEqual(d["modules"]["gain_level"]["default"], 0.0)       # identity
        self.assertEqual(d["modules"]["gain_level"]["group"], "gain")
        self.assertEqual(d["modules"]["name"], NAME)
        self.assertEqual(d["modules"]["vgroup"], VGROUP)                   # not linked itself
        self.assertEqual(d["modules"]["source"], PATCH_IN)                 # Phase 15; D1
        self.assertEqual(d["modules"]["destination"], PATCH_OUT)
        self.assertEqual({k: d["system"][k] for k in ("inputCount", "busCount", "outputCount")},
                         {k: {"type": "int", "min": 1, "max": 4, "default": 4}
                          for k in ("inputCount", "busCount", "outputCount")})
        level = d["modules"]["level"]
        self.assertEqual(set(level), set(HARDWARE_TODAY_LEVEL))
        for key in ("type", "unit", "min", "default", "group", "linked"):
            self.assertEqual(level[key], HARDWARE_TODAY_LEVEL[key], key)
        self.assertAlmostEqual(level["max"], 6.02, places=2)     # the real ceiling, 6.0205
        self.assertEqual(d["values"], {**{f"inputMatrix/{i}_{i}/level": 0.0 for i in range(4)},
                                       **{f"busMatrix/{i}_{i}/level": 0.0 for i in range(4)},
                                       **{f"{z}/{n}/level": 0.0 for z in ("inputChannel", "busChannel",
                                                                          "outputChannel")
                                          for n in range(4)},
                                       "system/deviceName": "FOH"})
        logged = re.search(r"Firmware (\S+);", self.log())      # sources: test_firmware_version_sources
        self.assertEqual(d["firmware"], logged.group(1))

    def test_requester_only_and_every_address_form(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "system/deviceName")
        for address in ("/mixer/get/system/config", "/FOH/get/system/config", "/FOH/get/system/config/"):
            self.config(a, address)
        silent(self, b)

    def test_values_follow_changes_and_rename(self):
        c = self.tcp()
        foh = XP.replace("/mixer/", "/FOH/")
        self.roundtrip(c, foh.format(0, 0), -90.0)        # back to the default: leaves values
        self.roundtrip(c, foh.format(1, 2), -6.0)
        c.send_message("/mixer/set/system/deviceName", ["Stage"])
        c.read_message()
        c.send_message("/mixer/get/system/config")
        d = json.loads(c.read_message().args[0])
        self.assertEqual(d["deviceName"], "Stage")
        self.assertEqual(d["values"]["system/deviceName"], "Stage")
        self.assertEqual(d["values"]["inputMatrix/1_2/level"], -6.0)
        self.assertNotIn("inputMatrix/0_0/level", d["values"])

    def test_config_is_not_a_setting_and_udp_gets_nothing(self):
        c = self.tcp()
        c.send_message("/mixer/set/system/config", ["{}"])
        m = c.read_message()
        self.assertEqual((m.address, m.args[0]), ("/FOH/error", "system/config"))
        self.udp().send_message("/mixer/get/system/config")
        silent(self, c)



class ConfigWithoutBusLayer(Config):
    """A bitstream from before Phase 12 (simulated: --no-bus-layer): the
    config is exactly what the app's MockProfile.hardwareToday was built
    against, one matrix, input -> output."""

    SERVER_ARGS = ["--mixer-name", "FOH", "--no-bus-layer"]

    def test_shape_matches_the_mocks_standard_profile(self):
        self.skipTest("the five-zone shape is Config's")

    def test_shape_matches_the_mocks_hardware_today_profile(self):
        d = self.config(self.tcp())
        self.assertEqual(d["zones"], {"inputMatrix": {"rows": 4, "cols": 4, "modules": ["level"]}})
        self.assertEqual(d["values"], {**{f"inputMatrix/{i}_{i}/level": 0.0 for i in range(4)},
                                       "system/deviceName": "FOH"})   # unity diagonal, as the profile


class BusLayer(ServerCase):
    """Phase 12: the channel zones and busMatrix take sets like inputMatrix:
    applied with the same rules, echoed, stored under their own zones."""

    def state(self):
        time.sleep(0.6)
        with open(os.path.join(self.dir, "state.json")) as f:
            return json.load(f)

    def test_sets_echo_and_store_in_every_zone(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "system/deviceName")                        # b is registered before a sets
        cases = [("inputChannel/2/level", -6.0, -6.0), ("busChannel/3/level", 50.0, float32(SIM_MAX_DB)),
                 ("outputChannel/0/level", -200.0, -90.0), ("busMatrix/1_3/level", -12.5, -12.5)]
        for tail, sent, applied in cases:
            self.assertEqual(self.roundtrip(a, f"/mixer/set/{tail}", sent), applied, tail)
            m = b.read_message()                                    # broadcast to everyone
            self.assertEqual((m.address, m.args), (f"/mixer/set/{tail}", [applied]))
        tree = self.state()
        self.assertEqual(tree["inputChannel"]["2"], {"level": -6.0})
        self.assertEqual(tree["busChannel"]["3"], {"level": float32(SIM_MAX_DB)})
        self.assertEqual(tree["outputChannel"]["0"], {"level": -90.0})
        self.assertEqual(tree["busMatrix"]["1_3"], {"level": -12.5})

    def test_channel_index_is_canonical(self):
        c = self.tcp()
        c.send_message("/mixer/set/busChannel/02/level", [-3.0])
        m = c.read_message()
        self.assertEqual((m.address, m.args), ("/mixer/set/busChannel/2/level", [-3.0]))


class StateFromBeforeBuses(ServerCase):
    """Decision L3: a state file from before Phase 12 (inputMatrix only, then
    input -> output) loads unchanged onto the bus layer. Its crosspoints keep
    their values; the bus matrix is seeded at identity and every level at
    0 dB, so input -> bus k -> output k sounds as input -> output k did."""

    STATE = {"system": {"deviceName": "mixer"},
             "inputMatrix": {f"{i}_{o}": {"level": (0.0 if i == o else -90.0)}
                             for i in range(4) for o in range(4)}}

    def setUp(self):
        self.STATE = json.loads(json.dumps(self.STATE))
        self.STATE["inputMatrix"]["1_0"] = {"level": -6.0}        # in 1 -> out 0, as on the bench
        self.STATE["inputMatrix"]["0_0"] = {"level": -90.0}
        super().setUp()

    def test_old_crosspoints_kept_and_the_rest_seeded_transparent(self):
        c = self.tcp()
        self.assertEqual(self.get(c, "inputMatrix/1_0/level"), -6.0)
        self.assertEqual(self.get(c, "inputMatrix/0_0/level"), -90.0)
        self.assertEqual(self.get(c, "inputMatrix/2_2/level"), 0.0)
        for b in range(4):
            for o in range(4):
                self.assertEqual(self.get(c, f"busMatrix/{b}_{o}/level"), 0.0 if b == o else -90.0)
        for zone in ("inputChannel", "busChannel", "outputChannel"):
            self.assertEqual(self.get(c, f"{zone}/3/level"), 0.0)
        time.sleep(0.6)
        with open(os.path.join(self.dir, "state.json")) as f:
            tree = json.load(f)
        self.assertEqual(tree["inputMatrix"]["1_0"], {"level": -6.0})   # the format didn't change
        self.assertEqual(set(tree), {"system", "inputMatrix", "inputChannel", "busChannel",
                                     "busMatrix", "outputChannel", "devices"})


class Metering(ServerCase):
    """Phase 13 (F4) end to end with the synthetic source: subscribe over TCP,
    datagrams on a UDP socket, decoded as the app's UDPMeterListener does.
    The synthetic peak of channel c is -12 - 3*(c % 6) dBFS + the level."""

    SERVER_ARGS = ["--meter-source", "synthetic"]
    MASK_IN_OUT = 0b101

    def listener(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        s.settimeout(0.2)
        self.addCleanup(s.close)
        return s

    def collect(self, sock, seconds):
        """{zone: [(seq, [centibels...]), ...]} received for `seconds`."""
        from osc_codec import decode_packet
        out, end = {}, time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                data = sock.recv(65535)
            except socket.timeout:
                continue
            for m in decode_packet(data):
                self.assertEqual(m.address.rsplit("/", 1)[0], "/mixer/meter")
                blob = m.args[0]
                self.assertIsInstance(blob, (bytes, bytearray))
                seq = struct.unpack(">I", blob[:4])[0]
                vals = list(struct.unpack(f">{(len(blob) - 4) // 2}h", blob[4:]))
                out.setdefault(m.address.rsplit("/", 1)[1], []).append((seq, vals))
        return out

    def subscribe(self, link, port, rate=30, mask=MASK_IN_OUT):
        link.send_message("/mixer/meter/subscribe", [port, rate, mask])

    def test_stream_zones_blob_sequence_and_values(self):
        c, u = self.tcp(), self.listener()
        self.subscribe(c, u.getsockname()[1])
        got = self.collect(u, 1.0)
        self.assertEqual(set(got), {"inputChannel", "outputChannel"})   # bit 1 (bus) not asked for
        ins = got["inputChannel"]
        self.assertTrue(20 <= len(ins) <= 35, len(ins))                  # ~30 Hz
        self.assertEqual([s for s, _v in ins], list(range(len(ins))))    # 0, 1, 2, ... per zone
        self.assertEqual(ins[0][1], [-1200, -1500, -1800, -2100])        # N = 4, levels at 0 dB
        self.assertEqual([s for s, _v in got["outputChannel"]][:3], [0, 1, 2])

    def test_blobs_follow_the_channel_count(self):
        """Phase 15 (standard "Channel counts"): at once, before any refetch."""
        c, u = self.tcp(), self.listener()
        self.subscribe(c, u.getsockname()[1], mask=0b001)
        self.assertEqual(len(self.collect(u, 0.3)["inputChannel"][-1][1]), 4)
        c.send_message("/mixer/set/system/inputCount", [2])
        self.assertEqual(c.read_message().address, "/mixer/set/system/inputCount")
        self.collect(u, 0.1)                                            # in flight
        self.assertEqual({len(v) for _s, v in self.collect(u, 0.3)["inputChannel"]}, {2})

    def test_meters_follow_the_level(self):
        c, u = self.tcp(), self.listener()
        self.roundtrip(c, "/mixer/set/outputChannel/2/level", -90.0)
        self.roundtrip(c, "/mixer/set/outputChannel/1/level", -6.0)
        self.subscribe(c, u.getsockname()[1], mask=0b100)
        vals = self.collect(u, 0.3)["outputChannel"][-1][1]
        self.assertEqual(vals[2], -32768)                                # off: silence
        self.assertEqual(vals[1], -1500 - 600)

    def test_the_dyn_zone_is_a_reduction_per_slot(self):
        """Dynamics step C (Q-C2, Q-C3): mask bit 3, one value per dynamics
        slot (32), the reduction in 0.01 dB; the simulator's is 0."""
        c, u = self.tcp(), self.listener()
        self.subscribe(c, u.getsockname()[1], mask=0b1000)
        got = self.collect(u, 0.3)
        self.assertEqual(set(got), {"dyn"})
        self.assertEqual(got["dyn"][-1][1], [0] * 32)

    def test_floats_with_integral_values_are_accepted(self):
        c, u = self.tcp(), self.listener()
        c.send_message("/mixer/meter/subscribe", [float(u.getsockname()[1]), 30.0, 1.0])
        self.assertIn("inputChannel", self.collect(u, 0.3))
        silent(self, c)                                                  # no error reply

    def test_malformed_subscribes_get_an_error_reply(self):
        c = self.tcp()
        for args in ([9000, 30], ["9000", 30, 1], [0, 30, 1], [70000, 30, 1], [9000.5, 30, 1],
                     [9000, 30, 1, 1], [9000, 30, float("nan")]):
            c.send_message("/mixer/meter/subscribe", args)
            m = c.read_message()
            self.assertEqual((m.address, m.args[0]), ("/mixer/error", "meter/subscribe"), args)

    def test_rate_is_clamped(self):
        c, u = self.tcp(), self.listener()
        self.subscribe(c, u.getsockname()[1], rate=10000, mask=1)
        n = len(self.collect(u, 1.0).get("inputChannel", []))
        self.assertTrue(90 <= n <= 125, n)                               # 120 Hz, not 10 kHz

    def test_mask_0_unsubscribes_and_closing_tcp_ends_it(self):
        c, u = self.tcp(), self.listener()
        self.subscribe(c, u.getsockname()[1])
        self.assertTrue(self.collect(u, 0.3))
        self.subscribe(c, u.getsockname()[1], mask=0)
        self.collect(u, 0.2)                                             # drain what's in flight
        self.assertEqual(self.collect(u, 0.4), {})
        d, v = self.tcp(), self.listener()
        self.subscribe(d, v.getsockname()[1])
        self.assertTrue(self.collect(v, 0.3))
        d.close()
        self.collect(v, 0.2)
        self.assertEqual(self.collect(v, 0.4), {})

    def test_two_subscribers_each_get_their_own_sequences(self):
        a, ua = self.tcp(), self.listener()
        b, ub = self.tcp(), self.listener()
        self.subscribe(a, ua.getsockname()[1], rate=30, mask=1)
        first_a = self.collect(ua, 0.3)["inputChannel"]                  # a's stream so far
        self.subscribe(b, ub.getsockname()[1], rate=10, mask=1)
        gb = self.collect(ub, 0.5)["inputChannel"]
        later_a = self.collect(ua, 0.01)["inputChannel"]                 # what a got meanwhile
        self.assertEqual(first_a[0][0], 0)
        self.assertEqual(gb[0][0], 0)                                    # b starts at 0 ...
        self.assertEqual(later_a[0][0], first_a[-1][0] + 1)              # ... a just continues
        self.assertGreater(len(later_a), len(gb))                        # 30 Hz vs 10 Hz


class NoMeters(ServerCase):
    """No meter source (the simulator's default; an older bitstream): a
    subscribe is answered with an error reply."""

    def test_subscribe_refused(self):
        c = self.tcp()
        c.send_message("/mixer/meter/subscribe", [9000, 30, 7])
        m = c.read_message()
        self.assertEqual(m.args[:1], ["meter/subscribe"])
        self.assertIn("no meters", m.args[1])


class MeterSourceFlag(unittest.TestCase):
    def test_synthetic_refused_with_hw(self):
        r = subprocess.run([sys.executable, os.path.join(HERE, "osc_mixer_server.py"),
                            "--tcp-port", "1", "--udp-port", "2", "--hw",
                            "--meter-source", "synthetic"],
                           cwd=HERE, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("decision M8", r.stderr)


class TimecodeCase(ServerCase):
    """The timecode display end to end, with the synthetic source (the
    controller spec, section 8): subscribe over TCP, datagrams on a UDP socket."""

    SERVER_ARGS = ["--timecode-source", "synthetic"]
    SOURCE = "/mixer/set/system/timecodeSource"

    def listener(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        s.settimeout(0.1)
        self.addCleanup(s.close)
        return s

    def collect(self, sock, seconds):
        from osc_codec import decode_packet
        out, end = [], time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                data = sock.recv(65535)
            except socket.timeout:
                continue
            for m in decode_packet(data):
                self.assertEqual(m.address, "/mixer/timecode")
                out.append(m.args)
        return out

    def running(self, link, sock, source):
        """Select `source`, and the messages once it reports running."""
        self.assertEqual(self.roundtrip(link, self.SOURCE, source), float(source))
        link.send_message("/mixer/timecode/subscribe", [sock.getsockname()[1]])
        return [a for a in self.collect(sock, 1.5) if a[1] == 2]


class Timecode(TimecodeCase):
    def test_the_config_offers_it(self):
        c = self.tcp()
        c.send_message("/mixer/get/system/config")
        cfg = json.loads(c.read_message().args[0])
        self.assertIn("timecode", cfg["capabilities"])
        s = cfg["system"]["timecodeSource"]
        self.assertEqual((s["type"], s["default"]), ("enum", 0.0))
        self.assertEqual(s["options"], [0.0] + [float(ep(p)) for p in list(range(5, 21)) + [1, 2, 3, 4]])
        self.assertEqual(s["optionLabels"][:2] + s["optionLabels"][-1:],
                         ["Off", "Computer (USB) \u00b7 1", "Sim USB Interface \u00b7 Input 4"])
        self.assertEqual(len(s["optionLabels"]), 21)

    def test_off_says_so(self):
        c, u = self.tcp(), self.listener()
        c.send_message("/mixer/timecode/subscribe", [u.getsockname()[1]])
        got = self.collect(u, 1.2)
        self.assertTrue(2 <= len(got) <= 4, len(got))              # twice a second
        self.assertEqual({tuple(a[1:]) for a in got}, {(0, 0, 0, 0, 0, 0.0, 0)})
        self.assertEqual([a[0] for a in got], list(range(len(got))))

    def test_30_fps_frame_by_frame(self):
        c, u = self.tcp(), self.listener()
        got = self.running(c, u, ep(1))
        self.assertGreater(len(got), 15)
        self.assertEqual({(a[2], a[3], a[6], a[7]) for a in got}, {(1, 0, 30.0, 0)})
        counts = [a[4] * 30 + a[5] for a in got]
        steps = [b - a for a, b in zip(counts, counts[1:])]
        self.assertEqual(steps.count(1), len(steps), steps)        # none doubled, none skipped

    def test_drop_frame(self):
        c, u = self.tcp(), self.listener()
        got = self.running(c, u, ep(2))
        self.assertTrue(got)
        self.assertEqual((got[-1][2], got[-1][3], got[-1][7]), (0, 59, 1))
        self.assertAlmostEqual(got[-1][6], 29.97, places=3)

    def test_a_source_without_timecode(self):
        c, u = self.tcp(), self.listener()
        self.assertEqual(self.running(c, u, ep(5)), [])

    def test_the_source_is_synced_between_controllers(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "system/timecodeSource")                       # b is registered before a sets
        a.send_message(self.SOURCE, [6.0])
        self.assertEqual(b.read_message().args, [6.0])
        self.assertEqual(self.get(b, "system/timecodeSource"), 6.0)

    def test_a_source_it_doesnt_have_is_refused(self):
        c = self.tcp()
        for bad in (99.0, float(ep(5, out=True)), -1.0, 2.5, "USB 1"):    # an output isn't a source
            c.send_message(self.SOURCE, [bad])
            m = c.read_message()
            self.assertEqual((m.address, m.args[0]), ("/mixer/error", "system/timecodeSource"), bad)
        self.assertEqual(self.get(c, "system/timecodeSource"), 0.0)

    def test_malformed_subscribes_get_an_error_reply(self):
        c = self.tcp()
        for args in ([], ["9000"], [9000.5], [70000], [-1], [9000, 30], [float("nan")]):
            c.send_message("/mixer/timecode/subscribe", args)
            m = c.read_message()
            self.assertEqual((m.address, m.args[0]), ("/mixer/error", "timecode/subscribe"), args)

    def test_a_float_port_is_accepted(self):
        c, u = self.tcp(), self.listener()
        c.send_message("/mixer/timecode/subscribe", [float(u.getsockname()[1])])
        self.assertTrue(self.collect(u, 0.3))
        silent(self, c)

    def test_port_0_and_closing_tcp_end_it(self):
        c, u = self.tcp(), self.listener()
        c.send_message("/mixer/timecode/subscribe", [u.getsockname()[1]])
        self.assertTrue(self.collect(u, 0.3))
        c.send_message("/mixer/timecode/subscribe", [0])
        self.collect(u, 0.2)
        self.assertEqual(self.collect(u, 0.8), [])
        d, v = self.tcp(), self.listener()
        d.send_message("/mixer/timecode/subscribe", [v.getsockname()[1]])
        self.assertTrue(self.collect(v, 0.3))
        d.close()
        self.collect(v, 0.2)
        self.assertEqual(self.collect(v, 0.8), [])

    def test_snapshots_leave_the_source_alone(self):
        c = self.tcp()
        self.roundtrip(c, self.SOURCE, 3.0)
        c.send_message("/mixer/snapshot/save", ["Gig"])
        while c.read_message().address != "/mixer/snapshot/list":
            pass
        self.roundtrip(c, self.SOURCE, 4.0)
        c.send_message("/mixer/snapshot/load", ["Gig"])
        while True:
            m = c.read_message()
            self.assertNotEqual(m.address, self.SOURCE)
            if m.address == "/mixer/snapshot/loaded":
                break
        self.assertEqual(self.get(c, "system/timecodeSource"), 4.0)

    def test_the_time_is_never_stored(self):
        c, u = self.tcp(), self.listener()
        self.running(c, u, ep(1))
        time.sleep(0.5)                                            # the store's batch delay
        with open(os.path.join(self.dir, "state.json")) as f:
            stored = json.load(f)
        self.assertEqual(stored["system"]["timecodeSource"], float(ep(1)))
        self.assertEqual([k for k in stored["system"] if "imecode" in k], ["timecodeSource"])


class TimecodeRestored(TimecodeCase):
    STATE = {"system": {"deviceName": "mixer", "timecodeSource": float(ep(3))}, "devices": sim_table()}

    def test_the_stored_source_runs_after_a_power_cycle(self):
        c, u = self.tcp(), self.listener()
        self.assertEqual(self.get(c, "system/timecodeSource"), float(ep(3)))
        c.send_message("/mixer/timecode/subscribe", [u.getsockname()[1]])
        got = [a for a in self.collect(u, 1.5) if a[1] == 2]
        self.assertTrue(got)
        self.assertEqual(got[-1][6], 25.0)


class TimecodeStoredBadValue(TimecodeCase):
    STATE = {"system": {"deviceName": "mixer", "timecodeSource": 99.0}, "devices": sim_table()}

    def test_a_bad_stored_source_means_off(self):
        c, u = self.tcp(), self.listener()
        c.send_message("/mixer/timecode/subscribe", [u.getsockname()[1]])
        self.assertEqual({a[1] for a in self.collect(u, 0.3)}, {0})
        self.assertIn("ignored", self.log())


class NoTimecode(ServerCase):
    """No source (the simulator's default; a bitstream without the window): no
    setting, no capability, and a subscribe is an unknown command, ignored."""

    def test_nothing_is_offered(self):
        c = self.tcp()
        c.send_message("/mixer/get/system/config")
        cfg = json.loads(c.read_message().args[0])
        self.assertNotIn("timecode", cfg["capabilities"])
        self.assertNotIn("timecodeSource", cfg["system"])

    def test_the_setting_is_refused(self):
        c = self.tcp()
        c.send_message("/mixer/set/system/timecodeSource", [1.0])
        self.assertEqual(c.read_message().address, "/mixer/error")

    def test_a_subscribe_is_ignored(self):
        c = self.tcp()
        c.send_message("/mixer/timecode/subscribe", [9000])
        silent(self, c)


class TimecodeSourceFlag(unittest.TestCase):
    def test_synthetic_refused_with_hw(self):
        r = subprocess.run([sys.executable, os.path.join(HERE, "osc_mixer_server.py"),
                            "--tcp-port", "1", "--udp-port", "2", "--hw",
                            "--timecode-source", "synthetic"],
                           cwd=HERE, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--timecode-source", r.stderr)


class Ping(ServerCase):
    """F7, amendment H: /<name>/ping <int> -> /<name>/pong <int>, to the sender."""

    SERVER_ARGS = ["--mixer-name", "FOH"]

    def test_pong_carries_the_token_to_the_sender_only(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "system/deviceName")
        for root, token in (("mixer", 7), ("FOH", -2147483648), ("FOH", 2147483647), ("mixer", 0)):
            a.send_message(f"/{root}/ping", [token])
            m = a.read_message()
            self.assertEqual((m.address, m.args), ("/FOH/pong", [token]), root)
        silent(self, b)

    def test_pong_is_an_osc_int(self):
        c = self.tcp()
        c.send_message("/mixer/ping", [42])
        c.sock.settimeout(2)
        self.assertEqual(c.sock.recv(100), Len32Framer.frame(encode_message("/FOH/pong", [42])))

    def test_anything_else_is_ignored(self):
        c = self.tcp()
        for args in ([], [1.0], ["7"], [1, 2]):
            c.send_message("/mixer/ping", args)
        c.send_packet(osc_string("/mixer/ping") + osc_string(",T"))   # an OSC true, not an int
        c.send_message("/mixer/ping/x", [1])
        self.udp().send_message("/mixer/ping", [5])
        silent(self, c)
        c.send_message("/mixer/ping", [9])                     # still answering
        self.assertEqual(c.read_message().args, [9])


class Discovery(ServerCase):
    """F5 through the server: the advertisement follows the name (the file
    only; resolved itself is the board's, checked on the bench)."""

    def setUp(self):
        self.dnssd = os.path.join(tempfile.mkdtemp(prefix="dnssd-"), "studiorunner.dnssd")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.dnssd), True)
        self.SERVER_ARGS = ["--mixer-name", "FOH", "--tcp-framing", "len32", "--advertise", "dnssd",
                            "--dnssd-file", self.dnssd, "--dnssd-reload", ""]
        super().setUp()

    def advertised(self):
        with open(self.dnssd) as f:
            return [l for l in f.read().splitlines() if l.startswith(("Name=", "Port=", "TxtText="))]

    def test_advertised_at_startup_and_after_a_rename_not_after_a_refused_one(self):
        self.assertEqual(self.advertised(), ["Name=FOH", f"Port={self.tcp_port}",
                                             "TxtText=name=FOH v=1 framing=len32"])
        c = self.tcp()
        c.send_message("/mixer/set/system/deviceName", ["two words"])
        c.read_message()
        c.read_message()                                    # name + error: refused
        self.assertEqual(self.advertised()[0], "Name=FOH")
        c.send_message("/mixer/set/system/deviceName", ["Stage"])
        c.read_message()
        self.get(c, "system/deviceName")                    # the rename is done by now
        self.assertEqual(self.advertised()[0], "Name=Stage")
        self.assertIn("TxtText=name=Stage v=1 framing=len32", self.advertised())



class DiscoveryOffByDefault(ServerCase):
    def test_nothing_advertised_without_the_option(self):
        c = self.tcp()
        self.get(c, "system/deviceName")                    # started and serving
        self.assertNotIn("Discovery:", self.log())


class SnapshotOrdering(ServerCase):
    """F3, end to end: one controller sets values in a tight loop while others
    connect and sync. Every set a syncing controller receives after its
    snapshot must be newer than the snapshot, and snapshot + later sets must
    end on the mixer's value."""

    SERVER_ARGS = ["--matrix-size", "4"]
    PATH = "inputMatrix/0_1/level"

    def test_snapshot_never_older_than_what_follows(self):
        stop = threading.Event()
        sent = []

        w = self.tcp()

        def discard_echoes():             # the writer must read, or the server drops it
            while not stop.is_set():
                try:
                    w.read_message(timeout=0.2)
                except (TimeoutError, OSError):
                    pass

        def writer():
            i = 0
            while not stop.is_set() and i < 9000:
                w.send_message(f"/mixer/set/{self.PATH}", [-89.0 + i * 0.01])   # strictly increasing
                sent.append(i)
                i += 1

        threading.Thread(target=discard_echoes, daemon=True).start()
        t = threading.Thread(target=writer, daemon=True)
        t.start()
        try:
            for _ in range(15):
                c = self.tcp()
                c.send_message("/mixer/get/system/config")
                while True:                                   # sets before the snapshot: dropped
                    m = c.read_message(timeout=5)
                    if m.address.endswith("/set/system/config"):
                        break
                snap = json.loads(m.args[0])["values"].get(self.PATH, -90.0)
                later = []
                deadline = time.monotonic() + 0.05
                while time.monotonic() < deadline:
                    try:
                        later.append(c.read_message(timeout=0.05).args[0])
                    except TimeoutError:
                        break
                for v in later:
                    self.assertGreaterEqual(v, snap, f"a set older than the snapshot ({v} < {snap})")
                c.close()
        finally:
            stop.set()
            t.join(timeout=10)
        self.assertGreater(len(sent), 100, "the writer barely ran")
        final = self.tcp()
        expected = self.get(final, self.PATH)
        c = self.tcp()
        c.send_message("/mixer/get/system/config")
        self.assertEqual(json.loads(c.read_message().args[0])["values"][self.PATH], expected)


class FactoryName(ServerCase):
    """No name given anywhere: the mixer is 'mixer' (C6) and can be renamed."""

    def test_factory_name_is_mixer_and_renaming_away_works(self):
        c = self.tcp()
        self.assertEqual(self.get(c, "system/deviceName"), "mixer")
        c.send_message("/mixer/set/system/deviceName", ["FOH"])
        self.assertEqual(c.read_message().address, "/mixer/set/system/deviceName")
        c.send_message("/mixer/get/system/deviceName")               # alias still works
        self.assertEqual(c.read_message().address, "/FOH/set/system/deviceName")


class StoredInvalidName(ServerCase):
    """A name stored before the rules existed loads as it is (C6)."""

    STATE = {"system": {"deviceName": "FOH mixer"}}

    def test_loads_and_answers(self):
        c = self.tcp()
        c.send_message("/mixer/get/system/deviceName")
        m = c.read_message()
        self.assertEqual((m.address, m.args), ("/FOH mixer/set/system/deviceName", ["FOH mixer"]))


class VGroups(ServerCase):
    """Phase 14 (standard "Virtual groups"), over TCP on the simulated 4 x 4 x 4
    mixer (reset: identity matrices, 0 dB levels, no groups)."""

    def pair(self):
        a, b = self.tcp(), self.tcp()
        for link in (a, b):
            self.get(link, "inputChannel/0/level")
        return a, b

    def group(self, link, zone, channels, g):
        for ch in channels:
            self.roundtrip(link, f"/mixer/set/{zone}/{ch}/vgroup", g)

    def echoes(self, link, address, value):
        """Set, then every echo up to a get's answer: [(tail, value), ...] in order."""
        link.send_message(address, [value])
        link.send_message("/mixer/get/system/deviceName")
        out = []
        while True:
            m = link.read_message()
            if m.address == "/mixer/set/system/deviceName":
                return out
            out.append((m.address[len("/mixer/set/"):], m.args[0]))

    def test_channels_link_absolutely_and_the_requested_one_is_echoed_first(self):
        a, b = self.pair()
        self.group(a, "inputChannel", (1, 3), 2)
        for _ in range(2):
            b.read_message()
        got = self.echoes(a, "/mixer/set/inputChannel/3/level", -6.0)
        self.assertEqual(got, [("inputChannel/3/level", -6.0), ("inputChannel/1/level", -6.0)])
        self.assertEqual([b.read_message().address for _ in range(2)],
                         ["/mixer/set/inputChannel/3/level", "/mixer/set/inputChannel/1/level"])
        self.assertEqual(self.get(a, "inputChannel/0/level"), 0.0)        # not in the group
        self.assertEqual(self.get(a, "inputChannel/2/level"), 0.0)
        got = self.echoes(a, "/mixer/set/inputChannel/1/level", 50.0)     # clamped, all the same
        self.assertEqual(got, [("inputChannel/1/level", float32(SIM_MAX_DB)),
                               ("inputChannel/3/level", float32(SIM_MAX_DB))])

    def test_joining_and_vgroup_itself_change_nothing_else(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/busChannel/0/level", -10.0)
        self.roundtrip(a, "/mixer/set/busChannel/2/level", -3.0)
        self.assertEqual(self.echoes(a, "/mixer/set/busChannel/0/vgroup", 5),
                         [("busChannel/0/vgroup", 5.0)])
        self.assertEqual(self.echoes(a, "/mixer/set/busChannel/2/vgroup", 5),
                         [("busChannel/2/vgroup", 5.0)])                  # joining: no other change
        self.assertEqual((self.get(a, "busChannel/0/level"), self.get(a, "busChannel/2/level")),
                         (-10.0, -3.0))
        self.assertEqual(self.echoes(a, "/mixer/set/busChannel/2/level", -4.0),
                         [("busChannel/2/level", -4.0), ("busChannel/0/level", -4.0)])
        self.assertEqual(self.echoes(a, "/mixer/set/busChannel/0/vgroup", 0),   # leaving: itself only
                         [("busChannel/0/vgroup", 0.0)])
        self.assertEqual(self.get(a, "busChannel/2/vgroup"), 5.0)

    def test_groups_are_per_zone(self):
        a = self.tcp()
        self.group(a, "inputChannel", (0, 1), 1)
        self.group(a, "outputChannel", (2, 3), 1)                         # the same number
        self.assertEqual(self.echoes(a, "/mixer/set/inputChannel/0/level", -2.0),
                         [("inputChannel/0/level", -2.0), ("inputChannel/1/level", -2.0)])
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/3/level", -1.0),
                         [("outputChannel/3/level", -1.0), ("outputChannel/2/level", -1.0)])

    def test_crosspoints_never_link(self):
        """User, 2026-10-08: grouped channels stay independently routable, so
        a stereo pair can go to different buses (not be summed). Every
        grouping of rows and columns: only the crosspoint itself changes."""
        a = self.tcp()
        self.group(a, "inputChannel", (0, 1), 1)
        self.assertEqual(self.echoes(a, XP.format(0, 2), -6.0), [("inputMatrix/0_2/level", -6.0)])
        self.group(a, "busChannel", (2, 3), 1)
        self.assertEqual(self.echoes(a, XP.format(0, 2), -12.0), [("inputMatrix/0_2/level", -12.0)])
        self.assertEqual(self.echoes(a, XP.format(3, 3), -3.0), [("inputMatrix/3_3/level", -3.0)])
        self.group(a, "outputChannel", (0, 1), 2)
        self.assertEqual(self.echoes(a, "/mixer/set/busMatrix/2_0/level", -6.0),
                         [("busMatrix/2_0/level", -6.0)])
        self.assertEqual((self.get(a, "inputMatrix/1_2/level"), self.get(a, "inputMatrix/1_3/level"),
                          self.get(a, "busMatrix/3_1/level")), (-90.0, -90.0, -90.0))

    def test_udp_sets_link_too(self):
        a, u = self.tcp(), self.udp()
        self.group(a, "outputChannel", (0, 1), 3)
        u.send_message("/mixer/set/outputChannel/0/level", [-7.0])
        self.assertEqual([a.read_message().address for _ in range(2)],
                         ["/mixer/set/outputChannel/0/level", "/mixer/set/outputChannel/1/level"])

    def test_refused_set_changes_no_member(self):
        a = self.tcp()
        self.group(a, "inputChannel", (0, 1), 1)
        a.send_message("/mixer/set/inputChannel/0/level", ["loud"])
        self.assertEqual(a.read_message().address, "/mixer/error")
        self.assertEqual(self.get(a, "inputChannel/1/level"), 0.0)

    def test_snapshots_carry_groups_and_recall_doesnt_link(self):
        a = self.tcp()
        self.group(a, "inputChannel", (0, 1), 1)
        snap = {"snapshotVersion": 1, "values": {"inputChannel/0/level": -5.0,
                                                 "inputChannel/1/level": -20.0}}
        a.send_message("/mixer/snapshot/apply", [json.dumps(snap)])
        while a.read_message().address != "/mixer/snapshot/loaded":
            pass
        self.assertEqual((self.get(a, "inputChannel/0/level"), self.get(a, "inputChannel/1/level")),
                         (-5.0, -20.0))
        a.send_message("/mixer/snapshot/fetch")
        values = json.loads(a.read_message().args[1])["values"]
        self.assertEqual((values["inputChannel/0/vgroup"], values["inputChannel/2/vgroup"]), (1.0, 0.0))


class ChannelNames(ServerCase):
    """Phase 14: a nickname per channel ('name', string, at most 32 UTF-8
    bytes, "" = none), synced and stored like any parameter, never linked."""

    def test_set_echo_get_and_utf8(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "inputChannel/0/name")                          # b registered
        self.assertEqual(self.get(a, "busChannel/2/name"), "")      # none yet
        self.assertEqual(self.roundtrip(a, "/mixer/set/busChannel/2/name", "Drums bus é"), "Drums bus é")
        self.assertEqual(b.read_message().args, ["Drums bus é"])    # everyone hears it
        self.assertEqual(self.get(a, "busChannel/2/name"), "Drums bus é")
        self.assertEqual(self.roundtrip(a, "/mixer/set/busChannel/2/name", ""), "")   # cleared

    def test_refused_names_change_nothing(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/outputChannel/1/name", "Mon L")
        for bad in ("x" * 33, "é" * 17, "tab\there", "new\nline", 5.0):
            a.send_message("/mixer/set/outputChannel/1/name", [bad])
            m = a.read_message()
            self.assertEqual((m.address, m.args[0]), ("/mixer/error", "outputChannel/1/name"), repr(bad))
        self.assertEqual(self.get(a, "outputChannel/1/name"), "Mon L")
        self.assertEqual(self.roundtrip(a, "/mixer/set/outputChannel/1/name", "x" * 32), "x" * 32)

    def test_names_dont_link_and_snapshots_carry_them(self):
        a = self.tcp()
        for ch in (0, 1):
            self.roundtrip(a, f"/mixer/set/inputChannel/{ch}/vgroup", 1)
        self.roundtrip(a, "/mixer/set/inputChannel/0/name", "Kick")
        self.assertEqual(self.get(a, "inputChannel/1/name"), "")    # not linked
        a.send_message("/mixer/snapshot/fetch")
        values = json.loads(a.read_message().args[1])["values"]
        self.assertEqual((values["inputChannel/0/name"], values["inputChannel/1/name"]), ("Kick", ""))


class ChannelColors(ServerCase):
    """D1 (proposal sec. 13.3a): a colour per channel ('color', an enum of a
    fixed, named palette, 0 = None), synced and stored like the name, never linked."""

    PALETTE = ["None", "Red", "Orange", "Yellow", "Green", "Cyan", "Blue", "Purple", "Pink", "White"]

    def test_the_config_lists_it_on_every_channel_zone(self):
        a = self.tcp()
        a.send_message("/mixer/get/system/config")
        d = json.loads(a.read_message().args[0])
        self.assertEqual(d["modules"]["color"], {"type": "enum", "default": 0.0,
                                                 "options": [float(v) for v in range(10)],
                                                 "optionLabels": self.PALETTE})
        for zone in ("inputChannel", "busChannel", "outputChannel"):
            self.assertIn("color", d["zones"][zone]["modules"], zone)
        for zone in ("inputMatrix", "busMatrix"):
            self.assertNotIn("color", d["zones"][zone]["modules"], zone)

    def test_set_echo_get_refusals(self):
        a, b = self.tcp(), self.tcp()
        self.get(b, "inputChannel/0/color")                         # b registered
        for zone in ("inputChannel", "busChannel", "outputChannel"):
            self.assertEqual(self.get(a, f"{zone}/1/color"), 0.0)   # none yet
            self.assertEqual(self.roundtrip(a, f"/mixer/set/{zone}/1/color", 6), 6.0)   # Blue
            self.assertEqual(b.read_message().args, [6.0])
        for bad in (10, -1, 2.5, "Red"):
            a.send_message("/mixer/set/busChannel/1/color", [bad])
            m = a.read_message()
            self.assertEqual((m.address, m.args[0]), ("/mixer/error", "busChannel/1/color"), repr(bad))
        self.assertEqual(self.get(a, "busChannel/1/color"), 6.0)
        a.send_message("/mixer/get/inputMatrix/0_0/color")
        self.assertEqual(a.read_message().address, "/mixer/error")

    def test_colors_dont_link_snapshots_carry_them_and_they_are_kept(self):
        a = self.tcp()
        for ch in (0, 1):
            self.roundtrip(a, f"/mixer/set/inputChannel/{ch}/vgroup", 1)
        self.roundtrip(a, "/mixer/set/inputChannel/0/color", 1)
        self.assertEqual(self.get(a, "inputChannel/1/color"), 0.0)   # not linked
        a.send_message("/mixer/snapshot/fetch")
        values = json.loads(a.read_message().args[1])["values"]
        self.assertEqual((values["inputChannel/0/color"], values["inputChannel/1/color"]), (1.0, 0.0))
        time.sleep(0.5)                                              # the store's batch delay
        with open(os.path.join(self.dir, "state.json")) as f:
            self.assertEqual(json.load(f)["inputChannel"]["0"]["color"], 1.0)


class Snapshots(ServerCase):
    """Phase 14 (standard "Snapshots"), end to end over TCP. The simulated
    mixer is 4 x 4 x 4: 100 parameters (3 x 4 channels x level, vgroup, name,
    color (D1), inserts (LF8); 4 sources, 4 destinations (Phase 15); 2 x 16 crosspoints;
    no pool slot in use, so none of theirs), reset state = identity
    matrices, 0 dB levels, no groups, no names, nothing patched, no inserts."""

    N_PARAMS = 100

    def pair(self):
        """Two controllers, both registered: a get is answered only once the
        server has the connection, so neither can miss a broadcast."""
        a, b = self.tcp(), self.tcp()
        for link in (a, b):
            self.get(link, "inputChannel/0/level")
        return a, b

    def snap(self, link, request, *args):
        link.send_message(f"/mixer/snapshot/{request}", list(args))

    def listed(self, link):
        m = link.read_message()
        self.assertEqual(m.address, "/mixer/snapshot/list")
        return json.loads(m.args[0])

    def error(self, link, path):
        m = link.read_message()
        self.assertEqual((m.address, m.args[0]), ("/mixer/error", path), m)
        return m.args[1]

    def until_loaded(self, link):
        """The sets a recall broadcasts, then its snapshot/loaded args."""
        sets = {}
        while True:
            m = link.read_message()
            if m.address == "/mixer/snapshot/loaded":
                return sets, m.args
            self.assertTrue(m.address.startswith("/mixer/set/"), m)
            sets[m.address[len("/mixer/set/"):]] = m.args[0]

    def fetch_live(self, link):
        self.snap(link, "fetch")
        m = link.read_message()
        self.assertEqual((m.address, m.args[0]), ("/mixer/snapshot/data", ""))
        return json.loads(m.args[1])

    def quiet(self, link):
        """Nothing more arrives (a get is answered in order after anything queued)."""
        link.send_message("/mixer/get/inputChannel/0/level")
        self.assertEqual(link.read_message().address, "/mixer/set/inputChannel/0/level")

    def test_save_broadcasts_the_list_and_fetch_returns_the_complete_live_state(self):
        a, b = self.pair()
        self.snap(a, "list")
        self.assertEqual(self.listed(a), [])
        self.roundtrip(a, XP.format(1, 2), -12.0)
        b.read_message()                                          # b hears the set too
        self.snap(a, "save", "Song A")
        for link in (a, b):                                       # the list broadcast is the confirmation
            entries = self.listed(link)
            self.assertEqual([e["name"] for e in entries], ["Song A"])
            self.assertRegex(entries[0]["savedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        live = self.fetch_live(a)
        self.assertEqual(live["snapshotVersion"], 1)
        self.assertEqual(len(live["values"]), self.N_PARAMS)      # complete, not sparse
        self.assertFalse(any(k.startswith("system/") for k in live["values"]))
        self.assertEqual(live["values"]["inputMatrix/1_2/level"], -12.0)
        self.assertEqual(live["values"]["inputMatrix/1_1/level"], 0.0)
        self.snap(a, "fetch", "Song A")
        m = a.read_message()
        self.assertEqual((m.address, m.args[0]), ("/mixer/snapshot/data", "Song A"))
        self.assertEqual(json.loads(m.args[1])["values"], live["values"])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "snapshots", "Song A.json")))

    def test_load_round_trip_broadcasts_only_the_changes_then_loaded(self):
        a, b = self.pair()
        self.roundtrip(a, XP.format(0, 1), -6.0)
        b.read_message()
        self.snap(a, "save", "A")
        self.listed(a), self.listed(b)
        self.roundtrip(a, XP.format(0, 1), -20.0)
        self.roundtrip(a, "/mixer/set/outputChannel/3/level", -3.0)
        for _ in range(2):
            b.read_message()
        self.snap(a, "load", "A")
        for link in (a, b):
            sets, loaded = self.until_loaded(link)
            self.assertEqual(sets, {"inputMatrix/0_1/level": -6.0, "outputChannel/3/level": 0.0})
            self.assertEqual(loaded, ["A", self.N_PARAMS, 0])
        self.assertEqual(self.get(a, "inputMatrix/0_1/level"), -6.0)
        self.assertEqual(self.get(a, "outputChannel/3/level"), 0.0)

    def test_before_load_is_an_undo(self):
        a = self.tcp()
        self.snap(a, "save", "A")                                 # the reset state
        self.listed(a)
        self.roundtrip(a, XP.format(2, 3), -9.0)
        self.snap(a, "load", "A")
        self.until_loaded(a)
        self.assertEqual(self.get(a, "inputMatrix/2_3/level"), -90.0)
        self.snap(a, "list")
        self.assertEqual([(e["name"], e.get("auto", False)) for e in self.listed(a)],
                         [("A", False), ("Before load", True)])
        self.snap(a, "load", "Before load")                       # undo
        sets, loaded = self.until_loaded(a)
        self.assertEqual(sets, {"inputMatrix/2_3/level": -9.0})
        self.assertEqual(loaded[0], "Before load")

    def test_apply_fits_a_bigger_snapshot_and_keeps_what_it_doesnt_mention(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/busChannel/1/level", -4.0)
        snap = {"snapshotVersion": 1, "name": "From a 20 x 20",
                "values": {"inputChannel/0/level": -5.0,
                           "inputChannel/7/level": -5.0,          # no channel 7 here
                           "inputMatrix/9_9/level": 0.0,          # no crosspoint 9_9
                           "eqZone/0/gain": 1.0,                  # no such zone
                           "inputChannel/0/mute": 1.0,            # no such module
                           "system/deviceName": "Elsewhere",      # ignored, not counted
                           "inputMatrix/1_0/level": 50.0}}        # clamped, not refused
        self.snap(a, "apply", json.dumps(snap))
        sets, loaded = self.until_loaded(a)
        self.assertEqual(loaded, ["From a 20 x 20", 2, 4])
        self.assertEqual(set(sets), {"inputChannel/0/level", "inputMatrix/1_0/level"})
        self.assertEqual(sets["inputMatrix/1_0/level"], float32(SIM_MAX_DB))
        self.assertEqual(self.get(a, "busChannel/1/level"), -4.0)  # not mentioned: kept
        self.assertEqual(self.get(a, "system/deviceName"), "mixer")

    def test_a_refused_entry_refuses_the_whole_recall(self):
        a, b = self.pair()
        bad = {"snapshotVersion": 1, "values": {"inputChannel/0/level": -5.0,
                                                "inputChannel/1/level": "loud"}}
        for text, reason in ((json.dumps(bad), "inputChannel/1/level"), ("{oops", "JSON"),
                             (json.dumps({"snapshotVersion": 2, "values": {}}), "not supported")):
            self.snap(a, "apply", text)
            self.assertIn(reason, self.error(a, "snapshot/apply"))
        self.assertEqual(self.get(a, "inputChannel/0/level"), 0.0)   # nothing applied
        self.snap(a, "list")
        self.assertEqual(self.listed(a), [])                         # no "Before load" either
        self.quiet(b)                                                # and nobody else heard anything

    def test_store_uploads_without_recalling(self):
        a, b = self.pair()
        upload = {"snapshotVersion": 1, "name": "laptop name", "savedAt": "2026-01-02T03:04:05Z",
                  "auto": True, "values": {"inputChannel/2/level": -30.0}}
        self.snap(a, "store", "Uploaded", json.dumps(upload))
        for link in (a, b):
            self.assertEqual(self.listed(link),
                             [{"name": "Uploaded", "savedAt": "2026-01-02T03:04:05Z"}])
        self.assertEqual(self.get(a, "inputChannel/2/level"), 0.0)   # not recalled
        self.snap(a, "fetch", "Uploaded")
        stored = json.loads(a.read_message().args[1])
        self.assertEqual((stored["name"], "auto" in stored), ("Uploaded", False))
        self.snap(a, "store", "Bad", json.dumps({"snapshotVersion": 1,
                                                 "values": {"inputChannel/0/level": "x"}}))
        self.error(a, "snapshot/store")

    def test_refusals(self):
        a = self.tcp()
        cases = [("load", ["nope"]), ("delete", ["nope"]), ("fetch", ["nope"]),
                 ("save", ["bad/name"]), ("save", [" padded"]), ("save", []),
                 ("save", [5]), ("store", ["x"]), ("apply", []), ("list", ["extra"]),
                 ("rename", ["a", "b"])]
        for request, args in cases:
            self.snap(a, request, *args)
            self.error(a, f"snapshot/{request}")
        self.snap(a, "delete", "nope")
        self.assertIn("no snapshot named", self.error(a, "snapshot/delete"))

    def test_delete_broadcasts_the_list(self):
        a, b = self.pair()
        self.snap(a, "save", "A")
        self.listed(a), self.listed(b)
        self.snap(b, "delete", "A")
        for link in (a, b):
            self.assertEqual(self.listed(link), [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "snapshots", "A.json")))

    def test_udp_snapshot_requests_are_ignored(self):
        a, u = self.tcp(), self.udp()
        u.send_message("/mixer/snapshot/save", ["Over UDP"])
        time.sleep(0.2)
        self.snap(a, "list")
        self.assertEqual(self.listed(a), [])


class Phase15Case(ServerCase):
    """Helpers for the I/O patch and channel counts tests (Phase 15), on the
    simulated 4 x 4 x 4 mixer with the hardware's 20 I/O ports."""

    def pair(self):
        a, b = self.tcp(), self.tcp()
        for link in (a, b):
            self.get(link, "inputChannel/0/level")
        return a, b

    def echoes(self, link, address, value):
        """Set, then everything up to a get's answer: [(address tail, args), ...]."""
        link.send_message(address, [value])
        return self.drain(link)

    def drain(self, link):
        link.send_message("/mixer/get/system/deviceName")
        out = []
        while True:
            m = link.read_message()
            if m.address == "/mixer/set/system/deviceName":
                return out
            out.append((m.address[len("/mixer/"):], m.args[0] if len(m.args) == 1 else m.args))

    def error(self, link, path):
        m = link.read_message()
        self.assertEqual((m.address, m.args[0]), ("/mixer/error", path))
        return m.args[1]

    def config(self, link):
        link.send_message("/mixer/get/system/config")
        return json.loads(link.read_message().args[0])


class IOPatch(Phase15Case):
    """Standard "I/O patch": source per input channel, destination per output
    channel, 0 = None, else an endpoint (D1; ep() gives the simulator's for
    today's ports 1-20 = Analog 1-4, USB 1-8, AVB 1-8)."""

    def test_a_blank_slate_then_sources_may_be_shared(self):
        a = self.tcp()
        for ch in range(4):
            self.assertEqual(self.get(a, f"inputChannel/{ch}/source"), 0.0)
            self.assertEqual(self.get(a, f"outputChannel/{ch}/destination"), 0.0)
        self.assertNotIn("inputChannel/0/source", self.config(a)["values"])    # sparse: the default
        self.assertEqual(self.echoes(a, "/mixer/set/inputChannel/0/source", ep(13)),
                         [("set/inputChannel/0/source", float(ep(13)))])       # AVB 1
        self.assertEqual(self.echoes(a, "/mixer/set/inputChannel/2/source", ep(13)),
                         [("set/inputChannel/2/source", float(ep(13)))])       # shared: nothing moves
        self.assertEqual(self.get(a, "inputChannel/0/source"), float(ep(13)))
        self.assertEqual(self.config(a)["values"]["inputChannel/2/source"], float(ep(13)))

    def test_values_outside_the_options_are_refused(self):
        a = self.tcp()
        for bad in (99, ep(13, out=True), 2.5, -1, "AVB 1"):                  # an output isn't a source
            a.send_message("/mixer/set/inputChannel/1/source", [bad])
            self.error(a, "inputChannel/1/source")
        self.assertEqual(self.get(a, "inputChannel/1/source"), 0.0)
        a.send_message("/mixer/get/busChannel/0/source")                       # buses aren't patched
        self.error(a, "busChannel/0/source")
        a.send_message("/mixer/get/inputChannel/0/destination")
        self.error(a, "inputChannel/0/destination")
        a.send_message("/mixer/set/outputChannel/1/destination", [ep(13)])     # nor an input a destination
        self.error(a, "outputChannel/1/destination")

    def test_a_taken_destination_moves_and_both_changes_are_echoed(self):
        a, b = self.pair()
        usb3 = ep(7, out=True)
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/0/destination", usb3),
                         [("set/outputChannel/0/destination", float(usb3))])
        b.read_message()
        got = self.echoes(a, "/mixer/set/outputChannel/2/destination", usb3)  # USB 3, held by 0
        self.assertEqual(got, [("set/outputChannel/2/destination", float(usb3)),
                               ("set/outputChannel/0/destination", 0.0)])     # requested first
        self.assertEqual([(m.address, m.args[0]) for m in (b.read_message(), b.read_message())],
                         [("/mixer/set/outputChannel/2/destination", float(usb3)),
                          ("/mixer/set/outputChannel/0/destination", 0.0)])
        self.assertEqual(self.get(a, "outputChannel/0/destination"), 0.0)
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/2/destination", usb3),
                         [("set/outputChannel/2/destination", float(usb3))])  # its own: nothing moves
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/1/destination", 0),
                         [("set/outputChannel/1/destination", 0.0)])          # None is never taken
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/3/destination", 0),
                         [("set/outputChannel/3/destination", 0.0)])

    def test_the_patch_never_links(self):
        a = self.tcp()
        for ch in (0, 1):
            self.roundtrip(a, f"/mixer/set/outputChannel/{ch}/vgroup", 3)
            self.roundtrip(a, f"/mixer/set/inputChannel/{ch}/vgroup", 3)
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/0/destination", ep(5, out=True)),
                         [("set/outputChannel/0/destination", float(ep(5, out=True)))])
        self.assertEqual(self.echoes(a, "/mixer/set/inputChannel/1/source", ep(6)),
                         [("set/inputChannel/1/source", float(ep(6)))])

    def test_snapshots_carry_the_patch_and_a_recall_keeps_outputs_unique(self):
        a = self.tcp()
        avb2, usb5, an2 = float(ep(14)), float(ep(9, out=True)), float(ep(2, out=True))
        self.roundtrip(a, "/mixer/set/inputChannel/1/source", avb2)
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", usb5)
        a.send_message("/mixer/snapshot/save", ["Gig"])
        a.read_message()
        self.roundtrip(a, "/mixer/set/inputChannel/1/source", 0.0)
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", an2)
        a.send_message("/mixer/snapshot/load", ["Gig"])
        got = dict(self.drain(a))
        self.assertEqual((got["set/inputChannel/1/source"], got["set/outputChannel/3/destination"]),
                         (avb2, usb5))
        # a hand-made snapshot that puts outputs 0 and 1 on USB 5, which output 3 holds
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", usb5)
        doc = {"snapshotVersion": 1, "values": {"outputChannel/0/destination": usb5,
                                                "outputChannel/1/destination": usb5}}
        a.send_message("/mixer/snapshot/apply", [json.dumps(doc)])
        got = dict(self.drain(a))
        self.assertEqual({k: v for k, v in got.items() if "destination" in k},
                         {"set/outputChannel/1/destination": usb5,
                          "set/outputChannel/3/destination": 0.0})   # 0 was set, then taken by 1
        self.assertEqual([self.get(a, f"outputChannel/{ch}/destination") for ch in range(4)],
                         [0.0, usb5, 0.0, 0.0])


class Devices(Phase15Case):
    """D1 (standard "Devices"): the config's devices block, the simulator's
    made-up devices plugged and unplugged, device/alias, /label, /forget."""

    def devices(self, link):
        return {d["id"]: d for d in self.config(link)["devices"]}

    def send(self, link, address, *args):
        link.send_message(address, list(args))

    def changed(self, *links):
        for link in links:
            self.assertEqual(link.read_message().address, "/mixer/config/changed")

    def test_the_default_devices_and_their_endpoints(self):
        a = self.tcp()
        c = self.config(a)
        self.assertIn("devices", c["capabilities"])
        d = {x["id"]: x for x in c["devices"]}
        self.assertEqual(list(d), ["computer", "sim:mac", "sim:interface"])
        for ident, ports in (("computer", range(5, 13)), ("sim:mac", range(13, 21)), ("sim:interface", range(1, 5))):
            self.assertEqual([e["endpoint"] for e in d[ident]["inputs"]], [ep(p) for p in ports], ident)
            self.assertEqual([e["endpoint"] for e in d[ident]["outputs"]], [ep(p, out=True) for p in ports], ident)
            self.assertTrue(all(e["active"] for k in ("inputs", "outputs") for e in d[ident][k]), ident)
        self.assertEqual({k: d["sim:interface"][k] for k in ("kind", "name", "alias", "state", "supported",
                                                             "clock", "room")},
                         {"kind": "usbHost", "name": "Sim USB Interface", "alias": "", "state": "connected",
                          "supported": True, "clock": {"mode": "resampled"}, "room": "ok"})
        self.assertEqual(d["sim:mac"]["inputs"][0], {"endpoint": ep(13), "label": "Out 1", "ownLabel": "Out 1",
                                                      "active": True})
        src, dst = c["modules"]["source"], c["modules"]["destination"]
        self.assertEqual(len(src["options"]), 21)
        self.assertEqual(src["optionLabels"][src["options"].index(float(ep(13)))], "Sim Computer (AVB) \u00b7 Out 1")
        self.assertEqual(dst["optionLabels"][-1], "Sim USB Interface \u00b7 Output 4")
        self.assertEqual(sorted(src["options"][1:] + dst["options"][1:]), [float(n) for n in range(1, 41)])

    def test_plugging_and_unplugging(self):
        a, b = self.pair()
        self.send(a, "/mixer/sim/plug", "sim:big")
        self.changed(a, b)
        big = self.devices(a)["sim:big"]
        # D3's 192 ports: it fits (running out of room: test_mixer_devices, on TODAY's table)
        self.assertEqual((big["state"], big["room"], len(big["inputs"]), len(big["outputs"])),
                         ("connected", "ok", 20, 20))
        self.assertTrue(all(e["active"] for e in big["inputs"] + big["outputs"]))
        first = big["inputs"][0]["endpoint"]
        self.assertEqual(first, 41)
        self.assertEqual(self.roundtrip(a, "/mixer/set/inputChannel/0/source", first), float(first))
        b.read_message()
        self.send(a, "/mixer/sim/unplug", "sim:interface")
        self.changed(a, b)
        d = self.devices(a)
        self.assertEqual(d["sim:interface"]["state"], "missing")
        self.assertFalse(any(e["active"] for e in d["sim:interface"]["inputs"]))
        self.assertNotIn("clock", d["sim:interface"])
        self.assertEqual(d["sim:big"]["room"], "ok")                               # unchanged
        self.assertIn(float(ep(1)), self.config(a)["modules"]["source"]["options"])  # still pickable
        self.assertEqual(self.get(a, "inputChannel/0/source"), float(first))
        self.send(a, "/mixer/sim/plug", "sim:interface")
        self.changed(a, b)
        d = self.devices(a)
        self.assertEqual(([e["endpoint"] for e in d["sim:interface"]["inputs"]], d["sim:interface"]["room"]),
                         ([ep(p) for p in range(1, 5)], "ok"))                      # same numbers, its held ports

    def test_alias_and_label(self):
        a, b = self.pair()
        self.send(a, "/mixer/device/alias", "sim:interface", "Drum rack")
        want = [("device/alias", ["sim:interface", "Drum rack"]), ("config/changed", [])]
        self.assertEqual(self.drain(a), want)
        self.assertEqual([(m.address, m.args) for m in (b.read_message(), b.read_message())],
                         [("/mixer/device/alias", ["sim:interface", "Drum rack"]), ("/mixer/config/changed", [])])
        self.send(a, "/mixer/device/label", ep(1), "Kick")
        self.assertEqual(self.drain(a), [("device/label", [ep(1), "Kick"]), ("config/changed", [])])
        self.send(a, "/mixer/device/label", float(ep(2)), "Snare")                   # a whole float will do
        self.assertEqual(self.drain(a)[0], ("device/label", [ep(2), "Snare"]))
        c = self.config(a)
        dev = {x["id"]: x for x in c["devices"]}["sim:interface"]
        self.assertEqual((dev["alias"], dev["name"]), ("Drum rack", "Sim USB Interface"))
        self.assertEqual(dev["inputs"][0], {"endpoint": ep(1), "label": "Kick", "ownLabel": "Input 1", "active": True})
        src = c["modules"]["source"]
        self.assertEqual(src["optionLabels"][src["options"].index(float(ep(1)))], "Drum rack \u00b7 Kick")
        self.send(a, "/mixer/device/alias", "sim:interface", "")
        self.send(a, "/mixer/device/label", ep(1), "")
        self.drain(a)
        src = self.config(a)["modules"]["source"]
        self.assertEqual(src["optionLabels"][src["options"].index(float(ep(1)))], "Sim USB Interface \u00b7 Input 1")
        for address, args, path in (("/mixer/device/alias", ["usb:nope", "x"], "device/alias"),
                                    ("/mixer/device/alias", ["sim:interface", "x" * 33], "device/alias"),
                                    ("/mixer/device/alias", ["sim:interface"], "device/alias"),
                                    ("/mixer/device/label", [99, "x"], "device/label"),
                                    ("/mixer/device/label", [1.5, "x"], "device/label"),
                                    ("/mixer/device/label", [ep(1), "a\nb"], "device/label"),
                                    ("/mixer/device/rename", ["sim:interface", "x"], "device/rename")):
            a.send_message(address, args)
            self.error(a, path)
        time.sleep(0.5)                                                              # the store's batch delay
        with open(os.path.join(self.dir, "state.json")) as f:
            stored = json.load(f)["devices"]
        self.assertEqual([d["id"] for d in stored["devices"]], ["computer", "sim:mac", "sim:interface"])
        self.assertEqual(stored["devices"][2]["inputs"][1]["label"], "Snare")

    def test_forget(self):
        a = self.tcp()
        for ident in ("sim:interface", "computer", "usb:nope"):
            self.send(a, "/mixer/device/forget", ident)
            self.error(a, "device/forget")
        self.roundtrip(a, "/mixer/set/inputChannel/1/source", ep(1))
        self.roundtrip(a, "/mixer/set/inputChannel/3/source", ep(13))
        self.roundtrip(a, "/mixer/set/outputChannel/2/destination", ep(1, out=True))
        self.send(a, "/mixer/sim/unplug", "sim:interface")
        self.changed(a)
        self.send(a, "/mixer/device/forget", "sim:interface")
        self.assertEqual(self.drain(a), [("device/forget", "sim:interface"),
                                         ("set/inputChannel/1/source", 0.0),
                                         ("set/outputChannel/2/destination", 0.0),
                                         ("config/changed", [])])
        c = self.config(a)
        self.assertEqual([d["id"] for d in c["devices"]], ["computer", "sim:mac"])
        self.assertNotIn(float(ep(1)), c["modules"]["source"]["options"])
        self.assertEqual(self.get(a, "inputChannel/3/source"), float(ep(13)))        # the others stay
        self.send(a, "/mixer/sim/plug", "sim:interface")
        self.changed(a)
        self.assertEqual(self.devices(a)["sim:interface"]["inputs"][0]["endpoint"], 41)   # a new device

    def test_an_unsupported_device_is_shown_while_present(self):
        a = self.tcp()
        self.send(a, "/mixer/sim/plug", "sim:unsupported")
        self.changed(a)
        d = self.devices(a)["sim:unsupported"]
        self.assertEqual((d["supported"], d["reason"], d["inputs"], d["outputs"], d["state"]),
                         (False, "no audio streams", [], [], "connected"))
        self.send(a, "/mixer/sim/unplug", "sim:unsupported")
        self.changed(a)
        self.assertNotIn("sim:unsupported", self.devices(a))

    def test_sim_command_refusals(self):
        a = self.tcp()
        for address, args in (("/mixer/sim/plug", ["usb:1234"]), ("/mixer/sim/plug", ["sim:interface"]),
                              ("/mixer/sim/unplug", ["sim:big"]), ("/mixer/sim/plug", []),
                              ("/mixer/sim/eject", ["sim:interface"])):
            a.send_message(address, args)
            self.error(a, address[len("/mixer/"):])

    def test_a_snapshot_with_an_endpoint_this_mixer_doesnt_know(self):
        a = self.tcp()
        doc = {"snapshotVersion": 1, "values": {"inputChannel/0/source": 99.0,
                                                "inputChannel/1/source": float(ep(13))}}
        self.roundtrip(a, "/mixer/set/inputChannel/0/source", ep(14))
        a.send_message("/mixer/snapshot/apply", [json.dumps(doc)])
        got = dict(self.drain(a))
        self.assertEqual((got["set/inputChannel/0/source"], got["set/inputChannel/1/source"]),
                         (0.0, float(ep(13))))                                       # None, not a refusal


class DevicesAndTimecode(Phase15Case):
    """D1: the timecode source's options are the input endpoints and follow
    the devices; forgetting a device sets a source on it to Off."""
    SERVER_ARGS = ["--timecode-source", "synthetic"]

    def test_options_follow_and_forget_turns_it_off(self):
        a = self.tcp()
        a.send_message("/mixer/sim/plug", ["sim:mic"])
        self.assertEqual(a.read_message().address, "/mixer/config/changed")
        c = self.config(a)
        mic = {d["id"]: d for d in c["devices"]}["sim:mic"]["inputs"][0]["endpoint"]
        tc = c["system"]["timecodeSource"]
        self.assertEqual(tc["optionLabels"][tc["options"].index(float(mic))], "Sim USB Mic \u00b7 Mic")
        self.assertEqual(self.roundtrip(a, "/mixer/set/system/timecodeSource", ep(1)), float(ep(1)))
        a.send_message("/mixer/sim/unplug", ["sim:interface"])
        self.assertEqual(a.read_message().address, "/mixer/config/changed")
        a.send_message("/mixer/device/forget", ["sim:interface"])
        self.assertEqual(self.drain(a), [("device/forget", "sim:interface"),
                                         ("set/system/timecodeSource", 0.0), ("config/changed", [])])
        self.assertNotIn(float(ep(1)), self.config(a)["system"]["timecodeSource"]["options"])


class AvbDevices(Phase15Case):
    """D2 (standard "Devices", proposal sec. 14.4): AVB devices in the
    simulator, on devd's own rules: available until connected, connected by
    routing them (DQ2) or by device/connect, the board's talker shared by
    every fed listener (DQ1: the move rule by port)."""

    devices, send, changed = Devices.devices, Devices.send, Devices.changed

    def wait_changed(self, link, timeout=5.0):
        """Until config/changed (the server's device poll, every 0.5 s); the
        other messages on the way are returned."""
        link.sock.settimeout(timeout)
        seen = []
        while True:
            m = link.read_message()
            if m.address == "/mixer/config/changed":
                return seen
            seen.append((m.address[len("/mixer/"):], m.args))

    def plug(self, link, ident):
        self.send(link, "/mixer/sim/plug", ident)
        self.changed(link)
        return self.devices(link)[ident]

    def test_available_until_routed(self):
        a = self.tcp()
        d = self.plug(a, "sim:avb-interface")
        self.assertEqual((d["kind"], d["state"], d["clock"]), ("avb", "available", {"mode": "own"}))
        self.assertEqual([(s["direction"], s["connected"], s["reason"]) for s in d["streams"]],
                         [("input", None, None), ("output", None, None)])
        self.assertFalse(any(e["active"] for e in d["inputs"] + d["outputs"]))
        mic1 = d["inputs"][0]["endpoint"]
        self.assertEqual(self.roundtrip(a, "/mixer/set/inputChannel/1/source", mic1), float(mic1))
        self.wait_changed(a)                                    # devd connected it (the Mac unrouted)
        d = self.devices(a)
        self.assertEqual((d["sim:avb-interface"]["state"], d["sim:avb-interface"]["clock"]),
                         ("connected", {"mode": "board"}))
        self.assertTrue(all(e["active"] for e in d["sim:avb-interface"]["inputs"]))
        self.assertFalse(any(e["active"] for e in d["sim:mac"]["inputs"]))
        self.assertEqual(d["sim:mac"]["streams"][0]["connected"], None)
        self.assertEqual(d["sim:mac"]["sharesOutputsWith"], ["sim:avb-interface"])   # fed it, to follow

    def test_a_routed_talker_keeps_the_boards_input(self):
        a = self.tcp()
        self.assertEqual(self.roundtrip(a, "/mixer/set/inputChannel/0/source", ep(13)), float(ep(13)))
        d = self.plug(a, "sim:avb-interface")
        self.roundtrip(a, "/mixer/set/inputChannel/1/source", d["inputs"][0]["endpoint"])
        time.sleep(1.2)                                          # two device polls
        d = self.devices(a)
        self.assertEqual((d["sim:avb-interface"]["state"], d["sim:avb-interface"]["room"]), ("available", "none"))
        self.send(a, "/mixer/device/connect", "sim:avb-interface", "input", 0)
        self.assertIn("in use by Sim Computer (AVB)", self.error(a, "device/connect"))
        self.send(a, "/mixer/device/connect", "sim:avb-interface", "input", 0, "take")
        self.assertEqual(self.wait_changed(a), [("device/connect", ["sim:avb-interface", "input", 0, "take"])])
        self.assertEqual(self.devices(a)["sim:avb-interface"]["state"], "connected")

    def test_connect_and_disconnect(self):
        a, b = self.pair()
        self.plug(a, "sim:avb-speaker")
        self.changed(b)
        self.send(a, "/mixer/device/connect", "sim:avb-speaker", "output", 0)
        self.assertEqual(self.wait_changed(a), [("device/connect", ["sim:avb-speaker", "output", 0])])
        self.assertEqual(self.wait_changed(b), [("device/connect", ["sim:avb-speaker", "output", 0])])
        d = self.devices(a)
        self.assertEqual((d["sim:avb-speaker"]["state"], d["sim:avb-speaker"]["outputs"][0]["label"]),
                         ("connected", "Left"))
        self.assertTrue(all(e["active"] for e in d["sim:avb-speaker"]["outputs"]))
        self.assertEqual(d["sim:avb-speaker"]["sharesOutputsWith"], ["sim:mac"])
        self.send(a, "/mixer/device/disconnect", "sim:avb-speaker", "output", 0)
        self.assertEqual(self.wait_changed(a), [("device/disconnect", ["sim:avb-speaker", "output", 0])])
        self.assertEqual(self.devices(a)["sim:avb-speaker"]["state"], "available")
        self.assertNotIn("sharesOutputsWith", self.devices(a)["sim:mac"])

    def test_refusals(self):
        a = self.tcp()
        self.plug(a, "sim:avb-24bit")
        self.plug(a, "sim:avb-busy")
        for args, why in ((["sim:avb-24bit", "input", 0], "can't be connected: format"),
                          (["sim:mac", "input", 1], "no input stream 1"),
                          (["sim:mac", "input", 0], "connected already"),
                          (["computer", "input", 0], "not available (an AVB device on the network)"),
                          (["sim:avb-busy", "output", 0], 'connected to another talker (take it with "take")')):
            self.send(a, "/mixer/device/connect", *args)
            self.assertEqual(self.error(a, "device/connect"), why, args)
        for bad in (["sim:mac"], ["sim:mac", "sideways", 0], ["sim:mac", "input", -1], ["sim:mac", "input", 0.5],
                    ["sim:mac", "input", 0, "please"]):
            self.send(a, "/mixer/device/connect", *bad)
            self.assertTrue(self.error(a, "device/connect").startswith("wrong arguments"), bad)
        self.send(a, "/mixer/device/disconnect", "sim:avb-busy", "output", 0)
        self.assertEqual(self.error(a, "device/disconnect"), "not connected to the board")
        self.send(a, "/mixer/device/disconnect", "sim:mac", "output", 0, "take")
        self.assertTrue(self.error(a, "device/disconnect").startswith("wrong arguments"))

    def test_the_move_rule_by_port(self):
        """DQ1: "Speaker · Left" is the board's AVB output 1, as "Mac · In 1"
        is: routing it moves it from the output channel that had it."""
        a = self.tcp()
        self.plug(a, "sim:avb-speaker")
        self.send(a, "/mixer/device/connect", "sim:avb-speaker", "output", 0)
        self.wait_changed(a)
        left = self.devices(a)["sim:avb-speaker"]["outputs"][0]["endpoint"]
        self.assertEqual(self.roundtrip(a, "/mixer/set/outputChannel/0/destination", ep(13, out=True)),
                         float(ep(13, out=True)))
        a.send_message("/mixer/set/outputChannel/1/destination", [left])
        got = [(m.address, m.args[0]) for m in (a.read_message(), a.read_message())]
        self.assertEqual(got, [("/mixer/set/outputChannel/1/destination", float(left)),
                               ("/mixer/set/outputChannel/0/destination", 0.0)])
        self.assertEqual(self.roundtrip(a, "/mixer/set/outputChannel/2/destination", ep(14, out=True)),
                         float(ep(14, out=True)))                # another port: nothing moves
        busy = self.plug(a, "sim:avb-busy")["outputs"]           # no ports: two outputs, not one
        self.roundtrip(a, "/mixer/set/outputChannel/2/destination", busy[0]["endpoint"])
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", busy[1]["endpoint"])
        self.assertEqual(self.get(a, "outputChannel/2/destination"), float(busy[0]["endpoint"]))

    def test_a_recall_keeps_one_channel_per_port(self):
        a = self.tcp()
        left = self.plug(a, "sim:avb-speaker")["outputs"][0]["endpoint"]
        self.roundtrip(a, "/mixer/set/outputChannel/0/destination", ep(13, out=True))
        self.roundtrip(a, "/mixer/set/outputChannel/1/destination", left)    # no port yet: no move
        self.assertEqual(self.get(a, "outputChannel/0/destination"), float(ep(13, out=True)))
        a.send_message("/mixer/snapshot/save", ["Both"])
        while a.read_message().address != "/mixer/snapshot/list":
            pass
        self.send(a, "/mixer/device/connect", "sim:avb-speaker", "output", 0)
        self.wait_changed(a)
        self.roundtrip(a, "/mixer/set/outputChannel/1/destination", 0)        # the recall sets it again
        a.send_message("/mixer/snapshot/load", ["Both"])
        while a.read_message().address != "/mixer/snapshot/loaded":
            pass
        self.assertEqual((self.get(a, "outputChannel/0/destination"), self.get(a, "outputChannel/1/destination")),
                         (0.0, float(left)))                     # the later channel keeps it

    def test_one_channel_per_port_when_ports_change(self):
        import osc_mixer_server as srv
        ports = {10.0: 13, 11.0: 13, 12.0: 14}
        self.assertEqual(srv.one_channel_per_port({0: 10.0, 1: 11.0, 2: 12.0, 3: 0.0}, ports.get),
                         {0: 10.0, 1: 0.0, 2: 12.0, 3: 0.0})


class DevicesFromState(Phase15Case):
    """D1: the devices seen and their names are kept across a restart; a
    device not there now is missing, its routing kept."""
    SERVER_ARGS = ["--sim-devices", ""]
    STATE = {"system": {"deviceName": "mixer"}, "inputChannel": {"0": {"source": float(ep(2))}},
             "devices": sim_table(("sim:interface", "sim:big"), alias={"sim:big": "Drums"})}

    def test_kept_across_a_restart(self):
        a = self.tcp()
        d = {x["id"]: x for x in self.config(a)["devices"]}
        self.assertEqual(list(d), ["computer", "sim:mac", "sim:interface", "sim:big"])
        self.assertEqual((d["sim:interface"]["state"], d["sim:big"]["state"], d["sim:big"]["alias"]),
                         ("missing", "missing", "Drums"))
        self.assertEqual(self.get(a, "inputChannel/0/source"), float(ep(2)))
        a.send_message("/mixer/sim/plug", ["sim:big"])
        self.assertEqual(a.read_message().address, "/mixer/config/changed")
        d = {x["id"]: x for x in self.config(a)["devices"]}
        self.assertEqual((d["sim:big"]["inputs"][0]["endpoint"], d["sim:big"]["room"]), (41, "ok"))


class StateFromBeforeDevices(Phase15Case):
    """D1, proposal sec. 5: a state from before endpoints held port numbers;
    they aren't converted: the mixer starts unpatched, the rest is kept."""
    STATE = {"system": {"deviceName": "mixer"},
             "inputChannel": {"0": {"source": 13.0, "level": -6.0}},
             "outputChannel": {"1": {"destination": 7.0}}}

    def test_the_patch_starts_cleared(self):
        a = self.tcp()
        self.assertEqual(self.get(a, "inputChannel/0/source"), 0.0)
        self.assertEqual(self.get(a, "outputChannel/1/destination"), 0.0)
        self.assertEqual(self.get(a, "inputChannel/0/level"), -6.0)
        self.assertIn("from before D1", self.log())


class DevicePortsInProcess(unittest.TestCase):
    """D1 at the hardware: the patch windows get the port each endpoint has
    now, again whenever the devices change; devd hears what is routed."""

    def setUp(self):
        import osc_mixer_server as srv
        import mixer_devices
        from mixer_state import MixerState
        from mixer_params import Model
        self.srv = srv
        saved = {k: getattr(srv, k) for k in ("DEVICES", "DEVICE_SOURCE", "MODEL", "TIMECODE", "LAST_IN_USE", "log")}
        saved_backends = dict(srv.BACKENDS)

        def restore():
            for k, v in saved.items():
                setattr(srv, k, v)
            srv.BACKENDS.clear()
            srv.BACKENDS.update(saved_backends)
        self.addCleanup(restore)
        srv.log = lambda m: None
        self.state = MixerState("mixer", None, log=lambda m: None)
        self.sim = mixer_devices.SimDevices()
        told = self.told = []
        self.sim.in_use = lambda ids, f=self.sim.in_use: (told.append(list(ids)), f(ids))
        srv.DEVICE_SOURCE = self.sim
        srv.DEVICES = mixer_devices.DeviceTable(log=lambda m: None)
        srv.DEVICES.update(self.sim.report())
        srv.TIMECODE, srv.LAST_IN_USE, srv.MODEL = None, None, Model()
        self.hw = {}
        srv.BACKENDS.clear()
        for zone in ("inputChannel", "outputChannel"):
            self.hw[zone] = FakePatchHW()
            srv.BACKENDS[zone] = srv.GainBackend(zone, FakeGainHW(), 4, max_db=6.0, hide=srv.HIDE[zone],
                                                 patch=srv.PatchPart(srv.PATCH_MODULES[zone], self.hw[zone]))
        srv.refresh_device_model()
        self.sent = []

        class Registry:
            lock = threading.RLock()

            def broadcast(_self, packet):
                self.sent.append(packet)
        self.registry = Registry()

    def test_ports_follow_the_devices(self):
        srv, st = self.srv, self.state
        st.set("inputChannel/0/source", float(ep(13)))                # sim:mac in 1: port 9
        st.set("inputChannel/1/source", float(ep(2)))                 # sim:interface in 2: 18
        st.set("outputChannel/3/destination", float(ep(4, out=True)))  # sim:interface out 4: 20
        for b in srv.BACKENDS.values():
            b.seed_and_push(st)
        self.assertEqual(self.hw["inputChannel"].banks[-1], {0: 9, 1: 18, 2: 0, 3: 0})
        self.assertEqual(self.hw["outputChannel"].banks[-1], {0: 0, 1: 0, 2: 0, 3: 20})
        self.sim.unplug("sim:interface")
        srv.poll_devices(st, self.registry)
        self.assertEqual(self.hw["inputChannel"].banks[-1], {0: 9, 1: 0, 2: 0, 3: 0})   # missing: silent
        self.assertEqual(self.hw["outputChannel"].banks[-1], {0: 0, 1: 0, 2: 0, 3: 0})
        self.assertEqual(len(self.sent), 1)                                            # config/changed
        self.assertIsNone(st.get_branch("devices"))              # no new endpoints: not stored again
        self.sim.plug("sim:interface")
        srv.poll_devices(st, self.registry)
        self.assertEqual(self.hw["inputChannel"].banks[-1], {0: 9, 1: 18, 2: 0, 3: 0})  # back
        n = len(self.hw["inputChannel"].banks)
        srv.poll_devices(st, self.registry)                                            # nothing new
        self.assertEqual(len(self.hw["inputChannel"].banks), n)
        self.assertEqual(len(self.sent), 2)

    def test_a_second_listener_on_a_port_another_channel_has(self):
        """DQ1: output 0 has "Mac · In 1"; output 1 "Speaker · Left" while
        the speaker isn't connected (no port, so nothing moved). Then it is:
        port 9 twice. The lower channel keeps it; output 1 stays routed
        and silent until the user routes it again."""
        srv, st = self.srv, self.state
        self.sim.plug("sim:avb-speaker")
        srv.poll_devices(st, self.registry)
        left = next(d for d in srv.DEVICES.config() if d["id"] == "sim:avb-speaker")["outputs"][0]["endpoint"]
        st.set("outputChannel/0/destination", float(ep(13, out=True)))   # port 9
        st.set("outputChannel/1/destination", float(left))
        for b in srv.BACKENDS.values():
            b.seed_and_push(st)
        self.assertEqual(self.hw["outputChannel"].banks[-1], {0: 9, 1: 0, 2: 0, 3: 0})
        self.sim.connect("connect", "sim:avb-speaker", "output", 0)
        srv.poll_devices(st, self.registry)
        self.assertEqual(self.hw["outputChannel"].banks[-1], {0: 9, 1: 0, 2: 0, 3: 0})
        self.assertEqual(st.get("outputChannel/1/destination"), float(left))

    def test_forget_tells_devd(self):
        srv, st = self.srv, self.state
        forgot = []
        self.sim.forget = lambda ident, f=self.sim.forget: (forgot.append(ident), f(ident))
        st.set("inputChannel/1/source", float(ep(2)))
        self.sim.unplug("sim:interface")
        srv.poll_devices(st, self.registry)
        replies = []
        srv.forget_device("sim:interface", st, self.registry, replies.append, "test")
        self.assertEqual((forgot, replies), (["sim:interface"], []))
        self.assertEqual(st.get("inputChannel/1/source"), 0.0)
        self.assertEqual(self.hw["inputChannel"].banks[-1], {1: 0})

    def test_devd_hears_what_is_routed(self):
        srv, st = self.srv, self.state
        srv.poll_devices(st, self.registry)
        self.assertEqual(self.told[-1], [])
        st.set("inputChannel/0/source", float(ep(13)))
        st.set("outputChannel/3/destination", float(ep(1, out=True)))
        st.set("inputChannel/2/source", float(ep(5)))
        srv.BACKENDS["inputChannel"].set_count(2, st)                                  # channel 2 hidden
        srv.poll_devices(st, self.registry)
        self.assertEqual(self.told[-1], ["sim:interface", "sim:mac", "sim:mac@input:0"])
        k = len(self.told)
        srv.poll_devices(st, self.registry)                                            # unchanged: not again
        self.assertEqual(len(self.told), k)
        self.sim.plug("sim:mic")
        srv.poll_devices(st, self.registry)                                            # a new report: again
        self.assertEqual(len(self.told), k + 1)
        self.assertEqual(st.get_branch("devices"), srv.DEVICES.stored())               # a new device: stored


class ChannelCounts(Phase15Case):
    """Standard "Channel counts" and "Config changed"."""

    def test_a_count_is_echoed_then_config_changed_and_the_config_follows(self):
        a, b = self.pair()
        for link in (a, b):
            if link is a:
                link.send_message("/mixer/set/system/inputCount", [2])
            m1, m2 = link.read_message(), link.read_message()
            self.assertEqual((m1.address, m1.args), ("/mixer/set/system/inputCount", [2.0]))
            self.assertEqual((m2.address, m2.args), ("/mixer/config/changed", []))
        d = self.config(a)
        self.assertEqual(d["zones"]["inputChannel"]["count"], 2)
        self.assertEqual((d["zones"]["inputMatrix"]["rows"], d["zones"]["inputMatrix"]["cols"]), (2, 4))
        self.assertEqual(d["zones"]["busMatrix"], {"rows": 4, "cols": 4, "modules": ["level"]})
        self.assertNotIn("inputMatrix/3_3/level", d["values"])
        self.assertEqual(d["values"]["system/inputCount"], 2.0)
        for tail in ("inputChannel/2/level", "inputChannel/3/source", "inputMatrix/3_0/level"):
            a.send_message(f"/mixer/get/{tail}")
            self.error(a, tail)
        self.assertEqual(self.echoes(a, "/mixer/set/system/busCount", 3),
                         [("set/system/busCount", 3.0), ("config/changed", [])])
        d = self.config(a)
        self.assertEqual((d["zones"]["busChannel"]["count"], d["zones"]["inputMatrix"]["cols"],
                          d["zones"]["busMatrix"]["rows"], d["zones"]["busMatrix"]["cols"]), (3, 3, 3, 4))
        self.assertEqual(self.echoes(a, "/mixer/set/system/outputCount", 1),
                         [("set/system/outputCount", 1.0), ("config/changed", [])])
        self.assertEqual(self.config(a)["zones"]["busMatrix"]["cols"], 1)

    def test_dyn_key_offers_the_channels_shown_by_their_hardware_numbers(self):
        """Dynamics step C (sec. 11.2): dyn_key's options follow the counts
        like source's, each channel keeping its number, so a stored key
        keeps its meaning; a hidden channel can't be chosen."""
        a = self.tcp()
        def key(d):
            m = d["modules"]["dyn_key"]
            return list(zip(m["options"], m["optionLabels"]))
        self.assertEqual(key(self.config(a)), [(0.0, "Self")] + [(float(c), f"Input {c}") for c in range(1, 5)]
                         + [(float(4 + b), f"Bus {b}") for b in range(1, 5)])
        for ch in (0, 1):                                            # slots dyn:0, dyn:1
            self.echoes(a, f"/mixer/set/inputChannel/{ch}/inserts", "dyn")
        self.assertEqual(self.echoes(a, "/mixer/set/dyn/0/dyn_key", 6.0), [("set/dyn/0/dyn_key", 6.0)])  # Bus 2
        self.echoes(a, "/mixer/set/system/inputCount", 2)
        self.echoes(a, "/mixer/set/system/busCount", 1)
        d = self.config(a)
        self.assertEqual(key(d), [(0.0, "Self"), (1.0, "Input 1"), (2.0, "Input 2"), (5.0, "Bus 1")])
        self.assertEqual(d["values"]["dyn/0/dyn_key"], 6.0)          # kept, though Bus 2 is hidden now
        self.assertFalse(d["modules"]["dyn_key"].get("linked", False))   # absent = not linked
        self.assertEqual(self.echoes(a, "/mixer/set/dyn/1/dyn_key", 5.0), [("set/dyn/1/dyn_key", 5.0)])  # Bus 1
        a.send_message("/mixer/set/dyn/1/dyn_key", [3.0])           # Input 3: hidden
        self.error(a, "dyn/1/dyn_key")
        self.echoes(a, "/mixer/set/system/inputCount", 4)
        self.assertEqual(key(self.config(a))[3], (3.0, "Input 3"))

    def test_an_unchanged_or_clamped_count_and_wrong_kinds(self):
        a = self.tcp()
        self.assertEqual(self.echoes(a, "/mixer/set/system/busCount", 4),
                         [("set/system/busCount", 4.0)])                       # no change: no config/changed
        self.assertEqual(self.echoes(a, "/mixer/set/system/busCount", 99),
                         [("set/system/busCount", 4.0)])                       # clamped to the hardware's
        self.assertEqual(self.echoes(a, "/mixer/set/system/busCount", 0),
                         [("set/system/busCount", 1.0), ("config/changed", [])])
        a.send_message("/mixer/set/system/busCount", ["two"])
        self.error(a, "system/busCount")

    def test_hidden_channels_keep_their_values(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/outputChannel/3/level", -6.0)
        self.roundtrip(a, "/mixer/set/outputChannel/3/name", "Wedge")
        self.roundtrip(a, "/mixer/set/busMatrix/2_3/level", -3.0)
        self.echoes(a, "/mixer/set/system/outputCount", 2)
        self.echoes(a, "/mixer/set/system/outputCount", 4)
        self.assertEqual((self.get(a, "outputChannel/3/level"), self.get(a, "outputChannel/3/name"),
                          self.get(a, "busMatrix/2_3/level")), (-6.0, "Wedge", -3.0))

    def test_a_hidden_channel_loses_its_destination_quietly(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", 9.0)
        self.echoes(a, "/mixer/set/system/outputCount", 3)
        self.assertEqual(self.echoes(a, "/mixer/set/outputChannel/0/destination", 9),
                         [("set/outputChannel/0/destination", 9.0)])          # no echo for the hidden one
        self.echoes(a, "/mixer/set/system/outputCount", 4)
        self.assertEqual(self.get(a, "outputChannel/3/destination"), 0.0)

    def test_a_recall_takes_a_hidden_destination_quietly_too(self):
        a = self.tcp()
        self.roundtrip(a, "/mixer/set/outputChannel/3/destination", 9.0)
        self.echoes(a, "/mixer/set/system/outputCount", 3)
        doc = {"snapshotVersion": 1, "values": {"outputChannel/0/destination": 9.0}}
        a.send_message("/mixer/snapshot/apply", [json.dumps(doc)])
        self.assertEqual(self.drain(a), [("set/outputChannel/0/destination", 9.0),
                                         ("snapshot/loaded", ["", 1, 0])])   # nothing for output 3
        self.echoes(a, "/mixer/set/system/outputCount", 4)
        self.assertEqual(self.get(a, "outputChannel/3/destination"), 0.0)

    def test_groups_and_snapshots_see_only_the_shown_channels(self):
        a = self.tcp()
        for ch in (0, 3):
            self.roundtrip(a, f"/mixer/set/inputChannel/{ch}/vgroup", 1)
        a.send_message("/mixer/snapshot/save", ["Four"])
        a.read_message()
        self.echoes(a, "/mixer/set/system/inputCount", 2)
        self.assertEqual(self.echoes(a, "/mixer/set/inputChannel/0/level", -5.0),
                         [("set/inputChannel/0/level", -5.0)])                # 3 is hidden: not linked
        a.send_message("/mixer/snapshot/fetch")
        live = json.loads(a.read_message().args[1])["values"]
        self.assertNotIn("inputChannel/3/level", live)
        self.assertNotIn("inputMatrix/2_0/level", live)
        self.assertNotIn("system/inputCount", live)                          # counts aren't in snapshots
        a.send_message("/mixer/snapshot/load", ["Four"])
        sets = self.drain(a)
        self.assertEqual(sets[-1][0], "snapshot/loaded")
        self.assertEqual(sets[-1][1][2], 2 * 6 + 2 * 4)    # skipped: 2 hidden inputs x 6 modules (LF8: + inserts; D1: + color), 2 x 4 crosspoints
        self.assertNotIn("set/inputChannel/3/level", dict(sets[:-1]))
        self.echoes(a, "/mixer/set/system/inputCount", 4)
        self.assertEqual(self.get(a, "inputChannel/3/level"), 0.0)           # untouched while hidden


class ChannelCountsFromState(Phase15Case):
    """Counts are kept across a power cycle like any setting."""

    STATE = {"system": {"deviceName": "mixer", "outputCount": 2.0}}

    def test_stored_counts_shape_the_config(self):
        d = self.config(self.tcp())
        self.assertEqual(d["zones"]["outputChannel"]["count"], 2)
        self.assertEqual(d["zones"]["busMatrix"]["cols"], 2)


class NoPatch(Phase15Case):
    """A bitstream from before Phase 15 (simulated: --no-patch): no patch
    modules, no counts, channel k is I/O port k (and, older than LF8, no inserts)."""

    SERVER_ARGS = ["--no-patch", "--no-inserts"]

    def test_no_patch_and_no_counts(self):
        a = self.tcp()
        d = self.config(a)
        self.assertEqual(d["zones"]["inputChannel"]["modules"], ["level", "vgroup", "name", "color"])
        self.assertNotIn("source", d["modules"])
        self.assertNotIn("inputCount", d["system"])
        a.send_message("/mixer/set/system/inputCount", [2])
        self.error(a, "system/inputCount")
        a.send_message("/mixer/get/outputChannel/0/destination")
        self.error(a, "outputChannel/0/destination")


class FakePatchHW:
    """Records what a PatchPart writes (mixer_hw.PatchHW.set_entries)."""

    def __init__(self, ports=20):
        self.ports, self.banks = ports, []

    def set_entries(self, entries):
        self.banks.append(dict(entries))
        return {c: (v if 0 <= v <= self.ports else 0) for c, v in entries.items()}

    def status(self):
        return "fake"


class PatchInProcess(unittest.TestCase):
    """Phase 15: the patch and the hidden-channel rule at the hardware."""

    OPTIONS = [(i, f"P{i}") for i in range(1, 21)]    # endpoint i on port i

    def setUp(self):
        import osc_mixer_server as srv
        from mixer_state import MixerState
        self.srv = srv
        self.state = MixerState("mixer", None, log=lambda m: None)
        srv.log = lambda m: None

    def channel(self, zone, n=4):
        g, p = FakeGainHW(), FakePatchHW()
        module = self.srv.PATCH_MODULES.get(zone)
        b = self.srv.GainBackend(zone, g, n, max_db=6.0,
                                 patch=self.srv.PatchPart(module, p, self.OPTIONS, port=int) if module else None,
                                 hide=self.srv.HIDE[zone])
        return b, g, p

    def test_blank_slate_push_and_stored_entries(self):
        b, g, p = self.channel("inputChannel")
        self.state.set("inputChannel/2/source", 13.0)
        self.state.set("inputChannel/3/source", 99.0)                 # an endpoint this mixer lacks
        b.seed_and_push(self.state)
        self.assertEqual(p.banks, [{0: 0, 1: 0, 2: 13, 3: 0}])      # one table, one COMMIT
        self.assertEqual(g.banks, [{0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}])

    def test_hidden_channels_get_the_silent_value_but_keep_their_own(self):
        b, g, p = self.channel("outputChannel")
        for ch in range(4):
            self.state.set(f"outputChannel/{ch}/destination", float(ch + 5))
        b.set_count(2, self.state)
        self.assertEqual(p.banks[-1], {0: 5, 1: 6, 2: 0, 3: 0})
        self.assertEqual(g.banks, [])                                # outputs hide by destination
        got = b.apply_many({("3", "destination"): 11.0, ("1", "destination"): 12.0})
        self.assertEqual(p.banks[-1], {3: 0, 1: 12})                 # hidden: None at the hardware
        self.assertEqual(got, {("3", "destination"): 11.0, ("1", "destination"): 12.0})
        self.assertEqual(b.describe()[0].count, 2)
        b.set_count(4, self.state)
        self.assertEqual(p.banks[-1], {0: 5, 1: 6, 2: 7, 3: 8})      # back as stored

    def test_hidden_buses_are_off_at_the_hardware(self):
        b, g, _p = self.channel("busChannel")
        self.state.set("busChannel/3/level", -6.0)
        b.set_count(3, self.state)
        self.assertEqual(g.banks[-1], {0: 0.0, 1: 0.0, 2: 0.0, 3: -90.0})
        self.assertEqual(b.apply("3", "level", -2.0), -2.0)           # stored as asked ...
        self.assertEqual(g.writes[-1], (3, -90.0))                   # ... silent at the hardware
        self.assertEqual(b.describe()[0].modules, ("level", "vgroup", "name", "color"))

    def test_simulated_backends_have_the_patch_unless_told(self):
        backends = self.srv.build_backends(False, 4)
        self.assertEqual(backends["inputChannel"].describe()[0].modules,
                         ("level", "source", "vgroup", "name", "color"))
        self.assertEqual(backends["outputChannel"].patch.module, "destination")
        self.assertIn("inputCount", self.srv.system_settings(backends))
        plain = self.srv.build_backends(False, 4, patch=False)
        self.assertIsNone(plain["inputChannel"].patch)
        self.assertNotIn("inputCount", self.srv.system_settings(plain))

    def test_patch_module_labels(self):
        spec = self.srv.patch_module([(1, "A"), (5, "B")])
        self.assertEqual(spec.describe(), {"type": "enum", "default": 0.0, "group": "patch",
                                           "options": [0.0, 1.0, 5.0],
                                           "optionLabels": ["None", "A", "B"]})


class Inserts(Phase15Case):
    """LF8 (docs/inserts_controller_spec_2026-10-31.md): the `inserts` string
    on the channel zones, the gain pool's zone, virtual groups, refusals,
    snapshots. The simulator: K 8, 32 gain slots."""

    def ins(self, link, zone, ch, text):
        return self.echoes(link, f"/mixer/set/{zone}/{ch}/inserts", text)

    def test_add_front_and_end_echo_canonical_and_new_slot_parameters(self):
        a, b = self.pair()
        self.assertEqual(self.ins(a, "inputChannel", 0, "gain"),
                         [("set/inputChannel/0/inserts", "gain:0"), ("set/gain/0/gain_level", 0.0)])
        self.assertEqual(self.drain(b), [("set/inputChannel/0/inserts", "gain:0"),
                                         ("set/gain/0/gain_level", 0.0)])     # every controller
        self.assertEqual(self.ins(a, "inputChannel", 0, "gain   gain:0 gain"),
                         [("set/inputChannel/0/inserts", "gain:1 gain:0 gain:2"),
                          ("set/gain/1/gain_level", 0.0), ("set/gain/2/gain_level", 0.0)])
        self.assertEqual(self.get(a, "inputChannel/0/inserts"), "gain:1 gain:0 gain:2")
        self.assertEqual(self.config(a)["values"]["inputChannel/0/inserts"], "gain:1 gain:0 gain:2")

    def test_reorder_remove_and_the_freed_slot_starts_clean(self):
        a = self.tcp()
        self.ins(a, "busChannel", 3, "gain gain")
        self.assertEqual(self.echoes(a, "/mixer/set/gain/0/gain_level", -6.0), [("set/gain/0/gain_level", -6.0)])
        self.assertEqual(self.ins(a, "busChannel", 3, "gain:1 gain:0"),
                         [("set/busChannel/3/inserts", "gain:1 gain:0")])     # no new slot: nothing more
        self.assertEqual(self.get(a, "gain/0/gain_level"), -6.0)
        self.assertEqual(self.ins(a, "busChannel", 3, "gain:1"), [("set/busChannel/3/inserts", "gain:1")])
        a.send_message("/mixer/get/gain/0/gain_level")                       # freed
        self.assertEqual(self.error(a, "gain/0/gain_level"), "gain:0 isn't inserted on any channel")
        self.assertEqual(self.ins(a, "outputChannel", 0, "gain"),
                         [("set/outputChannel/0/inserts", "gain:0"), ("set/gain/0/gain_level", 0.0)])
        self.assertEqual(self.ins(a, "busChannel", 3, ""), [("set/busChannel/3/inserts", "")])
        self.assertNotIn("busChannel/3/inserts", self.config(a)["values"])     # sparse: "" is the default

    def test_refusals_change_nothing_and_answer_only_the_requester(self):
        a, b = self.pair()
        self.ins(a, "inputChannel", 1, "gain")
        self.drain(b)
        for text, reason in (("reverb", "no insert type 'reverb'"), ("gain:", "is not"), ("gain:32", "slots 0..31"),
                             ("gain:0 gain:0", "twice"), ("gain:5", "free"), (" ".join(["gain"] * 9), "at most 8")):
            a.send_message("/mixer/set/inputChannel/0/inserts", [text])
            self.assertIn(reason, self.error(a, "inputChannel/0/inserts"), text)
        a.send_message("/mixer/set/inputChannel/0/inserts", ["gain:0"])
        self.assertIn("on inputChannel/1", self.error(a, "inputChannel/0/inserts"))
        a.send_message("/mixer/set/inputChannel/0/inserts", [3.0])
        self.assertEqual(self.error(a, "inputChannel/0/inserts"), "expected a string")
        self.assertEqual(self.get(a, "inputChannel/0/inserts"), "")
        self.assertEqual(self.drain(b), [])

    def test_no_free_slot_is_an_error_to_the_requester(self):
        a, b = self.pair()
        for ch in range(4):
            self.ins(a, "inputChannel", ch, " ".join(["gain"] * 8))          # 4 x 8 = all 32
        self.drain(b)
        a.send_message("/mixer/set/busChannel/0/inserts", ["gain"])
        self.assertEqual(self.error(a, "busChannel/0/inserts"), "no free gain slot")
        self.assertEqual(self.drain(b), [])
        self.assertEqual(self.get(a, "busChannel/0/inserts"), "")

    def test_a_free_slots_parameters_are_refused(self):
        a = self.tcp()
        a.send_message("/mixer/set/gain/5/gain_level", [-3.0])
        self.assertEqual(self.error(a, "gain/5/gain_level"), "gain:5 isn't inserted on any channel")
        a.send_message("/mixer/get/gain/5/gain_level")
        self.assertEqual(self.error(a, "gain/5/gain_level"), "gain:5 isn't inserted on any channel")
        a.send_message("/mixer/set/gain/32/gain_level", [-3.0])
        self.assertIn("no index", self.error(a, "gain/32/gain_level"))

    def test_groups_link_the_structure_and_the_parameters(self):
        a = self.tcp()
        for ch in (0, 2):
            self.echoes(a, f"/mixer/set/inputChannel/{ch}/vgroup", 1)
        self.assertEqual(self.ins(a, "inputChannel", 2, "gain gain"),
                         [("set/inputChannel/2/inserts", "gain:0 gain:1"),   # the requested one first
                          ("set/inputChannel/0/inserts", "gain:2 gain:3"),
                          ("set/gain/0/gain_level", 0.0), ("set/gain/1/gain_level", 0.0),
                          ("set/gain/2/gain_level", 0.0), ("set/gain/3/gain_level", 0.0)])
        self.assertEqual(self.echoes(a, "/mixer/set/gain/1/gain_level", -4.0),
                         [("set/gain/1/gain_level", -4.0), ("set/gain/3/gain_level", -4.0)])
        # from the other member: keep position 1, add a new one in front
        self.assertEqual(self.ins(a, "inputChannel", 0, "gain gain:3"),
                         [("set/inputChannel/0/inserts", "gain:4 gain:3"),
                          ("set/inputChannel/2/inserts", "gain:5 gain:1"),
                          ("set/gain/4/gain_level", 0.0), ("set/gain/5/gain_level", 0.0)])
        self.assertEqual(self.get(a, "gain/1/gain_level"), -4.0)
        a.send_message("/mixer/get/gain/0/gain_level")
        self.assertIn("isn't inserted", self.error(a, "gain/0/gain_level"))
        self.echoes(a, "/mixer/set/inputChannel/2/vgroup", 0)                  # leaving changes nothing
        self.assertEqual(self.echoes(a, "/mixer/set/gain/1/gain_level", -1.0), [("set/gain/1/gain_level", -1.0)])

    def test_a_member_out_of_step_takes_the_requesters_parameters(self):
        a = self.tcp()
        self.ins(a, "outputChannel", 1, "gain")                                # gain:0, alone
        self.echoes(a, "/mixer/set/gain/0/gain_level", -7.0)
        for ch in (1, 3):                                                      # 3 joins, with no inserts
            self.echoes(a, f"/mixer/set/outputChannel/{ch}/vgroup", 2)
        self.assertEqual(self.ins(a, "outputChannel", 1, "gain:0"),            # the same chain, re-sent
                         [("set/outputChannel/1/inserts", "gain:0"),
                          ("set/outputChannel/3/inserts", "gain:1"),
                          ("set/gain/1/gain_level", -7.0)])                    # brought together

    def test_a_group_needs_a_slot_for_every_member(self):
        a = self.tcp()
        for ch in range(3):
            self.ins(a, "outputChannel", ch, " ".join(["gain"] * 8))         # 24 used
        self.ins(a, "outputChannel", 3, " ".join(["gain"] * 7))              # 31 used
        for ch in (0, 1):
            self.echoes(a, f"/mixer/set/busChannel/{ch}/vgroup", 7)
        a.send_message("/mixer/set/busChannel/1/inserts", ["gain"])
        self.assertEqual(self.error(a, "busChannel/1/inserts"), "no free gain slot (the group needs 2, 1 free)")
        self.assertEqual(self.get(a, "busChannel/0/inserts"), "")

    def test_udp_sets_apply_and_are_never_answered(self):
        a, u = self.tcp(), self.udp()
        self.get(a, "inputChannel/0/level")
        u.send_message("/mixer/set/outputChannel/2/inserts", ["gain"])
        self.assertEqual(a.read_message().address, "/mixer/set/outputChannel/2/inserts")
        self.assertEqual(self.drain(a), [("set/gain/0/gain_level", 0.0)])
        u.send_message("/mixer/set/outputChannel/2/inserts", ["nope"])
        time.sleep(0.3)
        self.assertEqual(self.get(a, "outputChannel/2/inserts"), "gain:0")
        self.assertIn("refused outputChannel/2/inserts", self.log())

    def test_snapshots_carry_chains_and_used_slots_only(self):
        a = self.tcp()
        self.ins(a, "busChannel", 1, "gain gain")
        self.echoes(a, "/mixer/set/gain/1/gain_level", -9.0)
        a.send_message("/mixer/snapshot/save", ["Ins"])
        a.read_message()
        a.send_message("/mixer/snapshot/fetch")
        values = json.loads(a.read_message().args[1])["values"]
        self.assertEqual(values["busChannel/1/inserts"], "gain:0 gain:1")
        self.assertEqual({k for k in values if k.startswith("gain/")}, {"gain/0/gain_level", "gain/1/gain_level"})
        self.ins(a, "busChannel", 1, "")
        self.ins(a, "inputChannel", 0, "gain")                                 # takes gain:0
        a.send_message("/mixer/snapshot/load", ["Ins"])
        sets = dict(self.drain(a)[:-1])
        self.assertEqual(sets["set/busChannel/1/inserts"], "gain:0 gain:1")
        self.assertEqual(sets["set/inputChannel/0/inserts"], "")
        self.assertEqual(self.get(a, "gain/1/gain_level"), -9.0)

    def test_a_recall_whose_slots_collide_is_refused(self):
        a = self.tcp()
        doc = {"snapshotVersion": 1, "values": {"inputChannel/0/inserts": "gain:3",
                                                "busChannel/2/inserts": "gain:3"}}
        a.send_message("/mixer/snapshot/apply", [json.dumps(doc)])
        self.assertIn("gain:3 is on both", self.error(a, "snapshot/apply"))
        doc = {"snapshotVersion": 1, "values": {"inputChannel/0/inserts": "gain"}}
        a.send_message("/mixer/snapshot/apply", [json.dumps(doc)])
        self.assertIn("must name their slots", self.error(a, "snapshot/apply"))
        self.assertEqual(self.get(a, "inputChannel/0/inserts"), "")


class EqInserts(Phase15Case):
    """The EQ (2026-11-17): the second insert type, 41 modules per slot,
    defaults = flat; generic insert rules (slots, groups, snapshots) apply."""

    def test_insert_echoes_all_41_parameters_at_their_defaults(self):
        a = self.tcp()
        sets = self.echoes(a, "/mixer/set/busChannel/1/inserts", "eq")
        self.assertEqual(sets[0], ("set/busChannel/1/inserts", "eq:0"))
        params = dict(sets[1:])
        self.assertEqual(len(params), 41)
        self.assertEqual([p for p, _v in sets[1:]], [f"set/eq/0/{m}" for m in EQ_MODULES])   # module order
        self.assertEqual((params["set/eq/0/eq_on"], params["set/eq/0/eq_band1_freq"],
                          params["set/eq/0/eq_band8_freq"], params["set/eq/0/eq_band4_q"]),
                         (1.0, 30.0, 15000.0, 1.0))

    def test_band_parameters_set_clamp_store_and_refuse_a_free_slot(self):
        a = self.tcp()
        self.echoes(a, "/mixer/set/inputChannel/2/inserts", "gain eq")
        self.assertEqual(self.echoes(a, "/mixer/set/eq/0/eq_band3_gain", 30.0),
                         [("set/eq/0/eq_band3_gain", 15.0)])                    # clamped
        self.assertEqual(self.echoes(a, "/mixer/set/eq/0/eq_band3_type", 2.0),
                         [("set/eq/0/eq_band3_type", 2.0)])
        a.send_message("/mixer/set/eq/0/eq_band3_type", [7.0])
        self.assertIn("not one of", self.error(a, "eq/0/eq_band3_type"))
        self.assertEqual(self.config(a)["values"]["eq/0/eq_band3_gain"], 15.0)
        a.send_message("/mixer/set/eq/1/eq_on", [0.0])
        self.assertEqual(self.error(a, "eq/1/eq_on"), "eq:1 isn't inserted on any channel")

    def test_grouped_channels_link_band_parameters(self):
        a = self.tcp()
        for ch in (0, 1):
            self.echoes(a, f"/mixer/set/outputChannel/{ch}/vgroup", 3)
        self.echoes(a, "/mixer/set/outputChannel/0/inserts", "eq")
        self.assertEqual(self.get(a, "outputChannel/1/inserts"), "eq:1")
        self.assertEqual(self.echoes(a, "/mixer/set/eq/1/eq_band2_freq", 120.0),
                         [("set/eq/1/eq_band2_freq", 120.0), ("set/eq/0/eq_band2_freq", 120.0)])

    def test_snapshot_round_trip(self):
        a = self.tcp()
        self.echoes(a, "/mixer/set/busChannel/0/inserts", "eq")
        self.echoes(a, "/mixer/set/eq/0/eq_band5_type", 1.0)
        a.send_message("/mixer/snapshot/save", ["EQ"])
        a.read_message()
        self.echoes(a, "/mixer/set/eq/0/eq_band5_type", 3.0)
        a.send_message("/mixer/snapshot/load", ["EQ"])
        self.drain(a)
        self.assertEqual(self.get(a, "eq/0/eq_band5_type"), 1.0)


class InsertsFromState(Phase15Case):
    """Chains and slot parameters across a power cycle; a stored chain that
    can't hold (a slot two channels claim) loses the later claim."""

    STATE = {"system": {"deviceName": "mixer"},
             "inputChannel": {"0": {"inserts": "gain:3  gain:7"}},
             "busChannel": {"1": {"inserts": "gain:7"}},
             "gain": {"3": {"gain_level": -3.0}, "9": {"gain_level": -12.0}}}

    def test_restored_canonical_and_cleaned(self):
        a = self.tcp()
        self.assertEqual(self.get(a, "inputChannel/0/inserts"), "gain:3 gain:7")
        self.assertEqual(self.get(a, "busChannel/1/inserts"), "")
        self.assertEqual(self.get(a, "gain/3/gain_level"), -3.0)
        values = self.config(a)["values"]
        self.assertNotIn("gain/9/gain_level", values)                        # a free slot: back to identity
        self.assertIn("dropped", self.log())


class NoInserts(Phase15Case):
    SERVER_ARGS = ["--no-inserts"]

    def test_no_pools_no_module_no_capability(self):
        d = self.config(self.tcp())
        self.assertNotIn("gain", d["zones"])
        self.assertNotIn("inserts", d["zones"]["busChannel"]["modules"])
        self.assertNotIn("inserts", d)
        self.assertEqual(d["capabilities"], ["snapshots", "devices"])


class FakeRouterHW:
    def __init__(self, log):
        self.log, self.n = log, 0

    def set_tables(self, words):
        self.log.append(("tables", dict(words)))
        self.n += 1

    def commits(self):
        return self.n


class FakeLevelHW:
    def __init__(self, log, zone):
        self.log, self.zone = log, zone

    def set_db(self, ch, db):
        self.log.append(("level", self.zone, ch, db))
        return db

    def set_bank_db(self, levels):
        self.log.append(("levels", self.zone, dict(levels)))
        return dict(levels)


class FakePoolDriver:
    def __init__(self, log):
        self.log = log

    def write(self, params):
        self.log.append(("pool", {s: dict(m) for s, m in params.items()}))
        return params


class InsertWorkerOrder(unittest.TestCase):
    """The worker's steps on fake hardware: a reorder dips before the tables
    and restores after; a front add keeps the new slot at identity until the
    tables switch (a set meanwhile reaches the hardware only then)."""

    def setUp(self):
        import osc_mixer_server as srv
        from mixer_state import MixerState
        self.srv, self.log = srv, []
        srv.log = lambda m: None
        srv.FADE_S = 0.0
        self.state = MixerState("mixer", None, log=lambda m: None)
        srv.BACKENDS.clear()
        for z in srv.LEVEL_ZONES:
            srv.BACKENDS[z] = srv.GainBackend(z, FakeLevelHW(self.log, z), 4, max_db=6.0)
        pt = srv.gain_pool_type(8, 6.0)
        srv.BACKENDS["gain"] = srv.PoolBackend(pt, FakePoolDriver(self.log))
        srv.BACKENDS["gain"].state = self.state
        srv.INSERTS = srv.mixer_inserts.Inserts(3, {"gain": pt}, {z: 4 for z in srv.LEVEL_ZONES})
        self.worker = srv.InsertWorker(FakeRouterHW(self.log), srv.BACKENDS)
        self.worker.state = self.state

    def tearDown(self):
        self.srv.BACKENDS.clear()
        self.srv.INSERTS = None

    def edit(self, zone, ch, text):
        x = self.srv.INSERTS
        res = x.resolve(zone, ch, text, [ch])
        x.commit(res)
        for t, s in res.added:
            self.srv.BACKENDS[t].pending.add(s)
        return x.plan(res)

    def test_reorder_dips_then_tables_then_restores(self):
        self.worker.execute(self.edit("busChannel", 1, "gain gain"))
        self.state.set("busChannel/1/level", -5.0)
        del self.log[:]
        self.worker.execute(self.edit("busChannel", 1, "gain:1 gain:0"))
        kinds = [e[0] for e in self.log]
        self.assertEqual(kinds, ["level", "tables", "level"])
        self.assertEqual(self.log[0], ("level", "busChannel", 1, -90.0))
        self.assertEqual(self.log[2], ("level", "busChannel", 1, -5.0))
        self.assertEqual(self.srv.BACKENDS["busChannel"].dipped, set())

    def test_front_add_keeps_the_new_slot_at_identity_until_switched_in(self):
        plan = self.edit("inputChannel", 0, "gain")
        pb = self.srv.BACKENDS["gain"]
        pb.apply_many({("0", "gain_level"): -6.0})                 # a set before the worker ran
        self.state.set("gain/0/gain_level", -6.0)
        self.assertEqual(self.log, [])                             # pending: not in the hardware
        self.worker.execute(plan)
        self.assertEqual([e[0] for e in self.log], ["tables", "pool"])
        self.assertEqual(self.log[1], ("pool", {0: {"gain_level": -6.0}}))   # the stored value, after the switch
        self.assertEqual(pb.pending, set())


if __name__ == "__main__":
    unittest.main()
