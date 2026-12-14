#!/usr/bin/env python3
"""
Hardware backend for the FPGA mixer: talks to the PL register windows.

Mirrors the PL's control-plane split (docs/architecture_modules.md 4):

    RegWindow  -- any axil_coef_window: the common header + a coefficient
                  array, mmapped from /dev/mem. Knows nothing about what the
                  coefficients mean.
    MatrixHW   -- one pcm_matrix's window (matrix_regs_axil): gains in dB.

Every window has the same header (src/rtl/axil_coef_window.sv):

    0x000  ID       RO  block type + version
    0x004  CONFIG   RO  block geometry (meaning is per block)
    0x008  CTRL     W   bit0 = COMMIT (shadow bank -> active bank)
                    R   bit0 = BUSY, bit1 = QUEUED
    0x00C  COMMITS  RO  commits applied (wraps)
    0x100  COEF[k]  RW  k = 0.., signed, read back sign-extended
                        (the patch windows, Phase 15: unsigned, zero-extended)

Coefficients are written to a shadow bank and only reach the audio when
COMMIT is written; the whole bank then changes on one frame. COMMIT never has
to be polled: one written while BUSY is queued in hardware.

ADDRESS MAP: WINDOWS below mirrors assign_bd_address in
scripts/create_project.tcl, one entry per block. It is explicit on purpose:
there is no safe way to scan for windows, because an access where no block
is mapped is answered with a bus error, and Linux turns that into a kernel
fault. Each entry is checked by its ID register when opened.

Access is by mmap of /dev/mem (root). On a bitstream without these windows
(anything before Phase 5) nothing answers at 0x8000_0000 and the first access
hangs the interconnect -- at boot, if the service does it. So before mapping
/dev/mem, a window must be present in the running device tree: sdtgen puts
a node named <something>@<base> (M_AXI_CTRL@80000000) into it, and the device
tree and the bitstream come from the same XSA, so the node exists exactly
when the bitstream has the window. No node -> refuse, without touching the bus.

As a bring-up CLI, on the board:
    python3 mixer_hw.py info                  # every window: ID, CONFIG, CTRL
    python3 mixer_hw.py dump [window]         # gains in dB: matrix (default),
                                              # busmatrix, inlevel, buslevel, outlevel
    python3 mixer_hw.py set <out> <in> <dB> [window]   # one crosspoint, then COMMIT
                                              # (window: matrix or busmatrix)
    python3 mixer_hw.py level <window> <ch> <dB>       # one channel of a level
                                              # stage (Phase 12), then COMMIT
    python3 mixer_hw.py identity [window]     # unity diagonal, rest off
    python3 mixer_hw.py meter <window>        # peaks since the last snapshot (Phase 13:
                                              # inmeter, busmeter, outmeter); steals one
                                              # window from the OSC server's meters
    python3 mixer_hw.py health                # every PL counter worth watching, one line
                                              # per window (hardening T4; fpgamixer-health
                                              # adds the services)
    python3 mixer_hw.py patch                 # both patch tables with port labels
                                              # (Phase 15; read only)
    python3 mixer_hw.py inserts               # the insert router's tables, decoded,
                                              # and the pools (LF8; read only)
    python3 mixer_hw.py timecode              # the source, the flags and the last
                                              # frame decoded (read only)
    python3 mixer_hw.py link [seconds]        # PS<->PL link counters (Phase 8);
                                              # with seconds: deltas and rates
    python3 mixer_hw.py link2 [seconds]       # the same for link #2 (Phase 9
                                              # P9.5, card FPGAmixerLink2)
    python3 mixer_hw.py link3 [seconds]       # the same for link #3 (Phase 11
                                              # H.3, card FPGAmixerLink3, USB host)
    python3 mixer_hw.py mclk [seconds]        # mclk vs gPTP (Phase 9 P9.3): the
                                              # last interval, or every interval
                                              # for <seconds> and the mean, in ppm
    python3 mixer_hw.py steer [ppm]           # mclk steering (P9.4b): show, or set
                                              # a frequency change by hand (+ = faster)
"""

import math
import mmap
import os
import struct
import sys
import threading
import time

WINDOW_SIZE = 0x1000

REG_ID = 0x000
REG_CONFIG = 0x004
REG_CTRL = 0x008
REG_COMMITS = 0x00C
REG_COEF0 = 0x100

# Levels at or below this are a hard zero (crosspoint off). The Q2.16 LSB is
# -96.3 dB, so anything this low is already at the resolution floor.
OFF_DB = -90.0


DEVICE_TREE = "/proc/device-tree"


def dt_node_for(base, root=None, max_depth=4):
    """Path of a device-tree node named '<name>@<base in hex>', or None."""
    root = root or DEVICE_TREE
    suffix = f"@{base:x}"
    root_depth = root.rstrip("/").count("/")
    for path, dirs, _files in os.walk(root):
        for d in dirs:
            if d.endswith(suffix):
                return os.path.join(path, d)
        if path.count("/") - root_depth >= max_depth:
            dirs[:] = []
    return None


class WindowAbsent(RuntimeError):
    """The running device tree has no node for this window: the bitstream
    doesn't have it. Raised before the bus is touched; callers that treat a
    window as optional (an older bitstream) catch exactly this."""


class RegWindow:
    """One axil_coef_window, mapped from /dev/mem."""

    ID = None  # subclasses set the ID they expect
    SIZE = WINDOW_SIZE   # bytes mapped; the EQ's window is 8 KB (2026-11-17)

    def __init__(self, base, dev="/dev/mem"):
        self.base = base
        self._lock = threading.Lock()
        if dev == "/dev/mem" and not dt_node_for(base):
            raise WindowAbsent(
                f"no device-tree node for a register window at 0x{base:08x} under "
                f"{DEVICE_TREE}: this image's bitstream doesn't have it (pre-Phase 5?). "
                f"Refusing to touch the bus, since an access there would hang it.")
        fd = os.open(dev, os.O_RDWR | os.O_SYNC)
        try:
            self._mm = mmap.mmap(fd, self.SIZE, mmap.MAP_SHARED,
                                 mmap.PROT_READ | mmap.PROT_WRITE, offset=base)
        finally:
            os.close(fd)
        # A 32-bit view, so every access is a single aligned 32-bit load or
        # store. Slicing the mmap directly (mm[a:a+4]) may be done with byte
        # or unaligned accesses, which device memory does not tolerate.
        self._regs = memoryview(self._mm).cast("I")

        self.ident = self.rd(REG_ID)
        if self.ID is not None and self.ident != self.ID:
            raise RuntimeError(f"window at 0x{base:08x}: ID 0x{self.ident:08x}, "
                               f"expected 0x{self.ID:08x} (wrong bitstream or address map?)")
        self.config = self.rd(REG_CONFIG)

    # ----- raw access -----
    def rd(self, off):
        return self._regs[off >> 2]

    def wr(self, off, val):
        self._regs[off >> 2] = val & 0xFFFF_FFFF

    # ----- coefficients -----
    def read_coef(self, k):
        raw = self.rd(REG_COEF0 + 4 * k)
        return struct.unpack("<i", struct.pack("<I", raw))[0]  # sign-extended by HW

    def write_coefs(self, coefs, commit=True):
        """coefs: {k: signed int}. Written to the shadow bank, then (by
        default) one COMMIT, so they all change on the same audio frame."""
        with self._lock:
            for k, v in coefs.items():
                self.wr(REG_COEF0 + 4 * k, v)
            if commit:
                self.wr(REG_CTRL, 1)

    def status(self):
        ctrl = self.rd(REG_CTRL)
        return {"busy": bool(ctrl & 1), "queued": bool(ctrl & 2),
                "commits": self.rd(REG_COMMITS)}

    def describe(self):
        return f"ID 0x{self.ident:08x}, CONFIG 0x{self.config:08x}"


def db_to_code(db, frac_bits, width):
    """dB -> signed fixed-point code, clamped to the register's range.
    Returns (code, applied_db); applied_db differs from db only if clamped."""
    max_code = (1 << (width - 1)) - 1
    max_db = 20.0 * math.log10(max_code / (1 << frac_bits))
    if db is None or math.isnan(db) or db <= OFF_DB:
        return 0, db
    if db > max_db:
        db = max_db
    code = int(round(10.0 ** (db / 20.0) * (1 << frac_bits)))
    return min(code, max_code), db


def code_to_db(code, frac_bits):
    if code <= 0:
        return float("-inf") if code == 0 else 20.0 * math.log10(-code / (1 << frac_bits))
    return 20.0 * math.log10(code / (1 << frac_bits))


class MatrixHW(RegWindow):
    """A pcm_matrix window (src/rtl/matrix_regs_axil.sv): gains in dB.
    CONFIG = [31:24] outputs, [23:16] inputs, [15:8] gain width,
    [7:0] gain fraction bits; COEF[k] = gain, k = out*n_in + in."""

    ID = 0x4D58_5001

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n_out = (self.config >> 24) & 0xFF
        self.n_in = (self.config >> 16) & 0xFF
        self.gain_width = (self.config >> 8) & 0xFF
        self.gain_frac = self.config & 0xFF

    def describe(self):
        return (f"matrix {self.n_in} in x {self.n_out} out, "
                f"Q{self.gain_width - self.gain_frac}.{self.gain_frac}")

    def _k(self, out, inp):
        if not (0 <= out < self.n_out and 0 <= inp < self.n_in):
            raise IndexError(f"crosspoint out {out} / in {inp} outside "
                             f"{self.n_out}x{self.n_in} matrix")
        return out * self.n_in + inp

    def read_db(self, out, inp):
        return code_to_db(self.read_coef(self._k(out, inp)), self.gain_frac)

    def set_db(self, out, inp, db, commit=True):
        """Set one crosspoint in dB. Returns the dB actually applied."""
        code, applied = db_to_code(db, self.gain_frac, self.gain_width)
        self.write_coefs({self._k(out, inp): code}, commit=commit)
        return applied

    def set_bank_db(self, levels):
        """levels: {(out, in): dB}; one COMMIT for the lot. Returns
        {(out, in): dB actually applied}."""
        codes = {k: db_to_code(db, self.gain_frac, self.gain_width) for k, db in levels.items()}
        self.write_coefs({self._k(o, i): code for (o, i), (code, _a) in codes.items()})
        return {k: applied for k, (_c, applied) in codes.items()}


class GainHW(RegWindow):
    """A pcm_gain window (src/rtl/gain_regs_axil.sv, Phase 12): one level per
    channel, in dB. CONFIG = [31:24] channels, [23:16] TAP (0 input, 1 bus,
    2 output), [15:8] gain width, [7:0] gain fraction bits; COEF[c] = gain
    of channel c. The three level stages share the ID; a subclass names the
    TAP it expects, so opening the wrong one of the three is refused like a
    wrong ID."""

    ID = 0x474E_5001
    TAP = None
    TAP_NAMES = {0: "input", 1: "bus", 2: "output"}

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.tap = (self.config >> 16) & 0xFF
        self.gain_width = (self.config >> 8) & 0xFF
        self.gain_frac = self.config & 0xFF
        if self.TAP is not None and self.tap != self.TAP:
            raise RuntimeError(f"window at 0x{base:08x}: gain stage TAP {self.tap}, expected "
                               f"{self.TAP} ({self.TAP_NAMES.get(self.TAP)} levels; wrong address map?)")

    def describe(self):
        return (f"{self.TAP_NAMES.get(self.tap, f'tap {self.tap}')} levels, {self.n} channels, "
                f"Q{self.gain_width - self.gain_frac}.{self.gain_frac}")

    def _c(self, ch):
        if not 0 <= ch < self.n:
            raise IndexError(f"channel {ch} outside {self.n} channels")
        return ch

    def read_db(self, ch):
        return code_to_db(self.read_coef(self._c(ch)), self.gain_frac)

    def set_db(self, ch, db, commit=True):
        """Set one channel's level in dB. Returns the dB actually applied."""
        code, applied = db_to_code(db, self.gain_frac, self.gain_width)
        self.write_coefs({self._c(ch): code}, commit=commit)
        return applied

    def set_bank_db(self, levels):
        """levels: {channel: dB}; one COMMIT for the lot. Returns
        {channel: dB actually applied}."""
        codes = {c: db_to_code(db, self.gain_frac, self.gain_width) for c, db in levels.items()}
        self.write_coefs({self._c(c): code for c, (code, _a) in codes.items()})
        return {c: applied for c, (_c, applied) in codes.items()}


class InputLevelHW(GainHW):
    TAP = 0


class BusLevelHW(GainHW):
    TAP = 1


class OutputLevelHW(GainHW):
    TAP = 2


class PatchHW(RegWindow):
    """A patch window (src/rtl/patch_regs_axil.sv, Phase 15): one entry per
    channel, the OSC value itself: 0 = None, p + 1 = I/O port p. CONFIG =
    [31:24] channels, [23:16] I/O ports, [15:8] DIR (0 input: sources, 1
    output: destinations), [7:0] entry width; entries unsigned. A subclass
    names the DIR it expects, so opening the other side is refused."""

    ID = 0x5054_5001
    DIR = None
    DIR_NAMES = {0: "input", 1: "output"}

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.ports = (self.config >> 16) & 0xFF
        self.dir = (self.config >> 8) & 0xFF
        self.width = self.config & 0xFF
        if self.DIR is not None and self.dir != self.DIR:
            raise RuntimeError(f"window at 0x{base:08x}: patch DIR {self.dir}, expected "
                               f"{self.DIR} ({self.DIR_NAMES.get(self.DIR)} patch; wrong address map?)")

    def describe(self):
        return (f"{self.DIR_NAMES.get(self.dir, f'dir {self.dir}')} patch, {self.n} channels, "
                f"{self.ports} ports")

    def _c(self, ch):
        if not 0 <= ch < self.n:
            raise IndexError(f"channel {ch} outside {self.n} channels")
        return ch

    def read_entry(self, ch):
        return self.rd(REG_COEF0 + 4 * self._c(ch))     # unsigned (COEF_SIGNED 0)

    def set_entries(self, entries):
        """entries: {channel: 0 (None) or port + 1}; one COMMIT for the lot.
        Returns {channel: entry applied} (a value past the ports is None)."""
        applied = {c: (int(v) if 0 <= int(v) <= self.ports else 0) for c, v in entries.items()}
        self.write_coefs({self._c(c): v for c, v in applied.items()})
        return applied


class InputPatchHW(PatchHW):
    DIR = 0


class OutputPatchHW(PatchHW):
    DIR = 1


class InsertRouterHW(RegWindow):
    """The insert router's tables (src/rtl/insert_router_regs_axil.sv, LF8,
    2026-10-31): one window, one COMMIT for every table. CONFIG = [31:24] K
    (most inserts per channel), [23:16] S (slots per pool), [15:8] NP
    (pools), [7:0] the frames every insert point delays. ENTRY[k] at 0x100 +
    4k, 18 bits unsigned (the format is mixer_inserts' / insert_router_pkg's):
    RETURN per channel (inputs, buses, outputs, the mixer's N each), then
    SOURCE per pool slot. Rev 2 (2026-11-22, the dynamics): CONFIG[7:0] =
    KEYED (bit p: pool p has a KEY table, after SOURCE, one entry per slot);
    rev 1 had the frames per insert point there, which is K + 1."""

    ID = None
    IDS = (0x4952_5001, 0x4952_5002)

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        if self.ident not in self.IDS:
            raise RuntimeError(f"window at 0x{base:08x}: ID 0x{self.ident:08x}, expected the "
                               f"insert router (wrong bitstream or address map?)")
        self.rev = self.ident & 0xFF
        self.k = (self.config >> 24) & 0xFF
        self.slots = (self.config >> 16) & 0xFF
        self.pools = (self.config >> 8) & 0xFF
        self.keyed = (self.config & 0xFF) if self.rev >= 2 else 0
        self.delay_frames = self.k + 1

    def describe(self):
        keyed = [p for p in range(self.pools) if (self.keyed >> p) & 1]
        return (f"insert router, K {self.k}, {self.pools} pool(s) x {self.slots} slots, "
                f"{self.delay_frames} frames per insert point"
                + (f", keyed pool(s) {', '.join(map(str, keyed))}" if keyed else ""))

    def read_entry(self, k):
        return self.rd(REG_COEF0 + 4 * k)

    def set_tables(self, words):
        """words: {k: entry}; one COMMIT, so the whole edit lands in one frame."""
        self.write_coefs({k: int(v) & 0x3_FFFF for k, v in words.items()})

    def commits(self):
        return self.rd(REG_COMMITS)


class GainPoolHW(RegWindow):
    """The gain pool (the library's template block at 32 slots,
    lib_template_regs_axil, LF8): one gain per slot, in dB. CONFIG = [31:24]
    slots, [23:16] 0, [15:8] gain width, [7:0] gain fraction bits."""

    ID = 0x5450_5001

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.gain_width = (self.config >> 8) & 0xFF
        self.gain_frac = self.config & 0xFF

    def describe(self):
        return f"gain pool, {self.n} slots, Q{self.gain_width - self.gain_frac}.{self.gain_frac}"

    def set_bank_db(self, levels):
        """levels: {slot: dB}; one COMMIT. Returns {slot: dB applied}."""
        codes = {s: db_to_code(db, self.gain_frac, self.gain_width) for s, db in levels.items()}
        for s in codes:
            if not 0 <= s < self.n:
                raise IndexError(f"slot {s} outside {self.n} slots")
        self.write_coefs({s: code for s, (code, _a) in codes.items()})
        return {s: applied for s, (_c, applied) in codes.items()}

    def read_db(self, slot):
        return code_to_db(self.read_coef(slot), self.gain_frac)


class EqPoolHW(RegWindow):
    """The parametric EQ (the library's lib_svf_eq_regs_axil, 2026-11-17): an
    8 KB window. CONFIG = [31:24] slots, [23:16] bands, [15:8] AF, [7:0] MF;
    COEF[k] at 0x100 + 4k, k = (slot * bands + band) * 6 + j (j = a1 a2 a3
    m0 m1 m2), 26-bit signed. The words come from mixer_eq."""

    ID = 0x4551_5001
    SIZE = 0x2000

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.bands = (self.config >> 16) & 0xFF
        self.af = (self.config >> 8) & 0xFF
        self.mf = self.config & 0xFF

    def describe(self):
        return f"EQ, {self.n} slots x {self.bands} bands, a Q.{self.af}, m Q.{self.mf}"

    def set_words(self, words):
        """words: {k: signed int}; one COMMIT."""
        n = self.n * self.bands * 6
        for k in words:
            if not 0 <= k < n:
                raise IndexError(f"coefficient {k} outside {n}")
        self.write_coefs(dict(words))


class DynPoolHW(RegWindow):
    """The dynamics (the library's lib_dynamics_regs_axil, 2026-11-22): a 4 KB
    window. CONFIG = [31:24] slots, [23:16] lanes per entry (11), [15:8] LF,
    [7:0] SF; COEF[k] at 0x100 + 4k, k = (2 * slot + entry) * 11 + lane,
    23 bits (lib_dynamics_pkg). The words come from mixer_dyn."""

    ID = 0x4459_5001

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.lanes = (self.config >> 16) & 0xFF
        self.lf = (self.config >> 8) & 0xFF
        self.sf = self.config & 0xFF

    def describe(self):
        return f"dynamics, {self.n} slots, {self.lanes} lanes, LF {self.lf}, SF {self.sf}"

    def set_words(self, words):
        """words: {k: 23-bit value}; one COMMIT."""
        n = self.n * 2 * self.lanes
        for k in words:
            if not 0 <= k < n:
                raise IndexError(f"word {k} outside {n}")
        self.write_coefs(dict(words))


class PeakHW(RegWindow):
    """A peak-meter window (src/rtl/peak_regs_axil.sv, Phase 13): per-channel
    peak magnitudes of one zone. CONFIG = [31:24] channels, [23:16] TAP (0
    input, 1 bus, 2 output), [15:8] sample width; PEAK[c] at COEF[c], the
    largest |sample| (0 .. 2^23-1) over the frames since the previous SNAP.
    CTRL bit0 written = SNAP (close the window at the next frame strobe);
    BUSY/QUEUED read as for a commit. ONE reader: every SNAP starts a new
    window, so two readers would split the peaks between them (the OSC server
    is the reader on the board)."""

    ID = 0x504B_5001
    TAP = None
    TAP_NAMES = GainHW.TAP_NAMES
    SNAP_TIMEOUT_S = 0.05      # a snapshot takes about one frame (21 us)

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n = (self.config >> 24) & 0xFF
        self.tap = (self.config >> 16) & 0xFF
        self.width = (self.config >> 8) & 0xFF
        if self.TAP is not None and self.tap != self.TAP:
            raise RuntimeError(f"window at 0x{base:08x}: meter TAP {self.tap}, expected "
                               f"{self.TAP} ({self.TAP_NAMES.get(self.TAP)} meter; wrong address map?)")

    def describe(self):
        return (f"{self.TAP_NAMES.get(self.tap, f'tap {self.tap}')} meter, {self.n} channels, "
                f"{self.width}-bit")

    def request_snap(self):
        """Close the current window at the next frame strobe."""
        with self._lock:
            self.wr(REG_CTRL, 1)

    def wait_and_read(self):
        """Wait for the snapshot (BUSY and QUEUED clear), then read every
        channel's peak. Raises TimeoutError if the PL doesn't finish (no
        frames: mclk stopped)."""
        deadline = time.monotonic() + self.SNAP_TIMEOUT_S
        while self.rd(REG_CTRL) & 3:
            time.sleep(0)          # yield the GIL: the server's TCP threads keep running
            if time.monotonic() > deadline:
                raise TimeoutError(f"meter at 0x{self.base:08x}: snapshot not done "
                                   f"after {self.SNAP_TIMEOUT_S * 1000:.0f} ms (no audio frames?)")
        mask = (1 << self.width) - 1
        return [self.rd(REG_COEF0 + 4 * c) & mask for c in range(self.n)]

    def snapshot(self):
        self.request_snap()
        return self.wait_and_read()


class InputMeterHW(PeakHW):
    TAP = 0


class BusMeterHW(PeakHW):
    TAP = 1


class OutputMeterHW(PeakHW):
    TAP = 2


class DynMeterHW(PeakHW):
    """The dynamics' gain-reduction meters (2026-11-22): the same peak window,
    fed each slot's reduction (log2 units, 16 fraction bits, >= 0) instead of
    samples, so a PEAK is the deepest reduction since the last SNAP. TAP 3."""
    TAP = 3
    TAP_NAMES = {3: "dynamics reduction"}


class LinkStatHW(RegWindow):
    """A pcm_link status window (src/rtl/pcm_link_stat_regs.sv, Phase 8):
    read-only, same header, 0x00C = snapshot sequence. Counters are
    free-running and wrap at 32 bits; take differences (no CLEAR).
    CONFIG = [31:24] channels PL->PS, [23:16] channels PS->PL,
    [15:0] PS->PL FIFO depth in words."""

    ID = 0x4C4B_5001
    WORDS = ("frames_rx", "frames_tx", "underruns", "starved", "overruns",
             "tid_errors", "rx_fill", "rx_fill_low", "rx_fill_high", "flags")

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.n_tx = (self.config >> 24) & 0xFF
        self.n_rx = (self.config >> 16) & 0xFF
        self.fifo_words = self.config & 0xFFFF

    def describe(self):
        return (f"PS<->PL link, {self.n_rx} ch PS->PL, {self.n_tx} ch PL->PS, "
                f"FIFO {self.fifo_words} words")

    def status(self):
        return {"snapshots": self.rd(REG_COMMITS)}

    def read_all(self):
        """All words, from one snapshot when possible: re-read if the
        snapshot sequence moved while reading (a new one lands per frame)."""
        for _ in range(5):
            seq = self.rd(REG_COMMITS)
            vals = {n: self.rd(REG_COEF0 + 4 * k) for k, n in enumerate(self.WORDS)}
            if self.rd(REG_COMMITS) == seq:
                break
        vals["snapshots"] = seq
        vals["rx_running"] = bool(vals.pop("flags") & 1)
        return vals


U32 = 0xFFFF_FFFF


def mclk_ppm(cycles, seconds, nominal):
    """Frequency offset of mclk against the reference, in ppm, from a cycle
    count over a whole number of reference seconds."""
    return (cycles / (seconds * nominal) - 1.0) * 1e6


class MediaClockHW(RegWindow):
    """The media-clock meter's window (src/rtl/media_clock_stat_regs.sv,
    Phase 9 P9.3): mclk measured against a 1PPS on the gPTP second (the GEM
    TSU counter's bit 45, inverted). Read-only, same header, 0x00C = snapshot
    sequence; CONFIG = nominal mclk cycles per second (12,288,000). The PL
    only captures; frequency and phase are computed here (decision T2).
    Counts wrap at 32 bits (CYC_* every ~349 s): take differences mod 2^32."""

    ID = 0x4D43_5001
    WORDS = ("pps_count", "cyc_at_pps", "cyc_at_prev", "frames_at_pps",
             "phase_at_pps", "implausible", "cyc_now")

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.nominal = self.config

    def describe(self):
        return f"media-clock meter, nominal {self.nominal} mclk cycles per reference second"

    def status(self):
        return {"snapshots": self.rd(REG_COMMITS)}

    def read_all(self):
        """All words from one snapshot (re-read if a new one landed)."""
        for _ in range(5):
            seq = self.rd(REG_COMMITS)
            vals = {n: self.rd(REG_COEF0 + 4 * k) for k, n in enumerate(self.WORDS)}
            if self.rd(REG_COMMITS) == seq:
                break
        vals["snapshots"] = seq
        return vals

    def interval(self, v):
        """mclk cycles between the last two reference edges."""
        return (v["cyc_at_pps"] - v["cyc_at_prev"]) & U32

    def ref_alive(self, v):
        """True if a reference edge came within the last 1.5 s of mclk."""
        return v["pps_count"] > 0 and ((v["cyc_now"] - v["cyc_at_pps"]) & U32) < 1.5 * self.nominal


class MediaClockSteerHW(RegWindow):
    """The media-clock steering window (src/rtl/media_clock_ctrl_regs.sv,
    Phase 9 P9.4b): one RW word, RATE, driving the MMCM's fine phase shift,
    plus status. CONFIG = PSCLK in Hz; VCO_HZ and PS_DIV (steps per VCO
    period) are read-only words, so the conversion below uses what the
    hardware reports rather than constants.

    Sign convention here: ppm is the change applied to mclk's FREQUENCY,
    + = faster. The hardware's RATE is the opposite way round (> 0 = phase
    increments = slower), which this class hides."""

    ID = 0x4D53_5001
    REG_RATE = REG_COEF0 + 0x00
    REG_STEPS_INC = REG_COEF0 + 0x04
    REG_STEPS_DEC = REG_COEF0 + 0x08
    REG_DROPPED = REG_COEF0 + 0x0C
    REG_FLAGS = REG_COEF0 + 0x10
    REG_VCO_HZ = REG_COEF0 + 0x14
    REG_PS_DIV = REG_COEF0 + 0x18
    CYCLES_PER_STEP = 14          # PSEN, PSDONE 12 cycles later, next PSEN after it

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.psclk_hz = self.config
        self.vco_hz = self.rd(self.REG_VCO_HZ)
        self.ps_div = self.rd(self.REG_PS_DIV)
        self.step_s = 1.0 / (self.vco_hz * self.ps_div)       # phase per step, seconds
        self.max_ppm = self.psclk_hz / self.CYCLES_PER_STEP * self.step_s * 1e6

    def describe(self):
        return (f"media-clock steering, PSCLK {self.psclk_hz / 1e6:g} MHz, "
                f"step {self.step_s * 1e12:.3f} ps, max +/-{self.max_ppm:.1f} ppm")

    def status(self):
        f = self.rd(self.REG_FLAGS)
        return {"ppm": round(self.get_ppm(), 4), "locked": bool(f & 1),
                "steps_inc": self.rd(self.REG_STEPS_INC),
                "steps_dec": self.rd(self.REG_STEPS_DEC),
                "dropped": self.rd(self.REG_DROPPED)}

    def rate_for_ppm(self, ppm):
        """RATE register value (two's complement) for a frequency change of
        ppm (+ = faster), clamped to what the MMCM can do."""
        ppm = max(-self.max_ppm, min(self.max_ppm, ppm))
        steps_per_cycle = ppm * 1e-6 / self.step_s / self.psclk_hz
        rate = -int(round(steps_per_cycle * 2 ** 32))          # + ppm = decrements
        return rate & U32

    def ppm_for_rate(self, reg):
        rate = reg - (1 << 32) if reg & 0x8000_0000 else reg
        return -rate / 2 ** 32 * self.psclk_hz * self.step_s * 1e6

    def set_ppm(self, ppm):
        self.wr(self.REG_RATE, self.rate_for_ppm(ppm))
        return self.get_ppm()

    def get_ppm(self):
        return self.ppm_for_rate(self.rd(self.REG_RATE))


class TimecodeHW(RegWindow):
    """The timecode window (src/rtl/timecode_regs_axil.sv, 2026-11-18): one
    I/O port into an LTC decoder. CONFIG = [7:0] I/O ports. SOURCE = 0 off,
    p + 1 = port p. The rest is read-only, one snapshot per audio frame."""

    ID = 0x5443_5001
    REG_SOURCE = REG_COEF0 + 0x00
    REG_LOW = REG_COEF0 + 0x04
    REG_HIGH = REG_COEF0 + 0x08
    REG_FRAMES = REG_COEF0 + 0x0C
    REG_FRAME_SAMPLES = REG_COEF0 + 0x10
    REG_FLAGS = REG_COEF0 + 0x14
    REG_SNAPSHOTS = REG_COEF0 + 0x18

    def __init__(self, base, dev="/dev/mem"):
        super().__init__(base, dev)
        self.ports = self.config & 0xFF

    def describe(self):
        return f"timecode, {self.ports} I/O ports"

    def source(self):
        return self.rd(self.REG_SOURCE)

    def set_source(self, source):
        self.wr(self.REG_SOURCE, source)

    def read_frame(self):
        """(frames, low, high, frame_samples, signal, locked), one whole frame:
        it takes several reads, so they are repeated if a new frame landed."""
        for _ in range(5):
            frames = self.rd(self.REG_FRAMES)
            low, high = self.rd(self.REG_LOW), self.rd(self.REG_HIGH)
            samples, flags = self.rd(self.REG_FRAME_SAMPLES), self.rd(self.REG_FLAGS)
            if self.rd(self.REG_FRAMES) == frames:
                break
        return frames, low, high, samples, bool(flags & 1), bool(flags & 2)

    def status(self):
        frames, _low, _high, samples, signal, locked = self.read_frame()
        return {"source": self.source(), "signal": signal, "locked": locked,
                "frames": frames, "frame_samples": samples}


# name -> (physical base, class). Mirrors assign_bd_address; see ADDRESS MAP.
# (The Audio Formatter at 0x8010_0000 is driver-owned, not listed here.)
WINDOWS = {
    "matrix":   (0x8000_0000, MatrixHW),
    "linkstat": (0x8000_1000, LinkStatHW),     # Phase 8 bitstreams only
    "mclk":     (0x8000_2000, MediaClockHW),   # Phase 9 (phase9 bitstreams) only
    "mclkctl":  (0x8000_3000, MediaClockSteerHW),  # Phase 9 P9.4b bitstreams only
    "linkstat2": (0x8000_4000, LinkStatHW),    # link #2, Phase 9 P9.5 bitstreams only
    # Phase 12 (every PS bitstream from then on): the bus layer. "matrix" is
    # then the input matrix (input -> bus); "busmatrix" is bus -> output.
    "busmatrix": (0x8000_5000, MatrixHW),
    "inlevel":   (0x8000_6000, InputLevelHW),
    "buslevel":  (0x8000_7000, BusLevelHW),
    "outlevel":  (0x8000_8000, OutputLevelHW),
    # Phase 13: the peak meters on the level stages' outputs (decision M4)
    "inmeter":   (0x8000_9000, InputMeterHW),
    "busmeter":  (0x8000_A000, BusMeterHW),
    "outmeter":  (0x8000_B000, OutputMeterHW),
    # Phase 11 (H.3): link #3, the USB host front door (core channels 0-3)
    "linkstat3": (0x8000_C000, LinkStatHW),
    # Phase 15: the I/O patch (every PS bitstream from then on)
    "inpatch":   (0x8000_D000, InputPatchHW),
    "outpatch":  (0x8000_E000, OutputPatchHW),
    # LF8 (2026-10-31): the insert router and its pools
    "insert":    (0x8000_F000, InsertRouterHW),
    "gainpool":  (0x8001_0000, GainPoolHW),
    # 2026-11-18: the timecode display
    "timecode":  (0x8001_1000, TimecodeHW),
    # 2026-11-17: the EQ, 8 KB (0x8001_2000 .. 0x8001_3FFF)
    "eqpool":    (0x8001_2000, EqPoolHW),
    # 2026-11-22: the dynamics and its gain-reduction meters
    "dynpool":   (0x8001_4000, DynPoolHW),
    "dynmeter":  (0x8001_5000, DynMeterHW),
}

# The pools, in the router's pool order (fpgamixer_top: POOL_GAIN = 0): an
# explicit copy, like IO_PORTS. (insert type, window). The router's CONFIG
# must say this many pools; the router and every pool window are present
# together (an LF8 bitstream) or not at all.
POOLS = (("gain", "gainpool"), ("eq", "eqpool"), ("dyn", "dynpool"))

# The patch's windows: present together (a Phase 15 bitstream) or not at all.
PATCH = ("inpatch", "outpatch")

# The I/O ports, in port order: an explicit copy of fpgamixer_top's I/O port
# map (Phase 15), with the labels the pickers show (decision CS4). Port p is
# patch entry p + 1; entry 0 is None. Appended, never interleaved. The
# server checks the count against the patch windows' CONFIG.
IO_PORTS = (tuple(f"Analog {i}" for i in range(1, 5))     # link #3: the USB host interface
            + tuple(f"USB {i}" for i in range(1, 9))      # link #1: the computer (USB device)
            + tuple(f"AVB {i}" for i in range(1, 9)))     # link #2: the network

# The meters: present all together (a Phase 13 bitstream) or not at all.
METERS = ("inmeter", "busmeter", "outmeter")

# The bus layer's windows: present all together (a Phase 12 bitstream) or not
# at all (older ones, where "matrix" is input -> output).
BUS_LAYER = ("busmatrix", "inlevel", "buslevel", "outlevel")

COUNTERS = ("frames_rx", "frames_tx", "underruns", "starved", "overruns", "tid_errors")


def open_window(name, dev="/dev/mem"):
    base, cls = WINDOWS[name]
    return cls(base, dev)


def health_lines(open_fn=None):
    """The PL side of the health summary (hardening T4): the three links'
    counters (free-running: compare two summaries), mclk against gPTP, the
    steering, the patch. A window the bitstream lacks says so."""
    open_fn = open_fn or open_window
    out = []
    for name, label in (("linkstat3", "link3 (USB host)"), ("linkstat", "link1 (USB device)"),
                        ("linkstat2", "link2 (AVB)")):
        try:
            v = open_fn(name).read_all()
        except (RuntimeError, OSError) as e:
            out.append(f"{label}: absent ({e.__class__.__name__})")
            continue
        out.append(f"{label}: rx {v['frames_rx']} tx {v['frames_tx']} underruns {v['underruns']} "
                   f"starved {v['starved']} overruns {v['overruns']} tid_errors {v['tid_errors']} "
                   f"fill {v['rx_fill_low']}..{v['rx_fill_high']} "
                   f"{'running' if v['rx_running'] else 'NOT RUNNING'}")
    try:
        mc = open_fn("mclk")
        v = mc.read_all()
        alive = mc.ref_alive(v)
        ppm = mclk_ppm(mc.interval(v), 1, mc.nominal) if alive else float("nan")
        out.append(f"mclk: {ppm:+.3f} ppm vs gPTP (last second), reference "
                   f"{'alive' if alive else 'MISSING'}, pps {v['pps_count']} implausible {v['implausible']}")
    except (RuntimeError, OSError) as e:
        out.append(f"mclk: absent ({e.__class__.__name__})")
    try:
        s = open_fn("mclkctl").status()
        out.append(f"steer: {s['ppm']:+.4f} ppm, {'locked' if s['locked'] else 'MMCM NOT LOCKED'}, "
                   f"dropped {s['dropped']}")
    except (RuntimeError, OSError) as e:
        out.append(f"steer: absent ({e.__class__.__name__})")
    for name in PATCH:
        try:
            p = open_fn(name)
            used = sum(1 for c in range(p.n) if p.read_entry(c))
            out.append(f"{name}: {used} of {p.n} channels patched")
        except (RuntimeError, OSError) as e:
            out.append(f"{name}: absent ({e.__class__.__name__})")
    return out


def _main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "info":
        for name in WINDOWS:
            try:
                w = open_window(name)
            except RuntimeError as e:    # absent from this bitstream: say so, go on
                print(f"{name:9} @ 0x{WINDOWS[name][0]:08x}: not available ({e})")
                continue
            print(f"{name:9} @ 0x{w.base:08x}: {w.describe()}  ({RegWindow.describe(w)}), "
                  f"{w.status()}")
        return 0

    if cmd in ("link", "link2", "link3"):
        # link           one reading (link2 / link3: the same for link #2 / #3)
        # link <sec>     two readings <sec> apart: counter deltas and rates
        ls = open_window({"link": "linkstat", "link2": "linkstat2",
                          "link3": "linkstat3"}[cmd])
        a = ls.read_all()
        if len(argv) == 3:
            import time
            dt = float(argv[2])
            time.sleep(dt)
            b = ls.read_all()
            for n in COUNTERS:
                d = (b[n] - a[n]) & 0xFFFF_FFFF
                print(f"{n:12} +{d:<10} {d / dt:10.1f}/s")
            a = b
        else:
            for n in COUNTERS:
                print(f"{n:12} {a[n]}")
        print(f"rx_fill      {a['rx_fill']} words (low {a['rx_fill_low']}, "
              f"high {a['rx_fill_high']} since the stream started; 65535 = never ran)")
        print(f"rx_running   {a['rx_running']}   snapshots {a['snapshots']}")
        return 0

    if cmd == "mclk":
        # mclk           one reading: the last interval
        # mclk <sec>     watch for <sec> seconds: every interval, then the mean
        import time
        mc = open_window("mclk")
        v = mc.read_all()
        alive = mc.ref_alive(v)
        print(f"reference {'alive' if alive else 'NOT SEEN (no 1PPS in the last 1.5 s)'}, "
              f"{v['pps_count']} edges, {v['implausible']} implausible intervals")
        if len(argv) != 3:
            if v["pps_count"] >= 2:
                n = mc.interval(v)
                print(f"last interval {n} cycles = {mclk_ppm(n, 1, mc.nominal):+.3f} ppm vs gPTP, "
                      f"frame phase {v['phase_at_pps']} cycles at the second")
            return 0
        end = time.monotonic() + float(argv[2])
        ivals, last = [], v
        while time.monotonic() < end:
            time.sleep(0.25)
            v = mc.read_all()
            new = (v["pps_count"] - last["pps_count"]) & U32
            if new == 0:
                continue
            if new == 1 and v["implausible"] == last["implausible"]:
                n = mc.interval(v)
                ivals.append(n)
                print(f"#{v['pps_count']:<6} {n} cycles  {mclk_ppm(n, 1, mc.nominal):+9.3f} ppm  "
                      f"phase {v['phase_at_pps']:3}  frames {v['frames_at_pps']}")
            else:
                print(f"#{v['pps_count']:<6} skipped: {new} edges since the last read, "
                      f"implausible +{(v['implausible'] - last['implausible']) & U32}")
            last = v
        if ivals:
            total = sum(ivals)
            lo, hi = min(ivals), max(ivals)
            print(f"{len(ivals)} intervals: mean {mclk_ppm(total, len(ivals), mc.nominal):+.3f} ppm "
                  f"(single intervals {mclk_ppm(lo, 1, mc.nominal):+.3f} .. "
                  f"{mclk_ppm(hi, 1, mc.nominal):+.3f})")
        return 0

    if cmd == "steer":
        # steer          show the steering state
        # steer <ppm>    set mclk's frequency change by hand (+ = faster), open
        #                loop; the fpgamixer-mediaclock service overwrites it
        st = open_window("mclkctl")
        if len(argv) == 3:
            applied = st.set_ppm(float(argv[2]))
            print(f"rate set: {applied:+.4f} ppm (register 0x{st.rd(st.REG_RATE):08x})")
        print(f"{st.describe()}: {st.status()}")
        return 0

    def fmt(db):
        return f"{'off':>9}" if db == float("-inf") else f"{db:9.2f}"

    if cmd == "meter" and len(argv) == 3:
        # One SNAP + read. The OSC server is the meters' reader: this takes
        # the window away from its next sample (one meter update shows less).
        mt = open_window(argv[2])
        if not isinstance(mt, PeakHW):
            print(f"{argv[2]} is not a meter window ({', '.join(METERS)})")
            return 2
        print(mt.describe())
        for c, p in enumerate(mt.snapshot()):
            db = 20.0 * math.log10(p / (1 << 23)) if p else float("-inf")
            print(f"{c:>6} {p:#08x} {'silence' if not p else f'{db:7.2f} dBFS'}")
        return 0

    if cmd == "health":
        # Hardening T4: every PL counter worth watching, one line per window,
        # for a before/after comparison (fpgamixer-health adds the services).
        for line in health_lines():
            print(line)
        return 0

    if cmd == "patch":
        # Phase 15: both patch tables, with the port labels (read only; the
        # OSC server owns them, so set the patch through it)
        for name in PATCH:
            pt = open_window(name)
            print(pt.describe())
            for c in range(pt.n):
                e = pt.read_entry(c)
                label = "None" if e == 0 else (IO_PORTS[e - 1] if e <= len(IO_PORTS) else f"? {e}")
                print(f"{c:>6} {e:>3}  {label}")
        return 0

    if cmd == "inserts":
        # LF8: the router's tables, decoded (read only; the OSC server owns them)
        rt = open_window("insert")
        print(rt.describe())
        n = open_window("inlevel").n
        for k in range(3 * n + rt.pools * rt.slots):
            e = rt.read_entry(k)
            if not e:
                continue
            where = (f"RETURN {('in', 'bus', 'out')[k // n]} {k % n}" if k < 3 * n
                     else f"SOURCE {POOLS[(k - 3 * n) // rt.slots][0]}:{(k - 3 * n) % rt.slots}")
            kind, sel, age, idx = e >> 16, (e >> 12) & 0xF, (e >> 8) & 0xF, e & 0xFF
            what = (f"zone {sel} ch {idx} age {age}" if kind == 1 else
                    f"{POOLS[sel][0] if sel < len(POOLS) else sel}:{idx}" if kind == 2 else f"kind {kind}")
            print(f"  {where:<20} <- {what}")
        for typ, name in POOLS:
            pw = open_window(name)
            print(pw.describe())
        return 0

    if cmd == "timecode":
        # 2026-11-18: read only; the OSC server owns SOURCE
        import mixer_timecode
        tc = open_window("timecode")
        print(tc.describe())
        src = tc.source()
        print(f"source  {src}  {'Off' if src == 0 else IO_PORTS[src - 1] if src <= len(IO_PORTS) else '?'}")
        frames, low, high, samples, signal, locked = tc.read_frame()
        print(f"signal  {'yes' if signal else 'no'}   locked  {'yes' if locked else 'no'}")
        t = mixer_timecode.decode_ltc(low, high)
        when = "(not a valid time)" if t is None else (
            f"{t.hours:02d}:{t.minutes:02d}:{t.seconds:02d}{';' if t.drop else ':'}{t.frames:02d}")
        print(f"last    {when}   frames decoded {frames}, last frame {samples} samples")
        return 0

    if cmd == "level" and len(argv) == 5:
        lv = open_window(argv[2])
        if not isinstance(lv, GainHW):
            print(f"{argv[2]} is not a level window ({', '.join(BUS_LAYER[1:])})")
            return 2
        applied = lv.set_db(int(argv[3]), float(argv[4]))
        print(f"{argv[2]} ch {argv[3]}: {applied:.2f} dB, {lv.status()}")
        return 0

    # dump [window]; set <out> <in> <dB> [window]; identity [window]
    name = {"dump": 2, "set": 5, "identity": 2}.get(cmd)
    name = argv[name] if name is not None and len(argv) > name else "matrix"
    hw = open_window(name)
    if cmd == "dump" and isinstance(hw, GainHW):
        print(f"{hw.describe()}")
        for c in range(hw.n):
            print(f"{c:>6} {fmt(hw.read_db(c))}")
    elif cmd == "dump":
        print("out\\in " + "".join(f"{i:>9}" for i in range(hw.n_in)))
        for o in range(hw.n_out):
            print(f"{o:>6} " + "".join(fmt(hw.read_db(o, i)) for i in range(hw.n_in)))
    elif cmd == "set" and len(argv) in (5, 6) and isinstance(hw, MatrixHW):
        applied = hw.set_db(int(argv[2]), int(argv[3]), float(argv[4]))
        print(f"{name}: out {argv[2]} <- in {argv[3]}: {applied:.2f} dB, {hw.status()}")
    elif cmd == "identity" and isinstance(hw, MatrixHW):
        hw.set_bank_db({(o, i): (0.0 if o == i else OFF_DB)
                        for o in range(hw.n_out) for i in range(hw.n_in)})
        print(f"{name}: identity applied, {hw.status()}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
