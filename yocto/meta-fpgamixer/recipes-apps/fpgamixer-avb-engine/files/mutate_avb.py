#!/usr/bin/env python3
"""
Plants one bug at a time in the AVB engine and runs its tests: each must be
caught. Linux, gcc:  python3 mutate_avb.py ALSA_HEADERS [first [last]]
(in this folder; works on a copy; FPGAMIXER_TOOLS and AVB_CONF must be set)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ALSA = sys.argv[1]
HERE = os.path.dirname(os.path.abspath(__file__))
S, A, E, K = "avb_stream.c", "aaf.c", "avb_engine.c", "pkt_io.c"
T, L, P = "table.c", "link_alsa.c", "fpgamixer-avb-engine.c"
# (file, text, replacement); the text must occur exactly once
MUTANTS = [
    (A, "h[1] = 0x81;", "h[1] = 0x80;"),
    (A, "NSR_48K << 4 |", "NSR_48K << 3 |"),
    (A, "return len >= AAF_HDR + ((size_t)want[20] << 8 | want[21]);", "return 1;"),
    (A, "0xFF, 0xFF, 0x10, 0x00 };", "0xFF, 0xFF, 0x00, 0x00 };"),
    (A, "out[i] = (int32_t)__builtin_bswap32(v) >> 8;", "out[i] = (int32_t)(__builtin_bswap32(v) >> 8);"),
    (A, "for (; frames--; in += stride,", "for (; frames--; in += channels,"),
    (S, "tl->late >= AHEAD_N", "tl->late > AHEAD_N"),
    (S, "phase < -BACK_NS ||", "0 ||"),
    (S, "if (phase < tl->min_phase)", "if (phase > tl->min_phase || tl->min_phase == INT64_MAX)"),
    (S, "tl->t_ns += tl->period_ns + tl->trim;", "tl->t_ns += tl->period_ns;"),
    (S, "const int64_t d = (int32_t)(", "const int64_t d = (uint32_t)("),
    (S, "const int step = (int8_t)(seq - s->seq);", "const int step = (uint8_t)(seq - s->seq);"),
    (S, "s->phase += err * 4;", ";"),
    (S, "s->phase = 0; ", ";"),
    (S, "if (++s->misfits >= MISFITS)", "if (++s->misfits >= 1)"),
    (S, "s->misfits = 0;\n\t\ts->phase", "s->phase"),
    (S, "s->lost += step - 1;", "s->lost += step;"),
    (S, "if ((int8_t)(seq - s->seq) > 0) {", "if (1) {"),
    (S, "if (at + f >= from)", "if (1)"),
    (S, "if (at + AAF_FRAMES > from + AVB_RING_FRAMES)", "if (at > from + AVB_RING_FRAMES)"),
    (S, "if (at >= from && pos + AAF_FRAMES <= AVB_RING_FRAMES)", "if (at >= from)"),
    (S, "s->locked = 0;", ";"),
    (S, "memset(in, 0, n * bytes);", ";"),
    (S, "if (!timed)\n\t\t\treturn;", ""),
    (S, "s->bad_format++;\n\t\treturn;", "s->bad_format++;"),
    (S, "aaf_stamp(pdu, s->seq++,", "aaf_stamp(pdu, s->seq,"),
    (S, "in + s->first, stride", "in, stride"),
    (E, "- r->margin_ns;", ";"),
    (E, "if (++i >= r->n)", "if (++i > r->n)"),
    (E, "ptime += AAF_PDU_NS;", ";"),
    (E, "in += AAF_FRAMES * stride;", ";"),
    (E, "t->s[k % t->n].dst", "t->s[0].dst"),
    (K, "tx->tci = prio << 13 | vlan;", "tx->tci = prio << 13;"),
    # E3
    (S, "tl->settle = AVB_SETTLE_BLOCKS - 1;", ";"),
    (S, "if (tl->ticked)", "if (0)"),
    (S, "s->slips++;", ";"),
    (S, "if (at - frame < s->spare)", "if (at - frame > s->spare)"),
    (E, "s->first == c[i].first)\n\t\t\tcontinue;", "s->first == c[i].first)\n\t\t\t;"),
    (E, "s->format == c[i].format &&", ""),
    (E, "s->channels == c[i].channels &&", ""),
    (E, "i < r->n && ", ""),
    (E, "s->id == c[i].id ? s->seq : 0", "1 ? s->seq : 0"),
    (E, "s->id == c[i].id ? s->seq : 0", "0 ? s->seq : 0"),
    (E, "ptime + t->s[i].transit_ns", "ptime + t->s[0].transit_ns * 0"),
    (T, 'return bad(err, en, no, "no end line");', "return 0;"),
    (T, "if (c->id)", "if (0)"),
    (T, "ch > link_ch - first", "0"),
    (T, "if (all[i].id == c->id)", "if (0)"),
    (T, "if (!t->tx[i].id)", "if (0)"),
    (T, "t->queue < 2 ||", ""),
    (T, "|| !a->tx_n)", "|| 1)"),
    (T, "a->margin_us == b->margin_us &&", ""),
    (T, "c->transit_ns = transit * 1000LL;", "c->transit_ns = transit;"),
    (L, "(queue - 1) * period", "queue * period"),
    (L, "l->n.stalls++;\n\treturn restart(l);", "l->n.stalls++;\n\treturn 0;"),
    (L, "l->n.xruns++;\n\treturn restart(l);", "l->n.xruns++;\n\treturn 0;"),
    (L, "if (err >= 0 && l->to_core)", "if (0)"),
    (L, "err == -ENODEV ||", ""),
    (L, "buffer + 1))", "1))"),
    (P, "if (avb_timeline_settling(&tx.time))\n\t\t\tcontinue;", ""),
    (P, "memset(block, 0, size);", ""),
    (P, "join(t, &now, 1);", ""),
    (P, "join(&now, t, 0);", ""),
    (P, "avb_receiver_table(&rx, new_rx.c, new_rx.n);", ""),
    (P, "avb_sender_table(&tx, new_tx.c, new_tx.n);", ""),
    (P, "t->hardware ? PKT_DIRECT : PKT_VLAN", "PKT_VLAN"),
    (P, "if (r == 0)\n\t\t\tavb_timeline_restart(&rx.time);", "if (0)\n\t\t\t;"),
    (P, "} else if (!table_same_setup(&now, &t) ||", "} else if ("),
    (P, "rc = 1;\n\tif (seconds_now() - logged > 0.5)", ";\n\tif (seconds_now() - logged > 0.5)"),
    (P, 'say("rx %u: audio STOPPED arriving", i);', ";"),
    (P, "AVB_SLIP_FRAMES / 0.048", "AVB_SLIP_FRAMES / 0.48"),
]


def run(i):
    f, old, new = MUTANTS[i]
    d = tempfile.mkdtemp(prefix="avbmut")
    try:
        for n in os.listdir(HERE):
            if n.endswith((".c", ".h", ".sh", ".py")):
                shutil.copy(os.path.join(HERE, n), d)
        p = os.path.join(d, f)
        s = open(p).read()
        if s.count(old) != 1:
            return i, f"NOT APPLIED ({s.count(old)} places)"
        open(p, "w").write(s.replace(old, new))
        cc = "gcc -g -O2 -fsanitize=address,undefined -I" + ALSA + " -o t "
        for name, files in (("avb", "test_avb.c avb_engine.c avb_stream.c aaf.c pkt_io.c"),
                            ("table", "test_table.c table.c"), ("link", "test_link.c link_alsa.c")):
            if f not in files:
                continue
            r = subprocess.run(cc + files, shell=True, cwd=d, capture_output=True, text=True)
            if r.returncode:
                return i, "DOESN'T COMPILE"
            if subprocess.run("./t", cwd=d, capture_output=True, timeout=120).returncode:
                return i, f"caught ({name})"
        if f in (S, A, E, K) and subprocess.run(["sh", "test_avb_net.sh"], cwd=d,
                                                capture_output=True, timeout=120).returncode:
            return i, "caught (net)"
        if f in (T, L):
            return i, "SURVIVED"
        r = subprocess.run([sys.executable, "test_engine.py"], cwd=d, capture_output=True,
                           text=True, timeout=200)
        return i, "caught (" + " ".join(re.findall("FAIL ([a-z_]+)", r.stdout)) + ")" \
            if r.returncode else "SURVIVED"
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    bad = 0
    todo = range(len(MUTANTS))[slice(*map(int, sys.argv[2:4]))] if len(sys.argv) > 3 \
        else range(int(sys.argv[2]) if len(sys.argv) > 2 else 0, len(MUTANTS))
    with ThreadPoolExecutor(3) as ex:
        for i, r in ex.map(run, todo):
            print(f"{i:3} {r:14} {MUTANTS[i][0]}: {MUTANTS[i][1][:60]!r}")
            bad += not r.startswith("caught")
    print(f"{len(todo) - bad}/{len(todo)} caught")
    sys.exit(bad != 0)
