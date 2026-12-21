#!/usr/bin/env python3
"""
devd_scan: what the sound devices plugged into the board are (D1, discovery
proposal sec. 13.2-13.3). Used by fpgamixer-devd.

Works for any class-compliant USB audio device: it reads only what the USB
audio class standard and the kernel's generic driver (snd-usb-audio) report,
and nothing here knows a vendor or a model (U10; the tests fail if it does).

    sysfs   /sys/class/sound/cardN/device -> the card's USB interface (its
            bInterfaceClass: 01 = audio) and, one level up, the USB device:
            identity (idVendor, idProduct, serial, the hub port), names
            (product, manufacturer), busnum / devnum, the raw descriptors
    procfs  /proc/asound/cardN/streamK, one per PCM: for each direction the
            alternate settings with their formats, channels and rates
    usbfs   the channel names' strings (UAC iChannelNames), read once with
            the standard GET_DESCRIPTOR request (UsbStrings)

Cards that aren't USB (the PS<->PL links, the USB gadget) aren't listed:
they are the board's own. The computer's state comes from the gadget's UDC
(computer_connected).

The sample rate: 48 kHz when the device offers it, otherwise the offered rate
nearest to it (the bridge resamples every USB host channel anyway). The
channels: those of the alternate setting that carries that rate, in a format
the bridges convert (BRIDGE_FORMATS).

All file access goes through an Fs (RealFs on the board; the tests use a
fake), so every path here is the board's own.
"""

import os
import re
import struct
from dataclasses import dataclass, field

RATE = 48000

# The sample formats the bridges convert (bridge_core.c fmt_ok), best first.
# The tests check this list against fmt_ok.
BRIDGE_FORMATS = ("S32_LE", "S24_3LE", "S24_LE", "S32_BE", "S24_3BE", "S16_LE")

AUDIO_CLASS = 0x01
SUBCLASS_CONTROL, SUBCLASS_STREAMING = 0x01, 0x02
UAC2 = 0x20                      # bInterfaceProtocol: IP_VERSION_02_00
CS_INTERFACE = 0x24
AC_INPUT_TERMINAL = 0x02
AS_GENERAL = 0x01

SYS_SOUND = "/sys/class/sound"
SYS_UDC = "/sys/class/udc"
PROC_ASOUND = "/proc/asound"


# ----- file access -----

class RealFs:
    """The board's files."""

    def read_text(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()

    def read_bytes(self, path):
        with open(path, "rb") as f:
            return f.read()

    def listdir(self, path):
        return sorted(os.listdir(path))

    def realpath(self, path):
        return os.path.realpath(path)

    def exists(self, path):
        return os.path.exists(path)


def _attr(fs, path):
    """A sysfs attribute, stripped; None if absent or empty."""
    try:
        v = fs.read_text(path).strip()
    except OSError:
        return None
    return v or None


# ----- /proc/asound/cardN/streamK -----

@dataclass
class AltSetting:
    """One alternate setting of one direction, as snd-usb-audio lists it."""
    iface: int
    alt: int
    formats: tuple = ()
    channels: int = 0
    rates: tuple = ()            # discrete rates, or ()
    rate_range: tuple = None     # (min, max) for a continuous range

    def has_rate(self, rate):
        if self.rate_range:
            return self.rate_range[0] <= rate <= self.rate_range[1]
        return rate in self.rates

    def rate_nearest(self, rate):
        if self.rate_range:
            return min(max(rate, self.rate_range[0]), self.rate_range[1])
        return min(self.rates, key=lambda r: (abs(r - rate), -r)) if self.rates else None


def parse_stream(text):
    """/proc/asound/cardN/streamK -> {"playback": [AltSetting], "capture": [...]}.
    The 'Status' block's own lines ("Interface = 1", running state) are skipped:
    only the listed settings count."""
    out = {"playback": [], "capture": []}
    direction, cur = None, None
    for raw in text.splitlines():
        line = raw.strip()
        if line in ("Playback:", "Capture:"):
            direction, cur = line[:-1].lower(), None
            continue
        if direction is None:
            continue
        m = re.fullmatch(r"Interface (\d+)", line)
        if m:
            cur = AltSetting(iface=int(m.group(1)), alt=0)
            out[direction].append(cur)
            continue
        if cur is None:
            continue
        m = re.fullmatch(r"Altset (\d+)", line)        # no colon, as the kernel writes it
        if m:
            cur.alt = int(m.group(1))
            continue
        key, _, val = line.partition(":")
        val = val.strip()
        if key == "Format":
            cur.formats = tuple(val.split())
        elif key == "Channels":
            cur.channels = int(val)
        elif key == "Rates":
            m = re.fullmatch(r"(\d+)\s*-\s*(\d+)\s*\(continuous\)", val)
            if m:
                cur.rate_range = (int(m.group(1)), int(m.group(2)))
            else:
                cur.rates = tuple(int(r) for r in re.findall(r"\d+", val))
    return out


@dataclass
class Choice:
    """What a bridge opens for one direction."""
    rate: int
    channels: int
    format: str
    iface: int
    alt: int


def choose(alts, rate=RATE):
    """The setting a bridge uses: the rate (48 kHz if any usable setting has
    it, else the nearest offered), then the most channels at that rate, then
    the best format. Only settings with a format in BRIDGE_FORMATS count.
    None if there is none."""
    usable = [a for a in alts if a.channels > 0 and any(f in BRIDGE_FORMATS for f in a.formats)]
    if not usable:
        return None
    # the nearest offered rate: 48 kHz itself whenever a setting has it
    r = min((a.rate_nearest(rate) for a in usable if a.rate_nearest(rate) is not None),
            key=lambda x: (abs(x - rate), -x), default=None)
    if r is None:
        return None
    at = [a for a in usable if a.has_rate(r)]
    best = max(at, key=lambda a: (a.channels, -min(BRIDGE_FORMATS.index(f)
                                                   for f in a.formats if f in BRIDGE_FORMATS)))
    fmt = min((f for f in best.formats if f in BRIDGE_FORMATS), key=BRIDGE_FORMATS.index)
    return Choice(rate=r, channels=best.channels, format=fmt, iface=best.iface, alt=best.alt)


# ----- the USB descriptors: where the channel names are -----

def parse_descriptors(blob):
    """The sysfs 'descriptors' file (the device descriptor, then the
    configuration's) -> {"interfaces": {(ifnum, alt): {"class", "subclass",
    "protocol", "cs": [class-specific descriptors]}}, "terminals":
    {(ac_ifnum, terminal id): descriptor}}. Only the first configuration
    (the active one on every device seen). A streaming interface's terminals
    are those of the nearest audio control interface before it."""
    ifaces, terms = {}, {}
    i, cur, ac, configs = 0, None, None, 0
    while i + 2 <= len(blob):
        n, typ = blob[i], blob[i + 1]
        if n < 2 or i + n > len(blob):
            break
        d = blob[i:i + n]
        if typ == 2:
            configs += 1
            if configs > 1:
                break
        elif typ == 4 and n >= 9:
            key = (d[2], d[3])
            cur = {"class": d[5], "subclass": d[6], "protocol": d[7], "cs": [], "ac": ac}
            ifaces[key] = cur
            if d[5] == AUDIO_CLASS and d[6] == SUBCLASS_CONTROL:
                ac = d[2]
                cur["ac"] = ac
        elif typ == CS_INTERFACE and cur is not None:
            cur["cs"].append(d)
            if (cur["class"] == AUDIO_CLASS and cur["subclass"] == SUBCLASS_CONTROL
                    and n >= 4 and d[2] == AC_INPUT_TERMINAL):
                terms[(cur["ac"], d[3])] = d
        i += n
    return {"interfaces": ifaces, "terminals": terms}


def _popcount(b):
    return bin(int.from_bytes(b, "little")).count("1")


def _cluster(d, uac2):
    """An input terminal's channel cluster: (channels, predefined, iChannelNames)."""
    if uac2 and len(d) >= 17:
        return d[8], _popcount(d[9:13]), d[13]
    if not uac2 and len(d) >= 12:
        return d[7], _popcount(d[8:10]), d[10]
    return None


def channel_names_at(desc, iface, alt):
    """Where one streaming setting's channel names are: (first string index,
    predefined channels before the named ones), or None.

    UAC2: the setting's AS_GENERAL carries its own cluster (bmChannelConfig,
    iChannelNames); if it names nothing, the input terminal it links to.
    UAC1: the linked input terminal. Per the class standard the strings name
    the channels that aren't predefined spatial positions, in order, from
    iChannelNames on; the predefined ones come first and get no string."""
    info = desc["interfaces"].get((iface, alt))
    if not info or info["class"] != AUDIO_CLASS or info["subclass"] != SUBCLASS_STREAMING:
        return None
    uac2 = info["protocol"] == UAC2
    general = next((d for d in info["cs"] if len(d) >= 4 and d[2] == AS_GENERAL), None)
    if general is None:
        return None
    if uac2 and len(general) >= 16 and general[15]:
        return general[15], _popcount(general[11:15])
    term = desc["terminals"].get((info["ac"], general[3]))
    c = _cluster(term, uac2) if term is not None else None
    if c and c[2]:
        return c[2], c[1]
    return None


class UsbStrings:
    """A device's string descriptors through usbfs (/dev/bus/usb/BBB/DDD),
    with the standard GET_DESCRIPTOR request on the default control pipe: no
    interface is claimed, so the audio driver keeps the device. Read once,
    when the device arrives, and remembered. read(i) -> str or None."""

    USBDEVFS_CONTROL = 0xC0185500    # _IOWR('U', 0, struct usbdevfs_ctrltransfer), 64-bit

    def __init__(self, busnum, devnum, timeout_ms=500):
        self.path = f"/dev/bus/usb/{int(busnum):03d}/{int(devnum):03d}"
        self.timeout_ms = timeout_ms
        self.langid = None

    def _get(self, fd, index, langid):
        import ctypes
        import fcntl
        buf = ctypes.create_string_buffer(255)
        req = bytearray(struct.pack("<BBHHHI4xQ", 0x80, 6, 0x0300 | index, langid, 255,
                                    self.timeout_ms, ctypes.addressof(buf)))
        n = fcntl.ioctl(fd, self.USBDEVFS_CONTROL, req, True)
        raw = buf.raw[:n]
        if len(raw) < 2 or raw[1] != 3:
            return None
        return raw[2:raw[0]]

    def read_many(self, indexes):
        """{index: text} for the given string indexes; a string that can't be
        read is left out (the channel keeps its default name)."""
        out = {}
        try:
            fd = os.open(self.path, os.O_RDWR)
        except OSError:
            return out
        try:
            if self.langid is None:
                langs = self._get(fd, 0, 0)
                self.langid = struct.unpack_from("<H", langs)[0] if langs and len(langs) >= 2 else 0x0409
            for i in indexes:
                try:
                    raw = self._get(fd, i, self.langid)
                except OSError:
                    continue
                if raw is not None:
                    out[i] = raw.decode("utf-16-le", errors="replace").strip()
        finally:
            os.close(fd)
        return out


def labels(n, prefix, at=None, strings=None):
    """Channel labels: the device's own names (at, strings) where it has them,
    else "<prefix> N"."""
    out = [f"{prefix} {c + 1}" for c in range(n)]
    if at:
        first, predefined = at
        for c in range(predefined, n):
            name = (strings or {}).get(first + c - predefined)
            if name:
                out[c] = name
    return out


# ----- cards -----

@dataclass
class Direction:
    """One direction of one stream: what the bridge opens, and the labels."""
    choice: Choice
    labels: list


@dataclass
class Stream:
    """One PCM of a card (/proc/asound/cardN/streamK)."""
    index: int
    inputs: Direction = None     # capture: the device's inputs
    outputs: Direction = None    # playback: the device's outputs


@dataclass
class Card:
    """A USB sound card."""
    number: int
    card_id: str
    id: str                      # the identity (identity())
    name: str
    vendor: str
    product: str
    serial: str
    port: str                    # the hub port, e.g. "1-1.2"
    busnum: str
    devnum: str
    supported: bool = True
    reason: str = ""
    streams: list = field(default_factory=list)


def identity(vendor, product, serial, port):
    """A device's identity: vendor + product + serial, so two identical
    interfaces stay apart and keep their routing across replugs; with no
    serial, the hub port instead (sec. 4.1)."""
    if serial:
        return f"usb:{vendor}:{product}:{re.sub(r'[^0-9A-Za-z._-]', '_', serial)}"
    return f"usb:{vendor}:{product}:port-{port}"


def _card_numbers(fs):
    try:
        names = fs.listdir(SYS_SOUND)
    except OSError:
        return []
    return sorted(int(n[4:]) for n in names if re.fullmatch(r"card\d+", n))


def read_card(fs, number, strings_for=None):
    """One sound card -> Card, or None if it isn't a USB device.
    strings_for(card, indexes) -> {index: text} reads channel names (None:
    no names read); the card has its identity, busnum and devnum."""
    iface_dir = fs.realpath(f"{SYS_SOUND}/card{number}/device")
    if not re.fullmatch(r"\d+-[\d.]+:\d+\.\d+", iface_dir.rsplit("/", 1)[-1]):
        return None
    usb = iface_dir.rsplit("/", 1)[0]
    vendor, product = _attr(fs, f"{usb}/idVendor"), _attr(fs, f"{usb}/idProduct")
    if not vendor or not product:
        return None
    serial = _attr(fs, f"{usb}/serial") or ""
    port = usb.rsplit("/", 1)[-1]
    name = _attr(fs, f"{usb}/product") or _attr(fs, f"{usb}/manufacturer") or f"USB audio {vendor}:{product}"
    card = Card(number=number, card_id=_attr(fs, f"{SYS_SOUND}/card{number}/id") or "",
                id=identity(vendor, product, serial, port), name=name, vendor=vendor,
                product=product, serial=serial, port=port,
                busnum=_attr(fs, f"{usb}/busnum") or "", devnum=_attr(fs, f"{usb}/devnum") or "")

    cls = _attr(fs, f"{iface_dir}/bInterfaceClass")
    if cls is None or int(cls, 16) != AUDIO_CLASS:
        card.supported, card.reason = False, "not USB audio class"
        return card

    try:
        desc = parse_descriptors(fs.read_bytes(f"{usb}/descriptors"))
    except OSError:
        desc = {"interfaces": {}, "terminals": {}}

    try:
        files = fs.listdir(f"{PROC_ASOUND}/card{number}")
    except OSError:
        files = []
    found = []
    for k in sorted(int(f[6:]) for f in files if re.fullmatch(r"stream\d+", f)):
        try:
            parsed = parse_stream(fs.read_text(f"{PROC_ASOUND}/card{number}/stream{k}"))
        except OSError:
            continue
        found.append((k, parsed))

    # (stream, direction) -> (Choice, where its names are)
    picks = {}
    for k, parsed in found:
        for direction, key in (("inputs", "capture"), ("outputs", "playback")):
            c = choose(parsed[key])
            if c:
                picks[(k, direction)] = (c, channel_names_at(desc, c.iface, c.alt))
    wanted = sorted({at[0] + i for c, at in picks.values() if at
                     for i in range(c.channels - at[1])})
    strings = strings_for(card, wanted) if (strings_for and wanted) else {}

    for k, _ in found:
        s = Stream(index=k)
        for direction, prefix in (("inputs", "In"), ("outputs", "Out")):
            if (k, direction) in picks:
                c, at = picks[(k, direction)]
                setattr(s, direction, Direction(c, labels(c.channels, prefix, at, strings)))
        if s.inputs or s.outputs:
            card.streams.append(s)

    if not found:
        card.supported, card.reason = False, "no audio streams"
    elif not card.streams:
        card.supported, card.reason = False, "no format or rate the bridge can take"
    return card


def scan(fs=None, strings_for=None):
    """Every USB sound card, in card order. Two cards with the same identity
    (identical devices reporting the same serial) get the hub port added, so
    each stays apart; strings_for sees the identity as made unique."""
    fs = fs or RealFs()
    numbers = _card_numbers(fs)
    first = [c for c in (read_card(fs, n) for n in numbers) if c]
    same = {}
    for c in first:
        same.setdefault(c.id, []).append(c)
    unique = {c.number: (f"{c.id}@{c.port}" if len(same[c.id]) > 1 else c.id) for c in first}
    if strings_for is None:
        for c in first:
            c.id = unique[c.number]
        return first

    def named(card, indexes):
        card.id = unique[card.number]
        return strings_for(card, indexes)
    cards = [c for c in (read_card(fs, n, named) for n in numbers if n in unique) if c]
    for c in cards:
        c.id = unique[c.number]
    return cards


def computer_connected(fs=None):
    """True while a computer has configured the board's USB device port
    (the gadget's UDC state)."""
    fs = fs or RealFs()
    try:
        udcs = fs.listdir(SYS_UDC)
    except OSError:
        return False
    return any(_attr(fs, f"{SYS_UDC}/{u}/state") == "configured" for u in udcs)


def usb_strings(card, indexes):
    """strings_for on the board: the channel names through usbfs."""
    if not card.busnum or not card.devnum:
        return {}
    return UsbStrings(card.busnum, card.devnum).read_many(indexes)
