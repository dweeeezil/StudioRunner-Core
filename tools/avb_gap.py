#!/usr/bin/env python3
"""
avb_gap: how long may our AVB stream pause before the Mac stops sending?

After a pause of about a minute the Mac stopped sending until it was
reconnected (docs/avb_engine_proposal_2026-12-21.md sec. 11). An engine that
crashes or is updated makes a shorter one. This tries 1, 5 and 30 s, by taking
the stream out of the engine's table and putting it back, and counts the Mac's
packets in every second. It stops at the first pause the Mac doesn't survive.

On the board, as root, with the Mac playing; ~70 s:

    sudo python3 avb_gap.py [SECONDS ...]

Audio from the board to the Mac is silent in the pauses. The table is put back
at the end, also after Ctrl-C.
"""
import os
import signal
import socket
import struct
import sys
import time

TABLE = "/run/fpgamixer/avb-streams"
NET = "end0"
AFTER = 10                      # seconds to watch after each pause
SOL_PACKET, ADD_MEMBERSHIP, MR_PROMISC, OUTGOING = 263, 1, 1, 4


def without_tx(table):
    return "".join(x for x in table.splitlines(True) if not x.startswith("tx "))


def write(text):
    """Complete or not at all: the engine reads it at any moment."""
    with open(TABLE + ".gap", "w") as f:
        f.write(text)
    os.replace(TABLE + ".gap", TABLE)


def stream_id(table):
    for line in table.splitlines():
        if line.startswith("rx 0 "):
            return bytes.fromhex(line.split()[2].replace(":", ""))
    return None


def is_stream(frame, sid):
    off = 18 if frame[12:14] == b"\x81\x00" else 14
    return frame[off - 2:off] == b"\x22\xf0" and frame[off] == 2 and frame[off + 4:off + 12] == sid


class Counter:
    """The stream's packets that reach the network port, however addressed."""

    def __init__(self, sid):
        self.sid = sid
        self.s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
        self.s.bind((NET, 0))
        self.s.setsockopt(SOL_PACKET, ADD_MEMBERSHIP,
                          struct.pack("iHH8s", socket.if_nametoindex(NET), MR_PROMISC, 0, b""))
        self.s.settimeout(0.05)

    def seconds(self, n):
        """Packets in each of the next n seconds."""
        out = []
        for _ in range(n):
            count, end = 0, time.monotonic() + 1
            while time.monotonic() < end:
                try:
                    data, addr = self.s.recvfrom(64)
                except socket.timeout:
                    continue
                count += addr[2] != OUTGOING and is_stream(data, self.sid)
            out.append(count)
        return out


def alive(counts):
    return min(counts[-3:]) > 4000


def show(counts):
    """8000 8000 8000 0 -> '8000 x3, 0'"""
    out = []
    for c in counts:
        c = round(c, -2)
        if out and abs(out[-1][0] - c) <= 200:
            out[-1][1] += 1
        else:
            out.append([c, 1])
    return ", ".join(f"{c}" + (f" x{n}" if n > 1 else "") for c, n in out)


def run(gaps, table, count):
    print(f"The Mac's packets per second (8000 = healthy)\n{'before':>14}: ", end="", flush=True)
    before = count(3)
    print(show(before), flush=True)
    if not alive(before):
        print("The Mac isn't sending: reconnect the board on the Mac, play something and "
              "start again.")
        return 1
    for gap in gaps:
        write(without_tx(table))
        during = count(gap)
        write(table)
        after = count(AFTER)
        ok = alive(after)
        print(f"{f'pause of {gap} s':>14}: {show(during)}; then {show(after)}: "
              f"{'the Mac goes on' if ok else 'THE MAC STOPPED'}", flush=True)
        if not ok:
            print("Reconnect the board on the Mac to get its audio back.")
            return 0
    print("The Mac survived every pause.")
    return 0


def main(argv):
    gaps = [int(a) for a in argv] or [1, 5, 30]
    with open(TABLE) as f:
        table = f.read()
    sid = stream_id(table)
    if sid is None or "\ntx " not in table:
        print("The engine isn't sending and receiving: is the Mac connected?")
        return 1
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return run(gaps, table, Counter(sid).seconds)
    except KeyboardInterrupt:
        return 1
    finally:
        with open(TABLE) as f:
            now = f.read()
        if now == without_tx(table):    # interrupted in a pause
            write(table)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
