#!/usr/bin/env python3
"""Tests for devd_scan (D1, discovery proposal sec. 13.3): the board's two
real interfaces as captured on 2026-12-21, then made-up devices of many
shapes, so that any class-compliant device is read right, not just those two.

    python -m unittest test_devd_scan
"""

import json
import os
import struct
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devd_scan as S                                # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH = os.path.join(HERE, "testdata", "devd_bench_2026-12-21.json")


class FakeFs:
    """Files from a dict: text, bytes, and symlinks (a link replaces a path
    prefix). listdir is derived from the paths."""

    def __init__(self, text=None, blobs=None, links=None):
        self.text = dict(text or {})
        self.blobs = dict(blobs or {})
        self.links = dict(links or {})

    @classmethod
    def from_fixture(cls, path):
        with open(path) as f:
            fx = json.load(f)
        return cls(fx["text"], {k: bytes.fromhex(v) for k, v in fx["hex"].items()}, fx["links"])

    def realpath(self, path):
        for _ in range(16):
            for src, dst in self.links.items():
                if path == src or path.startswith(src + "/"):
                    path = dst + path[len(src):]
                    break
            else:
                return path
        raise OSError("link loop")

    def read_text(self, path):
        path = self.realpath(path)
        if path in self.text:
            return self.text[path]
        raise FileNotFoundError(path)

    def read_bytes(self, path):
        path = self.realpath(path)
        if path in self.blobs:
            return self.blobs[path]
        raise FileNotFoundError(path)

    def listdir(self, path):
        path = self.realpath(path).rstrip("/") + "/"
        names = {p[len(path):].split("/")[0] for p in list(self.text) + list(self.blobs) + list(self.links)
                 if p.startswith(path)}
        if not names:
            raise FileNotFoundError(path)
        return sorted(names)

    def exists(self, path):
        try:
            self.listdir(path)
            return True
        except OSError:
            p = self.realpath(path)
            return p in self.text or p in self.blobs


# ----- made-up devices -----

def stream_text(playback=(), capture=(), name="Some Device"):
    """A /proc/asound/cardN/streamK as snd-usb-audio writes it. Each setting:
    (iface, alt, formats, channels, rates); rates a list, or (min, max) for a
    continuous range."""
    def block(alts):
        out = ["  Status: Stop"]
        for ifc, alt, fmts, ch, rates in alts:
            out += [f"  Interface {ifc}", f"    Altset {alt}", f"    Format: {' '.join(fmts)}",
                    f"    Channels: {ch}", "    Endpoint: 0x01 (1 OUT) (ASYNC)"]
            if isinstance(rates, tuple):
                out.append(f"    Rates: {rates[0]} - {rates[1]} (continuous)")
            else:
                out.append(f"    Rates: {', '.join(str(r) for r in rates)}")
            out += ["    Data packet interval: 1000 us", "    Bits: 16"]
        return out
    lines = [f"{name} at usb-xhci-hcd.4.auto-1.3, full speed : USB Audio", ""]
    if playback:
        lines += ["Playback:"] + block(playback) + [""]
    if capture:
        lines += ["Capture:"] + block(capture)
    return "\n".join(lines) + "\n"


def d_iface(n, alt, cls, sub, proto):
    return bytes([9, 4, n, alt, 1 if alt else 0, cls, sub, proto, 0])


def descriptors(uac2=True, settings=(), terminals=(), extra_class=None):
    """A device's descriptors file. settings: (iface, alt, terminal_link,
    channels, bmChannelConfig, iChannelNames) of streaming settings (UAC1:
    channels / config / names ignored there, they're on the terminal);
    terminals: (id, channels, bmChannelConfig, iChannelNames) input terminals.
    extra_class: one more interface of that class (MIDI, vendor, ...)."""
    proto = S.UAC2 if uac2 else 0
    b = bytes([18, 1, 0, 2, 0xEF, 2, 1, 64, 0, 0, 0, 0, 0, 1, 1, 2, 3, 1])
    b += bytes([9, 2, 0, 0, 3, 1, 0, 0x80, 50])
    b += d_iface(0, 0, 1, 1, proto)
    b += bytes([9, 0x24, 1, 0, 2, 8, 0, 0, 0])               # AC header
    for tid, ch, cfg, names in terminals:
        if uac2:
            b += bytes([17, 0x24, 2, tid, 1, 1, 0, 0, ch]) + struct.pack("<I", cfg) + bytes([names, 0, 0, 0])
        else:
            b += bytes([12, 0x24, 2, tid, 1, 1, 0, ch]) + struct.pack("<H", cfg) + bytes([names, 0])
    for ifc, alt, link, ch, cfg, names in settings:
        if alt == 1:
            b += d_iface(ifc, 0, 1, 2, proto)
        b += d_iface(ifc, alt, 1, 2, proto)
        if uac2:
            b += bytes([16, 0x24, 1, link, 0, 1, 1, 0, 0, 0, ch]) + struct.pack("<I", cfg) + bytes([names])
        else:
            b += bytes([7, 0x24, 1, link, 1, 1, 0])
    if extra_class is not None:
        b += d_iface(9, 0, extra_class, 0, 0)
    return b


def add_card(fs, number, port, vendor="abcd", product="0001", serial="S1", name="Some Device",
             manufacturer="Some Maker", iface_class="01", streams=None, desc=b"", busnum="1", devnum="7"):
    """Put a USB sound card into a FakeFs: streams {k: stream_text}."""
    usb = f"/sys/devices/platform/usb1/{port}"
    iface = f"{usb}/{port}:1.0"
    fs.links[f"/sys/class/sound/card{number}/device"] = iface
    fs.text[f"/sys/class/sound/card{number}/id"] = "Device"
    attrs = {"idVendor": vendor, "idProduct": product, "serial": serial, "product": name,
             "manufacturer": manufacturer, "busnum": busnum, "devnum": devnum}
    for k, v in attrs.items():
        if v is not None:
            fs.text[f"{usb}/{k}"] = v
    if iface_class is not None:
        fs.text[f"{iface}/bInterfaceClass"] = iface_class
    fs.blobs[f"{usb}/descriptors"] = desc
    for k, text in (streams or {}).items():
        fs.text[f"/proc/asound/card{number}/stream{k}"] = text
    fs.text.setdefault(f"/proc/asound/card{number}/id", "Device")
    return fs


def one(fs, strings=None):
    cards = S.scan(fs, (lambda c, idx: {i: strings[i] for i in idx if i in strings}) if strings else None)
    assert len(cards) == 1, cards
    return cards[0]


def counts(card):
    s = card.streams[0]
    return (s.inputs.choice.channels if s.inputs else 0, s.outputs.choice.channels if s.outputs else 0)


# ----- the bench -----

class Bench(unittest.TestCase):
    """The 18i20 (3rd gen) and the M2, captured on the board 2026-12-21."""

    def setUp(self):
        self.fs = FakeFs.from_fixture(BENCH)
        self.asked = []

    def strings(self, card, idx):
        self.asked.append((card.id, card.busnum, card.devnum, tuple(idx)))
        return {i: f"name{i}" for i in idx}

    def test_only_the_usb_cards_are_listed(self):
        cards = S.scan(self.fs)
        self.assertEqual([(c.number, c.name) for c in cards], [(0, "Scarlett 18i20 USB"), (4, "M2")])
        self.assertTrue(all(c.supported for c in cards))

    def test_identity_names_and_place(self):
        big, m2 = S.scan(self.fs)
        self.assertEqual(big.id, "usb:1235:8215:X0000000000001")
        self.assertEqual(m2.id, "usb:07fd:000b:X000000002")
        self.assertEqual((big.port, big.busnum, big.devnum), ("1-1.2", "1", "4"))
        self.assertEqual(big.card_id, "USB")               # not unique: never used to find it

    def test_the_18i20_at_48k_is_20_by_20_in_32_bits(self):
        big = S.scan(self.fs)[0]
        self.assertEqual(len(big.streams), 1)
        s = big.streams[0]
        self.assertEqual((s.inputs.choice.rate, s.inputs.choice.channels, s.inputs.choice.format,
                          s.inputs.choice.alt), (48000, 20, "S32_LE", 1))
        self.assertEqual((s.outputs.choice.channels, s.outputs.choice.iface), (20, 1))
        self.assertEqual(s.inputs.choice.iface, 2)

    def test_the_18i20s_own_channel_names_are_asked_for(self):
        big, m2 = S.scan(self.fs, self.strings)
        self.assertEqual(self.asked, [("usb:1235:8215:X0000000000001", "1", "4",
                                       tuple(range(19, 39)) + tuple(range(39, 59)))])
        self.assertEqual(big.streams[0].outputs.labels[0], "name19")
        self.assertEqual(big.streams[0].outputs.labels[19], "name38")
        self.assertEqual(big.streams[0].inputs.labels[0], "name39")

    def test_the_m2_has_none_and_gets_numbers(self):
        m2 = S.scan(self.fs, self.strings)[1]
        self.assertEqual(m2.streams[0].inputs.labels, ["In 1", "In 2"])
        self.assertEqual(m2.streams[0].outputs.labels, ["Out 1", "Out 2"])

    def test_the_computer_is_connected(self):
        self.assertTrue(S.computer_connected(self.fs))
        for state in ("not attached", "attached", "powered", "default", "addressed", "suspended"):
            self.fs.text["/sys/class/udc/fe200000.usb/state"] = state
            self.assertFalse(S.computer_connected(self.fs), state)
        self.assertFalse(S.computer_connected(FakeFs()))


# ----- the parts -----

class ParseStream(unittest.TestCase):

    def test_running_status_lines_are_not_settings(self):
        fs = FakeFs.from_fixture(BENCH)
        st = S.parse_stream(fs.read_text("/proc/asound/card4/stream0"))
        self.assertEqual([(a.iface, a.alt, a.channels) for a in st["playback"]], [(1, 1, 2)])
        self.assertEqual(st["capture"][0].rates, (44100, 48000, 88200, 96000, 176400, 192000))

    def test_several_formats_and_a_continuous_range(self):
        st = S.parse_stream(stream_text(capture=[(1, 1, ("S16_LE", "S24_3LE"), 1, (8000, 48000))]))
        a = st["capture"][0]
        self.assertEqual((a.formats, a.rate_range, a.rates), (("S16_LE", "S24_3LE"), (8000, 48000), ()))
        self.assertTrue(a.has_rate(48000) and a.has_rate(8000) and not a.has_rate(96000))
        self.assertEqual(st["playback"], [])


class Choose(unittest.TestCase):

    def alt(self, ch, rates, fmts=("S32_LE",), alt=1):
        a = S.AltSetting(1, alt, tuple(fmts), ch)
        if isinstance(rates, tuple):
            a.rate_range = rates
        else:
            a.rates = tuple(rates)
        return a

    def test_48k_and_the_channels_at_48k(self):
        c = S.choose([self.alt(10, [176400, 192000], alt=3), self.alt(20, [44100, 48000], alt=1),
                      self.alt(18, [88200, 96000], alt=2)])
        self.assertEqual((c.rate, c.channels, c.alt), (48000, 20, 1))

    def test_no_48k_takes_the_nearest(self):
        self.assertEqual(S.choose([self.alt(2, [44100])]).rate, 44100)
        self.assertEqual(S.choose([self.alt(2, [32000, 96000])]).rate, 32000)    # 16k away vs 48k
        self.assertEqual(S.choose([self.alt(2, [44100, 52000])]).rate, 44100)    # 3.9k away vs 4k
        self.assertEqual(S.choose([self.alt(2, [40000, 56000])]).rate, 56000)    # a tie: the higher

    def test_a_continuous_range(self):
        self.assertEqual(S.choose([self.alt(1, (8000, 96000))]).rate, 48000)
        self.assertEqual(S.choose([self.alt(1, (8000, 44100))]).rate, 44100)
        self.assertEqual(S.choose([self.alt(1, (50000, 96000))]).rate, 50000)

    def test_a_tie_between_settings_goes_to_the_higher_rate(self):
        self.assertEqual(S.choose([self.alt(2, [40000], alt=1), self.alt(2, [56000], alt=2)]).rate, 56000)
        self.assertEqual(S.choose([self.alt(2, [56000], alt=1), self.alt(2, [40000], alt=2)]).rate, 56000)

    def test_the_best_format_the_bridge_takes(self):
        c = S.choose([self.alt(2, [48000], fmts=("S16_LE", "S24_3LE"))])
        self.assertEqual(c.format, "S24_3LE")
        self.assertEqual(S.choose([self.alt(2, [48000], fmts=("S16_LE",))]).format, "S16_LE")

    def test_formats_the_bridge_cant_take_are_ignored(self):
        self.assertIsNone(S.choose([self.alt(2, [48000], fmts=("FLOAT_LE", "U8"))]))
        c = S.choose([self.alt(8, [48000], fmts=("FLOAT_LE",)), self.alt(2, [44100], fmts=("S16_LE",), alt=2)])
        self.assertEqual((c.rate, c.channels), (44100, 2))   # not 48k: no usable setting has it
        self.assertIsNone(S.choose([]))
        self.assertIsNone(S.choose([self.alt(0, [48000])]))

    def test_more_channels_win_then_the_better_format(self):
        c = S.choose([self.alt(2, [48000], fmts=("S32_LE",), alt=1), self.alt(4, [48000], fmts=("S16_LE",), alt=2)])
        self.assertEqual((c.channels, c.format), (4, "S16_LE"))
        c = S.choose([self.alt(4, [48000], fmts=("S16_LE",), alt=1), self.alt(4, [48000], fmts=("S32_LE",), alt=2)])
        self.assertEqual((c.alt, c.format), (2, "S32_LE"))


class Labels(unittest.TestCase):

    def test_defaults(self):
        self.assertEqual(S.labels(3, "In"), ["In 1", "In 2", "In 3"])

    def test_names_after_the_predefined_channels(self):
        self.assertEqual(S.labels(4, "Out", (10, 2), {10: "Aux", 11: "Fx"}), ["Out 1", "Out 2", "Aux", "Fx"])

    def test_a_missing_or_empty_name_keeps_the_number(self):
        self.assertEqual(S.labels(3, "In", (5, 0), {5: "Mic", 7: ""}), ["Mic", "In 2", "In 3"])


class UsbStringsRequest(unittest.TestCase):
    """The GET_DESCRIPTOR request, with the ioctl faked (no device here)."""

    def test_the_request_and_the_decoding(self):
        sent = []

        def ioctl(fd, req, arg, mutate):
            import ctypes
            sent.append((req, bytes(arg[:12])))
            rtype, rq, value, index, length, timeout = struct.unpack_from("<BBHHHI", arg)
            ptr = struct.unpack_from("<Q", arg, 16)[0]
            if value & 0xFF == 0:
                reply = bytes([4, 3]) + struct.pack("<H", 0x0409)
            else:
                text = f"Ch{value & 0xFF}".encode("utf-16-le")
                reply = bytes([2 + len(text), 3]) + text
            ctypes.memmove(ptr, reply, len(reply))
            return len(reply)

        fake = types.SimpleNamespace(ioctl=ioctl)
        u = S.UsbStrings("1", "4")
        self.assertEqual(u.path, "/dev/bus/usb/001/004")
        with mock.patch.dict(sys.modules, {"fcntl": fake}), \
                mock.patch.object(S.os, "open", return_value=3), mock.patch.object(S.os, "close"):
            got = u.read_many([19, 20])
        self.assertEqual(got, {19: "Ch19", 20: "Ch20"})
        self.assertEqual(sent[0][0], 0xC0185500)
        self.assertEqual(struct.unpack("<BBHHHI", sent[0][1]), (0x80, 6, 0x0300, 0, 255, 500))
        self.assertEqual(struct.unpack("<BBHHHI", sent[1][1])[2:4], (0x0300 | 19, 0x0409))

    def test_a_device_that_cant_be_opened_gives_no_names(self):
        with mock.patch.object(S.os, "open", side_effect=PermissionError):
            self.assertEqual(S.UsbStrings("1", "4").read_many([1]), {})
        self.assertEqual(S.usb_strings(S.Card(0, "", "x", "", "", "", "", "", "", "4"), [1]), {})


# ----- any class-compliant device -----

class AnyDevice(unittest.TestCase):
    """Made-up devices of the shapes class-compliant hardware comes in."""

    def test_a_usb_microphone_capture_only_uac1_16_bit_mono(self):
        fs = add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(capture=[(1, 1, ("S16_LE",), 1, [44100, 48000])])},
                      desc=descriptors(uac2=False, settings=[(1, 1, 1, 0, 0, 0)], terminals=[(1, 1, 0, 0)]))
        c = one(fs)
        self.assertTrue(c.supported)
        self.assertEqual(counts(c), (1, 0))
        self.assertIsNone(c.streams[0].outputs)
        self.assertEqual(c.streams[0].inputs.choice.format, "S16_LE")

    def test_a_dac_playback_only(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(playback=[(1, 1, ("S24_3LE",), 2, [48000])])}))
        self.assertEqual(counts(c), (0, 2))
        self.assertIsNone(c.streams[0].inputs)

    def test_unequal_and_large_counts(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(
            capture=[(2, 1, ("S32_LE",), 1, [48000])], playback=[(1, 1, ("S32_LE",), 8, [48000])])}))
        self.assertEqual(counts(c), (1, 8))
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(
            capture=[(2, 1, ("S32_LE",), 32, [48000])], playback=[(1, 1, ("S32_LE",), 32, [48000])])}))
        self.assertEqual(counts(c), (32, 32))

    def test_only_44k1(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(playback=[(1, 1, ("S16_LE",), 2, [44100])])}))
        self.assertEqual(c.streams[0].outputs.choice.rate, 44100)

    def test_several_streams_are_all_listed(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={
            0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])]),
            1: stream_text(playback=[(3, 1, ("S32_LE",), 6, [48000])], capture=[(4, 1, ("S32_LE",), 2, [48000])])}))
        self.assertEqual([(s.index, s.inputs is not None, s.outputs.choice.channels) for s in c.streams],
                         [(0, False, 2), (1, True, 6)])

    def test_no_serial_the_hub_port_is_the_identity(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", serial=None, streams={0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}))
        self.assertEqual(c.id, "usb:abcd:0001:port-1-1.3")

    def test_a_serial_is_cleaned(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", serial="A B:C/1", streams={0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}))
        self.assertEqual(c.id, "usb:abcd:0001:A_B_C_1")

    def test_no_product_string(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        self.assertEqual(one(add_card(FakeFs(), 0, "1-1.3", name=None, streams=st)).name, "Some Maker")
        self.assertEqual(one(add_card(FakeFs(), 0, "1-1.3", name=None, manufacturer=None, streams=st)).name,
                         "USB audio abcd:0001")

    def test_two_identical_devices(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        fs = add_card(add_card(FakeFs(), 0, "1-1.1", serial=None, streams=st), 1, "1-1.2", serial=None, streams=st)
        self.assertEqual([c.id for c in S.scan(fs)], ["usb:abcd:0001:port-1-1.1", "usb:abcd:0001:port-1-1.2"])
        fs = add_card(add_card(FakeFs(), 0, "1-1.1", serial="0000", streams=st), 1, "1-1.2", serial="0000", streams=st)
        self.assertEqual([c.id for c in S.scan(fs)], ["usb:abcd:0001:0000@1-1.1", "usb:abcd:0001:0000@1-1.2"])
        desc = descriptors(settings=[(1, 1, 7, 2, 0, 12)])
        fs = add_card(add_card(FakeFs(), 0, "1-1.1", serial="0000", streams=st, desc=desc), 1, "1-1.2",
                      serial="0000", streams=st, desc=desc)
        asked = []
        S.scan(fs, lambda c, idx: asked.append(c.id) or {})
        self.assertEqual(asked, ["usb:abcd:0001:0000@1-1.1", "usb:abcd:0001:0000@1-1.2"])   # names kept apart

    def test_uac2_names_partly_empty_after_two_predefined_channels(self):
        st = {0: stream_text(capture=[(2, 1, ("S32_LE",), 4, [48000])])}
        desc = descriptors(settings=[(2, 1, 5, 4, 0b11, 30)])
        asked = []
        c = S.scan(add_card(FakeFs(), 0, "1-1.3", streams=st, desc=desc),
                   lambda c, idx: asked.append(list(idx)) or {30: "Mic", 31: ""})[0]
        self.assertEqual(c.streams[0].inputs.labels, ["In 1", "In 2", "Mic", "In 4"])
        self.assertEqual(asked, [[30, 31]])              # only the named channels' strings

    def test_uac2_names_on_the_terminal_when_the_setting_has_none(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        desc = descriptors(settings=[(1, 1, 7, 2, 0, 0)], terminals=[(7, 2, 0, 12)])
        c = one(add_card(FakeFs(), 0, "1-1.3", streams=st, desc=desc), strings={12: "Left", 13: "Right"})
        self.assertEqual(c.streams[0].outputs.labels, ["Left", "Right"])

    def test_uac1_names_on_the_terminal(self):
        st = {0: stream_text(playback=[(1, 1, ("S16_LE",), 2, [48000])])}
        desc = descriptors(uac2=False, settings=[(1, 1, 3, 0, 0, 0)], terminals=[(3, 2, 0, 9)])
        c = one(add_card(FakeFs(), 0, "1-1.3", streams=st, desc=desc), strings={9: "A", 10: "B"})
        self.assertEqual(c.streams[0].outputs.labels, ["A", "B"])

    def test_other_interfaces_beside_the_audio_change_nothing(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        for extra in (0x01, 0x02, 0x0A, 0xFF):              # MIDI's audio class, CDC, data, vendor
            desc = descriptors(settings=[(1, 1, 7, 2, 0, 0)], terminals=[(7, 2, 0, 12)], extra_class=extra)
            c = one(add_card(FakeFs(), 0, "1-1.3", streams=st, desc=desc), strings={12: "L", 13: "R"})
            self.assertEqual((c.supported, c.streams[0].outputs.labels), (True, ["L", "R"]), hex(extra))

    def test_only_the_first_configuration_counts(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        desc = descriptors(settings=[(1, 1, 7, 2, 0, 20)])
        second = descriptors(settings=[(1, 1, 7, 2, 0, 40)])[18:]         # its config, not its device
        c = one(add_card(FakeFs(), 0, "1-1.3", streams=st, desc=desc + second),
                strings={20: "A", 21: "B", 40: "X", 41: "Y"})
        self.assertEqual(c.streams[0].outputs.labels, ["A", "B"])

    def test_unreadable_descriptors_mean_default_names(self):
        st = {0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}
        fs = add_card(FakeFs(), 0, "1-1.3", streams=st)
        del fs.blobs["/sys/devices/platform/usb1/1-1.3/descriptors"]
        self.assertEqual(one(fs, strings={1: "x"}).streams[0].outputs.labels, ["Out 1", "Out 2"])
        fs = add_card(FakeFs(), 0, "1-1.3", streams=st, desc=bytes([9, 4, 0]) + b"\x00" * 3)   # truncated
        self.assertEqual(one(fs).streams[0].outputs.labels, ["Out 1", "Out 2"])


class NotSupported(unittest.TestCase):
    """Listed with the reason, never worked around."""

    def test_not_audio_class(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", iface_class="ff",
                         streams={0: stream_text(playback=[(1, 1, ("S32_LE",), 2, [48000])])}))
        self.assertEqual((c.supported, c.reason, c.streams), (False, "not USB audio class", []))
        c = one(add_card(FakeFs(), 0, "1-1.3", iface_class=None))
        self.assertEqual(c.reason, "not USB audio class")

    def test_no_streams(self):
        c = one(add_card(FakeFs(), 0, "1-1.3"))
        self.assertEqual((c.supported, c.reason), (False, "no audio streams"))

    def test_no_format_the_bridge_takes(self):
        c = one(add_card(FakeFs(), 0, "1-1.3", streams={0: stream_text(playback=[(1, 1, ("FLOAT_LE",), 2, [48000])])}))
        self.assertEqual((c.supported, c.reason), (False, "no format or rate the bridge can take"))

    def test_cards_that_arent_usb_arent_listed(self):
        fs = FakeFs(text={"/sys/class/sound/card0/id": "Link"},
                    links={"/sys/class/sound/card0/device": "/sys/devices/platform/fpgamixer-link"})
        self.assertEqual(S.scan(fs), [])
        fs.links["/sys/class/sound/card0/device"] = "/sys/devices/platform/usb1/1-1.3/1-1.3:1.0"   # no ids
        self.assertEqual(S.scan(fs), [])
        self.assertEqual(S.scan(FakeFs()), [])


if __name__ == "__main__":
    unittest.main()
