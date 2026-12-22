#!/usr/bin/env python3
"""
Replace the real identifiers in an `avdecc_probe.py dump` with made-up ones,
so a dump can go into the public repo as a test fixture (D2 step 0, discovery
proposal sec. 14.6). Replaced: every entity's id and model id, its MAC (also
inside stream ids), its AVB interface's MAC and gPTP clock identity, and the
grandmaster id it reports. Each real value gets one fake value everywhere it
occurs (hex in descriptors and responses, integers, "aa:bb:..." strings), and
the result is checked to contain none of the real values in any of those forms.

    python scripts/fake_avb_ids.py DUMP.json OUT.json [--keep HEX ...]

--keep: identifiers to leave as they are (lower-case hex, e.g. a MAC or id
that is already public, such as the board's own).
"""

import argparse
import json
import re
import struct
import sys

AVB_INTERFACE = 0x0009
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def collect(dump):
    ids8, ids6 = [], []
    for e in dump["entities"]:
        ids8.append(e["entity_id"])
        a = e.get("adp") or {}
        for k in ("model_id", "gm_id"):
            if a.get(k):
                ids8.append(f"{a[k]:016x}")
        if e.get("mac"):
            ids6.append(e["mac"].replace(":", ""))
        for d in e["descriptors"]:
            if d["type"] == AVB_INTERFACE and d["hex"]:
                b = bytes.fromhex(d["hex"])
                ids6.append(b[70:76].hex())
                ids8.append(b[78:86].hex())
        for c in e["commands"]:
            if c["command"] == "GET_AVB_INFO" and c["response"]:
                ids8.append(c["response"][8:24])          # gptp_grandmaster_id
    return ids8, ids6


def fake_map(ids8, ids6, keep):
    m, n = {}, 1
    for v in ids6 + ids8:                    # MACs first: an id may contain one
        if v in m or v in keep or int(v, 16) == 0:
            continue
        m[v] = f"02{n:0{len(v) - 2}x}"
        n += 1
    return m


def apply(obj, m):
    def hexsub(s):
        for real, fake in sorted(m.items(), key=lambda kv: -len(kv[0])):
            s = s.replace(real, fake)
        return s
    if isinstance(obj, dict):
        return {k: apply(v, m) for k, v in obj.items()}
    if isinstance(obj, list):
        return [apply(v, m) for v in obj]
    if isinstance(obj, str):
        if MAC_RE.match(obj):
            h = hexsub(obj.replace(":", ""))
            return ":".join(h[i:i + 2] for i in range(0, 12, 2))
        return hexsub(obj)
    if isinstance(obj, int) and not isinstance(obj, bool) and obj > 0xFFFFFFFF:
        return int(hexsub(f"{obj:016x}"), 16)
    return obj


def leaks(text, m):
    found = []
    for real in m:
        forms = {real, ":".join(real[i:i + 2] for i in range(0, len(real), 2)), str(int(real, 16))}
        found += [f for f in forms if f in text]
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dump")
    ap.add_argument("out")
    ap.add_argument("--keep", nargs="*", default=[])
    a = ap.parse_args(argv)
    with open(a.dump, encoding="utf-8") as f:
        dump = json.load(f)
    m = fake_map(*collect(dump), set(k.lower() for k in a.keep))
    out = apply(dump, m)
    text = json.dumps(out, indent=1) + "\n"
    bad = leaks(text, m)
    if bad:
        sys.exit(f"real identifiers left: {len(bad)}; nothing written")
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"{len(m)} identifiers replaced; written: {a.out}")


if __name__ == "__main__":
    main()
