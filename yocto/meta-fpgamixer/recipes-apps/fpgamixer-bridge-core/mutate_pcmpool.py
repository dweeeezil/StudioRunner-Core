#!/usr/bin/env python3
"""Mutants of pcmpool.c (libpcmpool, D3 stage 3) against test_pcmpool.c.

On any Linux host, no root, in this directory:
    python3 mutate_pcmpool.py
Each mutant must make the test FAIL; work copies in /tmp/ppm. They run side
by side; each test takes ~10 s. Left out as equivalent: unwrap without the
sign (the counters never go back), "first > ports" (count > ports - first
refuses it then).
"""
import os, shutil, subprocess, sys
from concurrent.futures import ThreadPoolExecutor

SRC = open("pcmpool.c").read()
BUILD = "gcc -Wall -Wextra -O2 -o t test_pcmpool.c pcmpool.c pcmpool_sim.c -lpthread"
M = [
    ("unwrap: takes the low word", "*last += (int32_t)(now - (uint32_t)*last);", "*last = now;"),
    ("no ID check", "if (id != POOL_STAT_ID || !p->ports", "if (!p->ports"),
    ("ports from the wrong field", "p->ports = rd(p, POOL_CONFIG) & 0xFFFF;", "p->ports = rd(p, POOL_CONFIG) & 0xFF;"),
    ("ring one too small", "p->ring = 1u << log2;", "p->ring = 1u << (log2 - 1);"),
    ("wait: a timeout counts as a wake", "\tif (k == 0)\n\t\treturn 0;", "\tif (k == 0)\n\t\treturn 1;"),
    ("wait: missed off by one", "*missed = n32 - 1;", "*missed = n32;"),
    ("bounds: count not checked", " || count > p->ports - first", ""),
    ("restart: no LEAD floor", "if (queue < POOL_LEAD)\n\t\t\tqueue = POOL_LEAD;", "if (queue < 0)\n\t\t\tqueue = 0;"),
    ("restart: queue past the ring", "if (queue > (long)b->p->ring - 1)", "if (queue > (long)b->p->ring + 8)"),
    ("restart: from the core one late", "b->pos = pool_tx_last(b->p) + 1;", "b->pos = pool_tx_last(b->p) + 2;"),
    ("restart: from the core one early", "b->pos = pool_tx_last(b->p) + 1;", "b->pos = pool_tx_last(b->p);"),
    ("write: late test < 0", "if (b->pos - next < POOL_LEAD) {", "if (b->pos - next < 0) {"),
    ("write: late not counted", "\t\tb->late++;\n\t\treturn -EPIPE;", "\t\treturn -EPIPE;"),
    ("write: room a frame more", "room = (long)(next + p->ring - b->pos);", "room = (long)(next + p->ring + 1 - b->pos);"),
    ("write: no room check", "\tif (room <= 0)\n\t\treturn -EAGAIN;\n", ""),
    ("write: wrong slot", "* POOL_SLOTS + b->first;\n\t\tmemcpy(slot, in", "* POOL_SLOTS;\n\t\tmemcpy(slot, in"),
    ("write: pos not moved", "\tb->pos += n;\n\treturn n;\n}\n\nvoid pool_skip", "\treturn n;\n}\n\nvoid pool_skip"),
    ("oldest: a frame older", "return last + 2 - p->ring;", "return last + 1 - p->ring;"),
    ("avail: lost not counted", "\t\tb->lost++;\n\t\treturn -EPIPE;\n\t}\n\treturn (long)", "\t\treturn -EPIPE;\n\t}\n\treturn (long)"),
    ("avail: one more", "return (long)(last + 1 - b->pos);", "return (long)(last + 2 - b->pos);"),
    ("avail: no lost check", "\tif (b->pos < oldest(b->p, last)) {\n\t\tb->lost++;\n\t\treturn -EPIPE;\n\t}\n", ""),
    ("read: wrong slot", "* POOL_SLOTS + b->first;\n\t\tmemcpy(out", "* POOL_SLOTS;\n\t\tmemcpy(out"),
    ("read: pos not moved", "\t\treturn -EPIPE;\n\t}\n\tb->pos += n;\n\treturn n;\n}",
     "\t\treturn -EPIPE;\n\t}\n\treturn n;\n}"),
]


def run(m):
    name, old, new = m
    n = SRC.count(old)
    if n != 1:
        return name, None, f"'old' found {n} times"
    d = f"/tmp/ppm/{abs(hash(name))}"
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    open(f"{d}/pcmpool.c", "w").write(SRC.replace(old, new))
    for f in ("pcmpool.h", "pcmpool_sim.c", "pcmpool_sim.h", "test_pcmpool.c"):
        shutil.copy(f, d)
    r = subprocess.run(f"cd {d} && {BUILD} && timeout 60 ./t", shell=True, capture_output=True, text=True)
    out = [l for l in (r.stdout + r.stderr).splitlines() if "FAIL" in l or "error" in l]
    return name, r.returncode != 0, out[0].strip() if out else ""


base = subprocess.run(f"{BUILD} -o /tmp/ppm_base && /tmp/ppm_base", shell=True, capture_output=True, text=True)
print("baseline:", (base.stdout.strip().splitlines() or ["?"])[-1])
if base.returncode != 0:
    sys.exit("baseline fails")
ok = True
with ThreadPoolExecutor(max(1, (os.cpu_count() or 2) // 2)) as ex:
    for name, killed, why in ex.map(run, M):
        if killed is None:
            print(f"BAD MUTANT {name}: {why}")
            ok = False
            continue
        ok &= killed
        print(f"{'KILLED ' if killed else 'SURVIVED'} {name}: {why}")
print("ALL KILLED" if ok else "SURVIVORS")
sys.exit(0 if ok else 1)
