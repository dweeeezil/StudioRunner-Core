#!/usr/bin/env python3
"""
Unit tests for msrp.py (Phase 10): encodings checked byte by byte against
802.1Q / mrpd's layout (written out here, independent of the encoder),
decode of multi-value vectors and LeaveAll, and the Declarer. Runs anywhere:

    python3 -m unittest -v test_msrp          (from tools/)
"""

import struct
import unittest

import msrp

SID = 0x00183E0506480000
DEST = bytes.fromhex("91e0f000fe00")


class Encoding(unittest.TestCase):
    def test_talker_value(self):
        v = msrp.talker_value(SID, DEST, 2, 168, 1, 3, 1, 500000)
        self.assertEqual(len(v), 25)
        self.assertEqual(v[:8], SID.to_bytes(8, "big"))
        self.assertEqual(v[8:14], DEST)
        self.assertEqual(struct.unpack_from(">HHH", v, 14), (2, 168, 1))
        self.assertEqual(v[20], 0x70)                  # priority 3 << 5 | rank 1 << 4
        self.assertEqual(struct.unpack_from(">I", v, 21)[0], 500000)

    def test_domain_message_bytes(self):
        pdu = msrp.encode_msrp([(msrp.DOMAIN, msrp.domain_value(6, 3, 2), msrp.JOININ, None)])
        want = (bytes([0]) +                            # ProtocolVersion
                bytes([4, 4]) + struct.pack(">H", 2 + 4 + 1 + 2) +   # type, len, list len
                struct.pack(">H", 1) + bytes([6, 3, 0, 2]) + bytes([36]) +  # 1 value, JoinIn
                b"\0\0" +                               # EndMark (vectors)
                b"\0\0")                                # EndMark (messages)
        self.assertEqual(pdu, want)

    def test_listener_four_packed(self):
        pdu = msrp.encode_msrp([(msrp.LISTENER, SID.to_bytes(8, "big"), msrp.JOININ, msrp.READY)])
        # ver, type 3, len 8, list len, header, value 8, 3pack, 4pack, endmark, endmark
        self.assertEqual(pdu[1:3], bytes([3, 8]))
        self.assertEqual(struct.unpack_from(">H", pdu, 3)[0], 2 + 8 + 1 + 1 + 2)
        self.assertEqual(pdu[5:7], b"\x00\x01")
        self.assertEqual(pdu[15], 36)                   # JoinIn
        self.assertEqual(pdu[16], 2 * 64)               # Ready in the first slot

    def test_mvrp(self):
        pdu = msrp.encode_mvrp([2])
        self.assertEqual(pdu, bytes([0, 1, 2]) + struct.pack(">HH", 1, 2) + bytes([36]) +
                         b"\0\0\0\0")

    def test_roundtrip(self):
        t = msrp.talker_value(SID, DEST, 2, 216, 1, 3, 1, 125000)
        pdu = msrp.encode_msrp([
            (msrp.DOMAIN, msrp.domain_value(), msrp.JOININ, None),
            (msrp.TALKER_ADVERTISE, t, msrp.JOININ, None),
            (msrp.LISTENER, (SID + 5).to_bytes(8, "big"), msrp.LV, msrp.READY),
        ])
        got = msrp.decode(pdu)
        self.assertEqual([(a, v, e, f) for a, lva, v, e, f in got], [
            (msrp.TALKER_ADVERTISE, t, msrp.JOININ, None),
            (msrp.LISTENER, (SID + 5).to_bytes(8, "big"), msrp.LV, msrp.READY),
            (msrp.DOMAIN, msrp.domain_value(), msrp.JOININ, None),
        ])
        self.assertFalse(any(lva for _, lva, *_ in got))
        self.assertEqual(msrp.parse_talker(t)["max_frame"], 216)

    def test_decode_multi_value_vector_and_leave_all(self):
        # 4 listener values in one vector: events JoinIn, In, Mt, Lv;
        # four-packed Ready, AskingFailed, Ready, Ignore; LeaveAll set
        first = SID.to_bytes(8, "big")
        vec = (struct.pack(">H", msrp.LVA | 4) + first +
               bytes([(1 * 6 + 2) * 6 + 4, 5 * 36]) +          # 3-packed: 1,2,4 | 5,0,0
               bytes([2 * 64 + 1 * 16 + 2 * 4 + 0]))          # 4-packed
        body = vec + b"\0\0"
        pdu = bytes([0, 3, 8]) + struct.pack(">H", len(body)) + body + b"\0\0"
        got = msrp.decode(pdu)
        self.assertEqual(len(got), 4)
        self.assertTrue(all(g[1] for g in got))                  # LeaveAll
        self.assertEqual([int.from_bytes(g[2], "big") - SID for g in got], [0, 1, 2, 3])
        self.assertEqual([g[3] for g in got], [msrp.JOININ, msrp.IN, msrp.MT, msrp.LV])
        self.assertEqual([g[4] for g in got], [msrp.READY, msrp.ASKING_FAILED, msrp.READY,
                                               msrp.IGNORE])

    def test_talker_values_increment_mac_too(self):
        t = msrp.talker_value(SID, DEST, 2, 168)
        self.assertEqual(msrp._increment(t, msrp.TALKER_ADVERTISE, 2)[8:14],
                         bytes.fromhex("91e0f000fe02"))


class Declarer(unittest.TestCase):
    def setUp(self):
        self.d = msrp.Declarer(log=lambda s: None)

    def test_declares_and_withdraws(self):
        t = msrp.talker_value(SID, DEST, 2, 168)
        self.d.set_talker(t)
        self.d.set_listener(0xAAAA)
        self.assertTrue(self.d.due(0.0))
        got = {(a, v): e for a, lva, v, e, f in msrp.decode(self.d.msrp_pdu(0.0))}
        self.assertEqual(got[(msrp.TALKER_ADVERTISE, t)], msrp.JOININ)
        self.assertEqual(got[(msrp.LISTENER, (0xAAAA).to_bytes(8, "big"))], msrp.JOININ)
        self.assertIn((msrp.DOMAIN, msrp.domain_value()), got)
        self.assertFalse(self.d.due(0.5))
        self.assertTrue(self.d.due(1.0))
        self.d.set_listener(0xBBBB)                               # rebind: old one leaves
        self.assertTrue(self.d.due(0.5))
        got = {(a, v): e for a, lva, v, e, f in msrp.decode(self.d.msrp_pdu(0.5))}
        self.assertEqual(got[(msrp.LISTENER, (0xAAAA).to_bytes(8, "big"))], msrp.LV)
        self.assertEqual(got[(msrp.LISTENER, (0xBBBB).to_bytes(8, "big"))], msrp.JOININ)
        got = {(a, v) for a, lva, v, e, f in msrp.decode(self.d.msrp_pdu(1.5))}
        self.assertNotIn((msrp.LISTENER, (0xAAAA).to_bytes(8, "big")), got)   # Lv sent once

    def test_registers_peer_and_leave_all(self):
        peer_t = msrp.talker_value(0x8C85900000010000, bytes.fromhex("91e0f0001234"), 2, 216,
                                   latency_ns=320000)
        pdu = msrp.encode_msrp([(msrp.TALKER_ADVERTISE, peer_t, msrp.JOININ, None),
                                (msrp.LISTENER, SID.to_bytes(8, "big"), msrp.JOININ, msrp.READY)])
        self.d.next_tx = 99.0
        self.assertFalse(self.d.handle_msrp(pdu, 10.0))
        self.assertEqual(self.d.talker_latency(0x8C85900000010000), 320000)
        self.assertEqual(self.d.reg_listeners[SID][0], msrp.READY)
        self.assertFalse(self.d.due(10.0))
        la = msrp.encode_msrp([(msrp.DOMAIN, msrp.domain_value(), msrp.JOININ, None)],
                              leave_all=True)
        self.assertTrue(self.d.handle_msrp(la, 11.0))
        self.assertTrue(self.d.due(11.0))                          # re-declare at once
        lv = msrp.encode_msrp([(msrp.TALKER_ADVERTISE, peer_t, msrp.LV, None)])
        self.d.handle_msrp(lv, 12.0)
        self.assertIsNone(self.d.talker_latency(0x8C85900000010000))
        self.d.expire(10.0 + msrp.Declarer.EXPIRE_S + 1)
        self.assertNotIn(SID, self.d.reg_listeners)


# The payload of a real PDU from the bench's AVB switch (2026-12-18, 0.2 s
# after its LeaveAll): Domains; the Mac's Talker Advertise JoinMt and OURS as
# In; the Listener for our stream JoinMt/Ready and OUR Listener as In/Ready.
SWITCH_PDU = bytes.fromhex(
    "00040400090002050200027e00000119003a"
    "00010023a40d5494000291e0f00067a7000200ea00017000024c9b6c"
    "000100183e050648000091e0f000fe00000200d80001700001e84848" "0000"
    "0308001a" "000100183e05064800006c80" "00010023a40d549400024880" "0000" "0000")
MAC_SID = 0x0023A40D54940002


class ThroughABridge(unittest.TestCase):
    """What a real bridge needs that a direct cable forgave
    (docs/avb_switch_status_2026-12-18.md sec. 5)."""

    def setUp(self):
        self.log = []
        self.d = msrp.Declarer(log=self.log.append)
        self.t24 = msrp.talker_value(SID, DEST, 2, 168)
        self.t32 = msrp.talker_value(SID, DEST, 2, 216)

    def sent(self, now):
        """{(type, value): event} of our next PDU, each attribute at most once."""
        got = [((t, v), e) for t, lva, v, e, f in msrp.decode(self.d.msrp_pdu(now))]
        self.assertEqual(len(got), len(dict(got)))
        return dict(got)

    def talkers(self, now):
        return {v: e for (t, v), e in self.sent(now).items() if t == msrp.TALKER_ADVERTISE}

    def peer(self, now, *decls):
        self.d.handle_msrp(msrp.encode_msrp(list(decls)), now)

    # ----- a changed talker: Leave, a gap, then Join
    def test_changed_talker_leaves_before_it_joins(self):
        self.assertEqual(self.talkers(0.0), {})
        self.d.set_talker(self.t24)
        self.assertEqual(self.talkers(0.1), {self.t24: msrp.JOININ})
        self.d.set_talker(self.t32)
        self.assertTrue(self.d.due(0.2))
        self.assertEqual(self.talkers(0.2), {self.t24: msrp.LV})        # the Leave alone
        self.assertEqual(self.talkers(1.2), {})                         # a LeaveAll in the gap
        gap_end = 0.2 + msrp.Declarer.TALKER_GAP_S
        self.assertGreater(msrp.Declarer.TALKER_GAP_S, 1.0)             # over MRP's LeaveTime
        self.assertEqual(self.talkers(gap_end - 0.01), {})
        self.assertFalse(self.d.due(gap_end - 0.005))
        self.assertTrue(self.d.due(gap_end))                            # not a period later
        self.assertEqual(self.talkers(gap_end), {self.t32: msrp.JOININ})
        self.assertEqual(self.talkers(gap_end + 1), {self.t32: msrp.JOININ})

    def test_changes_within_the_gap_dont_restart_it(self):
        self.d.set_talker(self.t24)
        self.sent(0.0)
        self.d.set_talker(self.t32)
        self.assertEqual(self.talkers(1.0), {self.t24: msrp.LV})
        self.d.set_talker(self.t24)
        self.assertEqual(self.talkers(1.5), {})
        self.assertEqual(self.talkers(1.0 + msrp.Declarer.TALKER_GAP_S), {self.t24: msrp.JOININ})

    def test_a_talker_never_sent_or_changed_back_needs_no_leave(self):
        self.d.set_talker(self.t24)
        self.d.set_talker(self.t32)                                     # before any PDU
        self.assertEqual(self.talkers(0.0), {self.t32: msrp.JOININ})
        self.d.set_talker(self.t24)
        self.d.set_talker(self.t32)                                     # there and back
        self.assertEqual(self.talkers(1.0), {self.t32: msrp.JOININ})

    def test_another_stream_id_joins_at_once(self):
        other = msrp.talker_value(SID + 1, DEST, 2, 168)
        self.d.set_talker(self.t24)
        self.sent(0.0)
        self.d.set_talker(other)
        self.assertEqual(self.talkers(1.0), {self.t24: msrp.LV, other: msrp.JOININ})

    def test_withdrawn_talker_leaves_once(self):
        self.d.set_talker(self.t24)
        self.sent(0.0)
        self.d.set_talker(None)
        self.assertEqual(self.talkers(1.0), {self.t24: msrp.LV})
        self.assertEqual(self.talkers(2.0), {})

    def test_listener_rebound_to_the_same_stream_doesnt_leave(self):
        key = (msrp.LISTENER, MAC_SID.to_bytes(8, "big"))
        self.d.set_listener(MAC_SID)
        self.sent(0.0)
        self.d.set_listener(None)
        self.d.set_listener(MAC_SID)                                    # before the next PDU
        self.assertEqual(self.sent(0.1)[key], msrp.JOININ)

    # ----- a refused reservation is always in the log
    def failed(self, value, code):
        return value + bytes.fromhex("8000e0c250946226") + bytes([code])

    def test_failed_after_advertise_is_logged_once(self):
        adv = (msrp.TALKER_ADVERTISE, self.t32, msrp.JOININ, None)
        bad = (msrp.TALKER_FAILED, self.failed(self.t32, 8), msrp.JOININ, None)
        self.peer(1.0, adv)
        self.assertEqual(len(self.log), 1)
        self.peer(2.0, bad)
        self.assertEqual(len(self.log), 2)
        self.assertIn("FAILED code 8", self.log[-1])
        self.assertIn("8000e0c250946226", self.log[-1])                 # which bridge
        self.peer(3.0, bad)
        self.assertEqual(len(self.log), 2)                              # not every second
        self.peer(4.0, (msrp.TALKER_FAILED, self.failed(self.t32, 1), msrp.JOININ, None))
        self.assertIn("FAILED code 1 ", self.log[-1])
        self.peer(5.0, adv)
        self.assertEqual(len(self.log), 4)
        self.assertNotIn("FAILED", self.log[-1])

    def test_leave_of_the_failed_one_keeps_the_new_advertise(self):
        bad = self.failed(self.t32, 8)
        self.peer(1.0, (msrp.TALKER_FAILED, bad, msrp.JOININ, None))
        # one PDU: Advertise joins (type 1 comes first), Failed leaves
        self.peer(2.0, (msrp.TALKER_ADVERTISE, self.t32, msrp.JOININ, None),
                  (msrp.TALKER_FAILED, bad, msrp.LV, None))
        self.assertFalse(self.d.reg_talkers[SID][1])

    # ----- In and Mt say nothing about the sender's own declarations
    def test_switch_pdu_registers_only_what_it_declares(self):
        self.d.handle_msrp(SWITCH_PDU, 1.0)
        self.assertEqual(list(self.d.reg_talkers), [MAC_SID])
        self.assertEqual(self.d.talker_latency(MAC_SID), 150683)
        self.assertEqual(self.d.reg_listeners, {SID: (msrp.READY, 1.0)})

    def test_in_and_mt_change_nothing(self):
        lis = SID.to_bytes(8, "big")
        self.peer(1.0, (msrp.TALKER_ADVERTISE, self.t32, msrp.JOININ, None),
                  (msrp.LISTENER, lis, msrp.JOININ, msrp.READY))
        before = (dict(self.d.reg_talkers), dict(self.d.reg_listeners))
        for ev in (msrp.IN, msrp.MT):
            self.peer(2.0, (msrp.TALKER_ADVERTISE, self.t32, ev, None),
                      (msrp.LISTENER, lis, ev, msrp.ASKING_FAILED))
            self.assertEqual((self.d.reg_talkers, self.d.reg_listeners), before)
        for ev in (msrp.NEW, msrp.JOINMT):
            self.peer(3.0, (msrp.LISTENER, lis, ev, msrp.READY))
            self.assertEqual(self.d.reg_listeners[SID], (msrp.READY, 3.0))
            self.peer(4.0, (msrp.LISTENER, lis, msrp.LV, msrp.READY))
            self.assertEqual(self.d.reg_listeners, {})


if __name__ == "__main__":
    unittest.main()
