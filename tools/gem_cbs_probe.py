#!/usr/bin/env python3
"""
gem_cbs_probe: does this chip's Ethernet MAC (GEM) have the 802.1Qav
credit-based shaper? (docs/avb_engine_proposal_2026-12-21.md)

The Linux driver (macb) has the code for it but switches it on for Versal
only. This asks the hardware: the two idle-slope registers keep what is
written to them if the shaper is there, and read back 0 if it isn't. The
shaper stays off throughout (its enable bits are never written) and the
registers are put back, so traffic is not affected. If a shaper is already
on, nothing is written.

Run on the board, as root:   sudo python3 gem_cbs_probe.py [interface]
"""
import ctypes
import mmap
import os
import re
import sys

MODULE_ID, DCFG6 = 0x0FC, 0x294                 # macb.h: MACB_MID, GEM_DCFG6
CBS_CONTROL, SLOPE_A, SLOPE_B = 0x4BC, 0x4C0, 0x4C4
PATTERNS = (0x5A5A5A5A, 0x00A5C300)


def gem_base(ifname):
    """The MAC's physical address, from its sysfs name (ff0b0000.ethernet)."""
    name = os.path.basename(os.path.realpath(f"/sys/class/net/{ifname}/device"))
    m = re.fullmatch(r"([0-9a-f]+)\.ethernet", name)
    if not m:
        raise SystemExit(f"{ifname}: device '{name}' is not a memory-mapped Ethernet MAC")
    return int(m.group(1), 16)


def probe(rd, wr):
    """'yes', 'no', 'in use' or 'partly', with the readings. rd/wr: 32-bit."""
    if rd(CBS_CONTROL) & 3:
        return "in use", {}
    seen = {}
    for reg in (SLOPE_A, SLOPE_B):
        old = rd(reg)
        got = []
        try:
            for p in PATTERNS:
                wr(reg, p)
                got.append(rd(reg))
        finally:
            wr(reg, old)
        seen[reg] = got
    if all(g == list(PATTERNS) for g in seen.values()):
        return "yes", seen
    if not any(any(g) for g in seen.values()):
        return "no", seen
    return "partly", seen


def main():
    ifname = sys.argv[1] if len(sys.argv) > 1 else "end0"
    base = gem_base(ifname)
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    mem = mmap.mmap(fd, 4096, offset=base)

    def rd(off):
        return ctypes.c_uint32.from_buffer(mem, off).value

    def wr(off, v):
        ctypes.c_uint32.from_buffer(mem, off).value = v

    print(f"{ifname}: GEM at {base:#x}, module ID {rd(MODULE_ID):#010x}, "
          f"design config 6 {rd(DCFG6):#010x}, CBS control {rd(CBS_CONTROL):#x}")
    verdict, seen = probe(rd, wr)
    for reg, got in seen.items():
        print(f"  {reg:#x}: wrote {' '.join(f'{p:#010x}' for p in PATTERNS)}, "
              f"read {' '.join(f'{g:#010x}' for g in got)}, restored to {rd(reg):#x}")
    print(f"hardware shaper: {verdict}")


if __name__ == "__main__":
    main()
