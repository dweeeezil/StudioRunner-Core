#!/usr/bin/env python3
"""
The engine program end to end: two of them, "board" and "mac", over a virtual
cable, each with a made-up core (link_sim.c) that checks every sample. What
E3 has to get right is that what we send never pauses because something else
changed. Linux, gcc, no root; the cases run side by side, each in its own
private network:

    python3 test_engine.py [case ...]
    POOL=1 python3 test_engine.py [case ...]

POOL=1 (D3): the engine is built with link_pool.c, the port pool's link, and
each end's core is a simulated pool (pcmpool-sim, from fpgamixer-bridge-core)
that sends the pattern on the engine's ports out of the core and checks its
ports into the core, as link_sim.c does. The cases that break the link on
purpose (SIM_FAULT, link_sim.c's) don't run then: the pool's restarts are
libpcmpool's, tested by test_pcmpool.c.
"""
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
POOL = os.environ.get("POOL") == "1"
BC = os.path.join(HERE, "..", "..", "fpgamixer-bridge-core")
SRC = ("fpgamixer-avb-engine.c avb_engine.c avb_stream.c aaf.c pkt_io.c table.c "
       + (f"link_pool.c {BC}/pcmpool.c -I{BC}" if POOL else "link_sim.c"))
SIM_SRC = f"{BC}/pcmpool_sim.c -I{BC} -DPOOL_SIM_MAIN"
POOL_IN, POOL_OUT = 1, 9          # the engine's ports: in 1-8, out 9-16 (devd's numbers)
B_ID, M_ID, X_ID = "00:18:3E:05:06:48:0000", "00:23:A4:0D:54:94:0000", "00:11:22:33:44:55:0001"
B_MAC, M_MAC, X_MAC = "91:E0:F0:00:FE:00", "91:E0:F0:00:30:A1", "91:E0:F0:00:30:A2"
CABLE = """
ip link set lo up
ip link add vt0 numtxqueues 2 type veth peer name vt1 numtxqueues 2
for i in 0 1; do ip link add link vt$i name vt$i.2 type vlan id 2 egress-qos-map 3:3
ip link set vt$i up; ip link set vt$i.2 up; done
"""


class End:
    """One engine and its table."""

    def __init__(self, d, name, nic, tx, rx, how="software", env=None, audio="96 4 2 2000"):
        self.d, self.name, self.nic = d, name, nic
        self.how, self.audio = how, audio
        self.path = os.path.join(d, name)
        self.env = dict(os.environ, SIM_REPORT=self.path + ".sim", **(env or {}))
        self.log = open(self.path + ".log", "ab")
        self.set(tx, rx)
        self.start()

    def start(self):
        link = ["-l", "sim"]
        if POOL:
            pool = self.path + ".pool"
            if not getattr(self, "core", None):
                ppm = self.env.get("SIM_PPM", "0")
                self.core = subprocess.Popen(
                    [os.path.join(HERE, "pool_sim"), pool, "-m", ppm, "-s", "mono",
                     "-g", f"{POOL_OUT - 1},8", "-c", f"{POOL_IN - 1},8", "-o", self.path + ".sim"],
                    stdout=self.log, stderr=self.log)
                for _ in range(100):
                    if os.path.exists(pool) and os.path.getsize(pool) > 0:
                        break
                    time.sleep(0.01)
                time.sleep(0.05)
            self.env["FPGAMIXER_POOL"] = "sim:" + pool
            link = ["-l", f"pool:{POOL_IN}", "-L", f"pool:{POOL_OUT}"]
        self.p = subprocess.Popen([os.path.join(HERE, "engine_sim"), "-t", self.path + ".tab",
                                   "-c", "monotonic"] + link, env=self.env, stdout=self.log,
                                  stderr=self.log)

    def set(self, tx=None, rx=None, how=None, raw=None, audio=None):
        """tx, rx: (id, mac, format) or ''; None keeps it."""
        if tx is not None:
            self.tx = tx
        if rx is not None:
            self.rx = rx
        self.how, self.audio = how or self.how, audio or self.audio
        text = f"audio {self.audio}\nnet {self.nic} {self.nic}.2 2 3 {self.how}\n"
        if self.rx:
            text += "rx 0 {} {} {} 8 0 the other end\n".format(*self.rx)
        if self.tx:
            text += "tx 0 {} {} {} 8 0 {}\n".format(*(self.tx + (10000,))[:4])
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            f.write(raw if raw is not None else text + "end\n")
        os.replace(tmp, self.path + ".tab")

    def text(self):
        with open(self.path + ".log") as f:
            return f.read()

    def sim(self):
        """The core's latest counters."""
        try:
            with open(self.path + ".sim") as f:
                last = f.read().strip().splitlines()[-1].split()
        except (IndexError, FileNotFoundError):
            return dict.fromkeys(("good", "silent", "wrong", "jumps", "gaps", "delay"), 0)
        return {last[i]: float(last[i + 1]) for i in range(1, len(last), 2)}

    def end(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            self.p.wait(5)
        core = getattr(self, "core", None)
        if core is not None and core.poll() is None:
            core.send_signal(signal.SIGTERM)
            core.wait(5)
        return self.p.returncode

    def count(self, what):
        return int(re.findall(what + r" (\d+)", self.text())[-1])


class Failed(Exception):
    pass


def check(ok, what):
    if not ok:
        raise Failed(what)


def wait(cond, what, seconds=4.0):
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            raise Failed("waited for: " + what)
        time.sleep(0.02)


B32, M32 = (B_ID, B_MAC, "S32_BE"), (M_ID, M_MAC, "S32_BE")
B24, M24 = (B_ID, B_MAC, "S24_3BE"), (M_ID, M_MAC, "S24_3BE")


def pair(d, **k):
    board = End(d, "board", "vt0", B32, M32, **k)
    mac = End(d, "mac", "vt1", M32, B32)
    wait(lambda: board.sim()["good"] > 4800 and mac.sim()["good"] > 4800, "audio both ways")
    time.sleep(0.4)                             # both have found the right time
    return board, mac


def unbroken(e, since, what):
    now = e.sim()
    check(now["good"] > since["good"] + 4800, f"{what}: audio goes on")
    for k in ("silent", "wrong", "jumps", "gaps"):
        check(now[k] == since[k], f"{what}: {k} {since[k]:.0f} -> {now[k]:.0f}")


def plain(d, how="software"):
    board, mac = pair(d, how=how)
    b, m = board.sim(), mac.sim()
    time.sleep(1.5)
    unbroken(board, b, "at the board")
    unbroken(mac, m, "at the mac")
    check(board.end() == 0 and mac.end() == 0, "clean ends")
    for e in (board, mac):
        for w in ("lost", "late", "early", "wrong format", "refused", "dropped"):
            check(e.count(w) == 0, f"{e.name}: {w} {e.count(w)}")
        # one while a receiver that is starting finds the right time
        check(e.count("re-centred") <= 1, f"{e.name}: re-centred {e.count('re-centred')}")
    # captured in a block (2 ms), presented 10 ms later, margin 2 ms, played in
    # the block after; the pool counts the queue to the core too (2 x 2 ms),
    # which link_sim.c's core leaves out (it checks a block when it is written)
    q = 4 if POOL else 0
    check(12 + q <= b["delay"] <= 16 + q, f"delay {b['delay']}")


def direct(d):
    plain(d, "hardware")


def joined(nic="vt0"):
    """The stream addresses this port asks the network for. This cable carries
    everything anyway; a real network chip and a switch don't."""
    with open("/proc/net/dev_mcast") as f:
        rows = [x.split() for x in f]
    return sorted(x[4].upper() for x in rows if x[1] == nic and x[4].startswith("91e0f0"))


def rx_changes(d):
    """Connecting, disconnecting and format changes on the receiving side."""
    board, mac = pair(d)
    mine, other = M_MAC.replace(":", ""), X_MAC.replace(":", "")
    check(joined() == [mine], f"joined: {joined()}")
    m = mac.sim()
    board.set(rx="")
    wait(lambda: "rx 0: none" in board.text(), "the stream's removal")
    wait(lambda: joined() == [], "leaving its address")
    time.sleep(0.3)
    s = board.sim()["silent"]
    time.sleep(0.3)
    check(board.sim()["silent"] >= s + 9600, "silence without a stream")
    board.set(rx=(X_ID, X_MAC, "S32_BE"))       # one that isn't there
    time.sleep(0.4)
    check(joined() == [other], f"joined: {joined()}")
    g = board.sim()["good"]
    board.set(rx=M32)
    wait(lambda: board.sim()["good"] > g + 9600, "audio again")
    check(joined() == [mine], f"joined: {joined()}")
    mac.set(tx=M24)                             # the talker's format, then ours
    board.set(rx=M24)
    g = board.sim()["good"]
    wait(lambda: board.sim()["good"] > g + 9600, "audio in 24 bits")
    unbroken(mac, m, "what we send")
    check(board.sim()["wrong"] == 0, "no wrong samples")
    mac.end()
    check(mac.count("lost") == 0 and mac.count("re-centred") == 0, "every packet arrived")


def hold(d):
    """Nothing is sent before the table says so; the shaper is settled then."""
    board = End(d, "board", "vt0", "", M32)
    mac = End(d, "mac", "vt1", M32, B32)
    wait(lambda: board.sim()["good"] > 4800, "audio to the board")
    time.sleep(0.5)
    check(mac.sim()["good"] == 0 and "audio arrives" not in mac.text(), "nothing sent yet")
    b = board.sim()
    board.set(tx=B32, how="hardware")
    wait(lambda: mac.sim()["good"] > 4800, "audio to the mac")
    check("spaced by the network chip" in board.text(), "through the chip's shaper")
    unbroken(board, b, "receiving meanwhile")
    m = mac.sim()
    board.set(tx="")                            # and off again
    wait(lambda: mac.sim()["silent"] > m["silent"] + 4800, "silence")
    check(board.p.poll() is None, "the board runs")


def tx_changes(d):
    """The Mac sets our format and transit time while we send."""
    board, mac = pair(d)
    mac_lost = lambda: mac.count("lost")
    board.set(tx=B32 + (11000,))                # 1 ms later: 48 frames of silence
    time.sleep(0.6)
    m = mac.sim()
    check(m["wrong"] == 0 and m["gaps"] <= 1, f"one gap at most: {m}")
    board.set(tx=B24 + (11000,))
    mac.set(rx=B24)
    g = mac.sim()["good"]
    wait(lambda: mac.sim()["good"] > g + 9600, "audio in 24 bits")
    check(mac.sim()["wrong"] == 0, "no wrong samples")
    m = mac.sim()
    time.sleep(0.4)
    unbroken(mac, m, "after the changes")
    mac.end()
    check(mac_lost() == 0, "the packets' numbers went on")


def peer_dies(d):
    board, mac = pair(d)
    mac.p.kill()
    mac.p.wait()
    wait(lambda: "STOPPED arriving" in board.text(), "the stop in the log")
    time.sleep(0.2)                             # what was still on its way
    s = board.sim()
    time.sleep(0.4)
    check(board.sim()["good"] == s["good"], "silence")
    mac.start()
    wait(lambda: board.sim()["good"] > s["good"] + 4800, "audio again")
    check(board.text().count("audio arrives") == 2, "the return in the log")
    check(board.sim()["wrong"] == 0, "no wrong samples")


def bad_table(d):
    board, mac = pair(d)
    b, m = board.sim(), mac.sim()
    good = open(board.path + ".tab").read()
    for raw in ("", good.replace("end\n", ""), good.replace("S32_BE", "S16_BE"), "nonsense\n"):
        n = board.text().count("going on with the last good one")
        board.set(raw=raw)
        wait(lambda: board.text().count("going on with the last good one") > n, "a complaint")
    board.set()                                 # the same as before
    time.sleep(0.3)
    unbroken(board, b, "receiving")
    unbroken(mac, m, "sending")


def real_table(d):
    """The table and the shaper as avb_net.py really makes them. This cable has
    no shaper of its own, so the kernel's has to stay in place and be used."""
    sys.path.insert(0, os.environ.get("FPGAMIXER_TOOLS") or
                    os.path.join(HERE, *[".."] * 5, "tools"))
    import avb_net
    conf = os.path.join(d, "avb.conf")
    src = os.environ.get("AVB_CONF") or os.path.join(HERE, "../../fpgamixer-avb/files/avb.conf")
    with open(src) as f, open(conf, "w") as g:
        g.write(f.read().replace("parent = end0", "parent = vt0"))
    avb_net.RUNTIME = os.path.join(d, "rt")
    c = avb_net.load_config(conf)
    for cmd in avb_net.net_commands(c)["qdiscs"]:
        subprocess.run(cmd, check=True)
    held = avb_net.stream_table(c)
    how = avb_net.shape_in_hardware(c)
    check(how == "software", f"a virtual cable has no shaper: {how}")
    tc = subprocess.run(["tc", "qdisc", "show", "dev", "vt0"], capture_output=True, text=True)
    check("idleslope 20000" in tc.stdout and "offload 0" in tc.stdout, tc.stdout)
    avb_net.write_runtime(rx={"addr": M_MAC, "streamid": M_ID, "format": "S32_BE",
                              "name": "the other end"}, tx_format="S32_BE", send=how,
                          path=avb_net.RUNTIME)
    board = End(d, "board", "vt0", "", "")
    board.set(raw=held)
    mac = End(d, "mac", "vt1", M32, B32)
    time.sleep(0.5)
    check(not mac.sim()["good"], "nothing sent yet")
    board.set(raw=avb_net.stream_table(avb_net.apply_runtime(c, avb_net.RUNTIME)))
    wait(lambda: mac.sim()["good"] > 9600 and board.sim()["good"] > 9600, "audio both ways")
    check("going on with" not in board.text(), "every table was good")
    m = mac.sim()
    time.sleep(0.5)
    unbroken(mac, m, "through the kernel's shaper")


def setup_change(d):
    board, _mac = pair(d)
    board.set(audio="48 4 2 2000")
    check(board.p.wait(3) == 0 and "starting again" in board.text(), "it ends, to be restarted")


def off_clock(d):
    """A talker on its own clock is named, with roughly how far it is off."""
    board = End(d, "board", "vt0", B32, M32)
    End(d, "mac", "vt1", M32, B32, env={"SIM_PPM": "200"})
    wait(lambda: "its clock is off" in board.text(), "the message", 24)
    ppm = int(re.search(r"the other end: its clock is off .* about (\d+) ppm", board.text())[1])
    check(120 <= ppm <= 280, f"about 200 ppm, not {ppm}")


def link_lost(d, ways=("to",)):
    """A break of the link to the core, each way: back by itself."""
    for way in ways:
        os.mkdir(os.path.join(d, way))
        board, mac = pair(os.path.join(d, way), env={"SIM_FAULT": f"{way} 1.5 lose"})
        # a restart on a busy machine starts a little late; the engine finds
        # the right time within the next second, at the cost of a click
        time.sleep(2.6)
        b, m = board.sim(), mac.sim()
        time.sleep(0.4)
        unbroken(board, b, f"{way}: receiving")
        unbroken(mac, m, f"{way}: sending")
        check(b["wrong"] == m["wrong"] == 0, "no wrong samples")
        board.end()
        mac.end()
        check(board.text().count("xruns 1") == 1, "counted")
        check(not re.search("clock steps [1-9]", board.text()), "taken for a clock that jumped")


def link_lost_from(d):
    link_lost(d, ("from",))


def link_dead(d):
    board, _mac = pair(d, env={"SIM_FAULT": "from 1.0 die"})
    check(board.p.wait(4) == 1, "it ends with an error, to be restarted")


CASES = {f.__name__: f for f in (plain, direct, rx_changes, hold, tx_changes, peer_dies,
                                 bad_table, real_table, setup_change, off_clock)
         + (() if POOL else (link_lost, link_lost_from, link_dead))}


def outside(case):
    r = subprocess.run(["unshare", "-Urn", sys.executable, os.path.abspath(__file__), "--inside",
                        case], capture_output=True, text=True, timeout=60)
    return case, r.returncode, (r.stdout + r.stderr).strip()


def inside(case):
    subprocess.run(["sh", "-ec", CABLE], check=True)
    ends = []
    init = End.__init__
    End.__init__ = lambda self, *a, **k: (ends.append(self), init(self, *a, **k))[1]
    with tempfile.TemporaryDirectory(prefix="avbeng") as d:
        try:
            CASES[case](d)
            for e in ends:                      # the sanitizers' findings
                e.end()
                check("runtime error" not in e.text() and "Sanitizer" not in e.text(),
                      e.name + ": " + e.text()[-1500:])
        except Exception as x:                  # noqa: BLE001
            print(f"{type(x).__name__}: {x}")
            for e in ends:
                print(f"--- {e.name}: {e.sim()}\n{e.text()[-1500:]}")
            return 1
        finally:
            for e in ends:
                for proc in (e.p, getattr(e, "core", None)):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
    return 0


def main(argv):
    if argv[:1] == ["--inside"]:
        return inside(argv[1])
    cc = subprocess.run(f"gcc -g -O2 -Wall -Wextra -fsanitize=address,undefined -o engine_sim {SRC}"
                        " -lpthread", shell=True, cwd=HERE, capture_output=True, text=True)
    if cc.stderr:
        print(cc.stderr)
    if cc.returncode:
        return 1
    if POOL:
        cc = subprocess.run(f"gcc -g -O2 -Wall -Wextra -o pool_sim {SIM_SRC}", shell=True,
                            cwd=HERE, capture_output=True, text=True)
        if cc.returncode or cc.stderr:
            print(cc.stderr)
            return 1
    bad = 0
    # two engines a case: no more cases at once than leave each its core
    with ThreadPoolExecutor(max(1, min(6, (os.cpu_count() or 2) // 2))) as ex:
        for case, rc, out in ex.map(outside, argv or CASES):
            print(f"{'FAIL' if rc else 'PASS'} {case}{chr(10) + out if rc else ''}", flush=True)
            bad += rc != 0
    print(f"{'FAIL' if bad else 'PASS'}: {len(argv or CASES) - bad} of {len(argv or CASES)} cases")
    return bad != 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
