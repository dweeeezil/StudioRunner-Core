#!/usr/bin/env python3
"""
Tests for avdecc_probe.py's dump (D2 step 0, discovery proposal sec. 14.6),
against our own entity (avdecc_entity.Entity) through a stand-in for the raw
socket. No network, no root: runs anywhere.

    python3 -m unittest -v test_avdecc_probe          (from tools/)
"""

import collections
import json
import struct
import time
import unittest
from unittest import mock

import avdecc_model as M
import avdecc_pdu as P
import avdecc_probe as probe
from avdecc_entity import Entity

EID = 0x00183EFFFE050648
MAC = bytes.fromhex("00183e050648")
PROBE_MAC = bytes.fromhex("020000c0ffee")
OUTGOING = 4

READS = {P.CMD[c] for c in P.CMD if c == "READ_DESCRIPTOR" or c.startswith("GET_")}
ACMP_READS = {P.ACMP["GET_RX_STATE_COMMAND"], P.ACMP["GET_TX_STATE_COMMAND"]}


class Net:
    """The probe's socket, wired to one Entity. drop(pdu) -> True: the entity
    never sees that frame (an entity that doesn't answer it)."""

    def __init__(self, drop=lambda pdu: False, in_progress=lambda pdu: False, model=M.Model):
        self.rx = collections.deque()
        self.sent = []                       # every PDU the probe sent
        self.drop, self.in_progress = drop, in_progress
        self.m = model(EID, 0x00183E0000000001, MAC, entity_name="Test entity")
        self.e = Entity(self.m, tx_stream_id=0x00183E0506480000,
                        tx_dest_mac=bytes.fromhex("91e0f000fe00"), vlan_id=2,
                        send=self.from_entity, on_listener=lambda b: None,
                        on_format=lambda d, f: None, log=lambda s: None)
        self.e.start(0.0)
        self.rx.clear()                      # its first announcement: nobody listening yet

    def from_entity(self, dst, pdu):
        if pdu[0] == P.SUBTYPE_AECP and self.in_progress(pdu):
            d = P.unpack_aecp(pdu)
            early = bytearray(pdu)
            early[2] = (early[2] & 0x07) | (probe.AEM_IN_PROGRESS << 3)   # status bits
            self.rx.append(P.eth_frame(dst, MAC, bytes(early)))
            assert P.unpack_aecp(bytes(early))["status"] == probe.AEM_IN_PROGRESS, d
        self.rx.append(P.eth_frame(dst, MAC, pdu))

    # the socket
    def send(self, frame):
        pdu = frame[14:]
        self.sent.append(pdu)
        self.rx.append(frame)                # AF_PACKET shows our own frames too
        if not self.drop(pdu):
            self.e.handle(frame[6:12], pdu, time.monotonic())

    def recvfrom(self, n):
        frame = self.rx.popleft()
        own = frame[6:12] == PROBE_MAC
        return frame, ("end0", P.AVTP_ETHERTYPE, OUTGOING if own else 0, 1, frame[6:12])

    def select(self, r, w, x, timeout):
        if self.rx:
            return r, [], []
        time.sleep(min(timeout, 0.01))
        return [], [], []


def dump(net, timeout=0.05):
    p = probe.Probe("end0", sock=net, mac=PROBE_MAC)
    with mock.patch.object(probe.select, "select", net.select), \
            mock.patch.object(probe.Dumper, "__init__", wrap_init(timeout)):
        with mock.patch.object(probe.Probe, "discover", fast_discover):
            return probe.cmd_dump(p, [], lambda s: None)


def wrap_init(timeout):
    real = probe.Dumper.__init__

    def init(self, *a, **kw):
        real(self, *a, **kw)
        self.timeout = timeout
    return init


real_discover = probe.Probe.discover


def fast_discover(self, timeout=2.0):
    return real_discover(self, 0.2)


def by_key(entity):
    return {(d["type"], d["index"]): d for d in entity["descriptors"]}


class Dump(unittest.TestCase):
    def test_every_descriptor_of_the_model_byte_for_byte(self):
        net = Net()
        out = dump(net)
        json.loads(json.dumps(out))                          # JSON all the way down
        (e,) = out["entities"]
        self.assertEqual((e["entity_id"], e["mac"]), (f"{EID:016x}", P.mac_str(MAC)))
        self.assertEqual(e["adp"]["entity_id"], EID)
        got = by_key(e)
        want = [(M.ENTITY, 0), (M.CONFIGURATION, 0), (M.AUDIO_UNIT, 0), (M.STREAM_INPUT, 0),
                (M.STREAM_OUTPUT, 0), (M.AVB_INTERFACE, 0), (M.CLOCK_SOURCE, 0), (M.LOCALE, 0),
                (M.STRINGS, 0), (M.CLOCK_DOMAIN, 0), (M.STREAM_PORT_INPUT, 0),
                (M.STREAM_PORT_OUTPUT, 0), (M.AUDIO_MAP, 0), (M.AUDIO_MAP, 1)] + \
               [(M.AUDIO_CLUSTER, i) for i in range(2 * net.m.CHANNELS)]
        self.assertEqual(sorted(got), sorted(want))
        for (t, i), d in got.items():
            self.assertEqual((d["status"], bytes.fromhex(d["hex"])), (0, net.m.descriptor(t, i)),
                             (hex(t), i))
        cmds = {(c["command"], c["payload"][:8]): c["status"] for c in e["commands"]}
        self.assertEqual(cmds[("GET_CLOCK_SOURCE", "00240000")], 0)
        self.assertEqual(cmds[("GET_STREAM_FORMAT", "00050000")], 0)
        self.assertEqual(sorted(a["command"] for a in e["acmp"]),
                         ["GET_RX_STATE_COMMAND", "GET_TX_STATE_COMMAND"])
        self.assertTrue(all(a["response"] is not None for a in e["acmp"]))

    def test_unanswered_requests_are_marked_and_the_rest_is_dumped(self):
        def no_maps(pdu):
            if pdu[0] != P.SUBTYPE_AECP:
                return False
            d = P.unpack_aecp(pdu)
            return d["command_type"] == P.CMD["READ_DESCRIPTOR"] and \
                struct.unpack_from(">H", d["payload"], 4)[0] == M.AUDIO_MAP
        (e,) = dump(Net(drop=no_maps))["entities"]
        got = by_key(e)
        self.assertEqual((got[(M.AUDIO_MAP, 0)]["status"], got[(M.AUDIO_MAP, 0)]["hex"]), (None, None))
        self.assertEqual(got[(M.AUDIO_CLUSTER, 15)]["status"], 0)
        self.assertTrue(e["commands"] and e["acmp"])

    def test_a_clock_source_only_the_clock_domain_names(self):
        class Quiet(M.Model):
            TOP_LEVEL = tuple(t for t in M.Model.TOP_LEVEL if t[0] != M.CLOCK_SOURCE)
        (e,) = dump(Net(model=Quiet))["entities"]
        self.assertEqual(by_key(e)[(M.CLOCK_SOURCE, 0)]["status"], 0)

    def test_in_progress_then_the_final_response(self):
        def entity_first(pdu):
            d = P.unpack_aecp(pdu)
            return d["command_type"] == P.CMD["READ_DESCRIPTOR"] and \
                struct.unpack_from(">H", d["payload"], 4)[0] == M.ENTITY
        (e,) = dump(Net(in_progress=entity_first))["entities"]
        self.assertEqual(by_key(e)[(M.ENTITY, 0)]["status"], 0)
        self.assertGreater(len(e["descriptors"]), 20)

    def test_it_only_reads(self):
        net = Net()
        dump(net)
        aem = [P.unpack_aecp(p)["command_type"] for p in net.sent if p[0] == P.SUBTYPE_AECP]
        acmp = [P.unpack_acmp(p)["message_type"] for p in net.sent if p[0] == P.SUBTYPE_ACMP]
        adp = [P.unpack_adp(p)["message_type"] for p in net.sent if p[0] == P.SUBTYPE_ADP]
        self.assertTrue(aem and acmp)
        self.assertLessEqual(set(aem), READS)
        self.assertLessEqual(set(acmp), ACMP_READS)
        self.assertEqual(set(adp), {P.ADP_ENTITY_DISCOVER})

    def test_nobody_there(self):
        net = Net(drop=lambda pdu: True)
        self.assertEqual(dump(net)["entities"], [])


if __name__ == "__main__":
    unittest.main()
