#!/usr/bin/env python3
"""
avb_load: the PC's half of step E2b (docs/avb_engine_proposal_2026-12-21.md
sec. 9). Logs in to the board, starts the receive test there, and sends it
ordinary UDP packets as big as AVB's and as often as the board asks: up to
64,000 a second (~126 Mb/s), as 8 AVB talkers would. Standard library only.

    python tools/avb_load.py [BOARD]        # default 10.0.0.2

It asks for the board's password twice (ssh, then sudo). It sends only to the
board, only while the board keeps asking, and stops when the test ends.
"""
import argparse
import socket
import subprocess
import sys
import time

CONTROL, DATA = 47110, 47111        # as in bench_avb.c
PAYLOAD = b"\0" * 192               # 234 bytes of Ethernet frame, as a class A packet


class Pacer:
    """When packets are due: `rate` a second, in groups of `bunch`."""

    def __init__(self):
        self.rate, self.bunch, self.next, self.heard = 0, 1, 0.0, 0.0

    def command(self, text, now):
        """'send RATE BUNCH' or 'stop'. False: finished."""
        self.heard = now
        word = text.split()
        if word[:1] == ["stop"]:
            return False
        if word[:1] == ["send"] and len(word) == 3:
            rate, bunch = min(max(int(word[1]), 0), 100_000), min(max(int(word[2]), 1), 64)
            if (rate, bunch) != (self.rate, self.bunch):
                self.rate, self.bunch, self.next = rate, bunch, now
        return True

    def due(self, now):
        """Packets to send at `now`: 0 or one group."""
        if not self.rate or now - self.heard > 1.0 or now < self.next:
            return 0
        self.next += self.bunch / self.rate
        if now - self.next > 0.005:             # held up: don't send it all at once
            self.next = now
        return self.bunch


def run(board, alive):
    ctl = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ctl.connect((board, CONTROL))       # hears only the board
    ctl.setblocking(False)
    data = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data.connect((board, DATA))
    pace, hello, look, clock = Pacer(), 0.0, 0.0, time.perf_counter
    while True:
        now = clock()
        if now >= look:
            look = now + 0.01
            try:
                if not pace.command(ctl.recv(64).decode("ascii", "replace"), now):
                    return True
            except OSError:                     # nothing said, or not there yet
                pass
            if now >= hello:
                hello = now + 0.1
                try:
                    ctl.send(b"hello")
                except OSError:
                    pass
                if not alive() or (pace.heard and now - pace.heard > 10):
                    return False
        n = pace.due(now)
        for _ in range(n):
            try:
                data.send(PAYLOAD)
            except OSError:                     # nobody listening there right now
                pass
        if not n and not pace.rate:
            time.sleep(0.005)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("board", nargs="?", default="10.0.0.2")
    ap.add_argument("--user", default="amd-edf")
    ap.add_argument("--no-ssh", action="store_true", help="the test is started by hand")
    a = ap.parse_args()
    board = socket.gethostbyname(a.board)
    if a.no_ssh:
        run(board, lambda: True)
        return 0
    ssh = subprocess.Popen(["ssh", "-t", f"{a.user}@{a.board}", "sudo sh avb-bench.sh receive"])
    try:
        run(board, lambda: ssh.poll() is None)
        return ssh.wait()
    except KeyboardInterrupt:
        return ssh.wait()


if __name__ == "__main__":
    sys.exit(main())
