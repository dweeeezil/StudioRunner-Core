#!/usr/bin/env python3
"""Check the facts database (docs/data/*.toml) and keep what is generated
from it current.

    python scripts/facts.py            check everything; exit 1 on any problem
    python scripts/facts.py --write    also rewrite the generated parts:
                                       README.md's marked tables, docs/data/facts.json
    python scripts/facts.py --md5      also hash the images in build/sd (slow)

What it checks:
  * the schema: required fields, allowed values, unique ids, every reference
    (feature, window, image, doc path, RTL file) resolves;
  * the address map against scripts/create_project.tcl (every window's base
    and size), tools/mixer_hw.py WINDOWS (name, base, class, ID, size) and
    each RTL binding (ID_VALUE, the instance in fpgamixer_top);
  * the OSC zones and pools against the server's own model
    (tools/osc_mixer_server.py, simulator mode) and mixer_hw.POOLS;
  * docs.toml against the files under docs/;
  * images.toml against build/sd where it exists (build/ is not in git);
  * that README.md's generated tables and facts.json are up to date.

Python 3.11+ (tomllib), standard library only. The data's rules:
docs/data/README.md.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "docs", "data")
README = os.path.join(ROOT, "README.md")
FACTS_JSON = os.path.join(DATA, "facts.json")

FILES = ("project", "status", "features", "frontdoors", "windows", "pools",
         "zones", "images", "docs", "open_items")
AREAS = ("platform", "frontdoor", "core", "dsp", "control", "tooling")
WINDOW_KINDS = ("coef", "stat", "reg", "driver")
IMAGE_STATES = ("on-board", "baseline", "fallback", "superseded", "not-flashed", "failed", "withdrawn")
DOC_ROLES = ("reference", "design", "setup", "status", "plan", "prompt", "data", "archive")
DOC_STATES = ("current", "historical", "superseded")
ITEM_KINDS = ("bench", "work", "issue", "backlog")

problems = []


def problem(msg):
    problems.append(msg)


def rel(path):
    return os.path.join(ROOT, *path.split("/"))


def load():
    data = {}
    for name in FILES:
        with open(os.path.join(DATA, name + ".toml"), "rb") as f:
            data[name] = tomllib.load(f)
    return data


# ---------------------------------------------------------------- schema

def need(table, row, fields, label):
    for k in fields:
        if k not in row:
            problem(f"{table}: {label} has no '{k}'")


def unique(rows, key, table):
    seen = set()
    for r in rows:
        v = r.get(key)
        if v in seen:
            problem(f"{table}: duplicate {key} {v!r}")
        seen.add(v)
    return seen


def one_of(table, label, key, value, allowed):
    if value not in allowed:
        problem(f"{table}: {label}: {key} {value!r} is not one of {', '.join(allowed)}")


def exists(table, label, path):
    if path and not os.path.exists(rel(path)):
        problem(f"{table}: {label}: {path} does not exist")


def check_schema(d):
    statuses = [s["key"] for s in d["status"]["status"]]
    features = d["features"]["feature"]
    fids = unique(features, "id", "features")
    for f in features:
        need("features", f, ("id", "name", "area", "status", "evidence"), f.get("id"))
        one_of("features", f.get("id"), "status", f.get("status"), statuses)
        one_of("features", f.get("id"), "area", f.get("area"), AREAS)
        if f.get("status") != "planned" and "since" not in f:
            problem(f"features: {f.get('id')} has no 'since'")
        exists("features", f.get("id"), f.get("evidence"))
    images = d["images"]["image"]
    inames = unique(images, "name", "images")
    for i in images:
        need("images", i, ("name", "date", "state", "md5", "doc", "purpose"), i.get("name"))
        one_of("images", i.get("name"), "state", i.get("state"), IMAGE_STATES)
        exists("images", i.get("name"), i.get("doc"))
        if not re.fullmatch(r"[0-9a-f]{32}", i.get("md5", "")):
            problem(f"images: {i.get('name')}: md5 is not 32 hex digits")
    if sum(i.get("state") == "on-board" for i in images) != 1:
        problem("images: exactly one image must be 'on-board'")
    if sum(i.get("state") == "baseline" for i in images) != 1:
        problem("images: exactly one image must be 'baseline'")
    for f in features:
        if "image" in f and f["image"] not in inames:
            problem(f"features: {f['id']}: image {f['image']!r} is not in images.toml")
    windows = d["windows"]["window"]
    wnames = unique(windows, "name", "windows")
    for w in windows:
        need("windows", w, ("name", "base", "size", "kind", "feature", "about"), w.get("name"))
        one_of("windows", w.get("name"), "kind", w.get("kind"), WINDOW_KINDS)
        if w.get("kind") != "driver":
            need("windows", w, ("ids", "rtl", "instance", "python"), w.get("name"))
            exists("windows", w.get("name"), w.get("rtl"))
        if w.get("feature") not in fids:
            problem(f"windows: {w.get('name')}: feature {w.get('feature')!r} is not in features.toml")
    spans = sorted((w["base"], w["base"] + w["size"], w["name"]) for w in windows)
    for (a0, a1, an), (b0, _b1, bn) in zip(spans, spans[1:]):
        if b0 < a1:
            problem(f"windows: {an} and {bn} overlap")
    zones = d["zones"]["zone"]
    znames = unique(zones, "name", "zones")
    for z in zones:
        if z.get("feature") not in fids:
            problem(f"zones: {z.get('name')}: feature {z.get('feature')!r} is not in features.toml")
    for w in windows:
        if "zone" in w and w["zone"] not in znames:
            problem(f"windows: {w['name']}: zone {w['zone']!r} is not in zones.toml")
    for p in d["pools"]["pool"]:
        need("pools", p, ("zone", "index", "block", "window", "slots", "feature"), p.get("zone"))
        if p.get("zone") not in znames:
            problem(f"pools: {p.get('zone')} is not a zone")
        for k in ("window", "meter_window"):
            if k in p and p[k] not in wnames:
                problem(f"pools: {p.get('zone')}: {k} {p[k]!r} is not in windows.toml")
        if p.get("feature") not in fids:
            problem(f"pools: {p.get('zone')}: feature {p.get('feature')!r} is not in features.toml")
        exists("pools", p.get("zone"), p.get("library_path"))
    for fd in d["frontdoors"]["frontdoor"]:
        if fd.get("feature") not in fids:
            problem(f"frontdoors: {fd.get('id')}: feature {fd.get('feature')!r} is not in features.toml")
    for doc in d["docs"]["doc"]:
        one_of("docs", doc.get("path"), "role", doc.get("role"), DOC_ROLES)
        one_of("docs", doc.get("path"), "state", doc.get("state"), DOC_STATES)
    unique(d["docs"]["doc"], "path", "docs")
    items = d["open_items"]["item"]
    unique(items, "id", "open_items")
    for it in items:
        need("open_items", it, ("id", "kind", "title", "ref"), it.get("id"))
        one_of("open_items", it.get("id"), "kind", it.get("kind"), ITEM_KINDS)
        exists("open_items", it.get("id"), it.get("ref"))


# ------------------------------------------------------- against the code

def tcl_windows():
    """{base: size} from create_project.tcl's code (comments skipped: they
    write addresses with underscores, the code without)."""
    sizes = {}
    unit = {"K": 1024, "M": 1024 * 1024}
    with open(rel("scripts/create_project.tcl"), encoding="utf-8") as f:
        code = "\n".join(line for line in f if not line.lstrip().startswith("#"))
    for m in re.finditer(r"-offset (0x[0-9A-Fa-f]{8}) -range (\d+)([KM])", code):
        sizes[int(m.group(1), 16)] = int(m.group(2)) * unit[m.group(3)]
    # the foreach tables: "port offset" pairs (4K each) or "port offset range" triples
    for m in re.finditer(r"\bM_AXI_\w+\s+(0x[0-9A-Fa-f]{8})(?:\s+(\d+)([KM]))?", code):
        sizes[int(m.group(1), 16)] = int(m.group(2)) * unit[m.group(3)] if m.group(2) else 4096
    return sizes


def check_tcl(d):
    tcl = tcl_windows()
    db = {w["base"]: w["size"] for w in d["windows"]["window"]}
    for base in sorted(set(tcl) | set(db)):
        if base not in tcl:
            problem(f"windows: {base:#010x} is not assigned in create_project.tcl")
        elif base not in db:
            problem(f"windows: create_project.tcl assigns {base:#010x}, missing from windows.toml")
        elif tcl[base] != db[base]:
            problem(f"windows: {base:#010x}: size {db[base]:#x} here, {tcl[base]:#x} in create_project.tcl")


def import_tools():
    sys.path.insert(0, rel("tools"))


def check_mixer_hw(d):
    try:
        import mixer_hw
    except Exception as e:                      # noqa: BLE001: report, don't crash
        problem(f"windows: can't import tools/mixer_hw.py ({e})")
        return
    db = {w["name"]: w for w in d["windows"]["window"] if w["kind"] != "driver"}
    for name in sorted(set(db) | set(mixer_hw.WINDOWS)):
        if name not in mixer_hw.WINDOWS:
            problem(f"windows: {name} is not in mixer_hw.WINDOWS")
            continue
        if name not in db:
            problem(f"windows: mixer_hw.WINDOWS has {name}, missing from windows.toml")
            continue
        base, cls = mixer_hw.WINDOWS[name]
        w = db[name]
        if base != w["base"]:
            problem(f"windows: {name}: base {w['base']:#010x} here, {base:#010x} in mixer_hw")
        if cls.__name__ != w["python"]:
            problem(f"windows: {name}: class {w['python']} here, {cls.__name__} in mixer_hw")
        accepted = tuple(getattr(cls, "IDS", None) or (cls.ID,))
        if tuple(w["ids"]) != accepted:
            problem(f"windows: {name}: ids {[hex(i) for i in w['ids']]} here, "
                    f"{[hex(i) for i in accepted if i is not None]} in mixer_hw")
        if getattr(cls, "SIZE", 0x1000) != w["size"]:
            problem(f"windows: {name}: size {w['size']:#x} here, {cls.SIZE:#x} in mixer_hw")
    pools = sorted(d["pools"]["pool"], key=lambda p: p["index"])
    hw_pools = tuple((p["zone"], p["window"]) for p in pools)
    if hw_pools != tuple(mixer_hw.POOLS):
        problem(f"pools: {hw_pools} here, {tuple(mixer_hw.POOLS)} in mixer_hw.POOLS")


def check_rtl(d):
    with open(rel("src/rtl/fpgamixer_top.sv"), encoding="utf-8") as f:
        top = f.read()
    for w in d["windows"]["window"]:
        if w["kind"] == "driver":
            continue
        with open(rel(w["rtl"]), encoding="utf-8") as f:
            src = f.read()
        # A binding may hold more than one window (D3's pcm_pool_regs_axil):
        # one of its IDs must be this window's.
        found = re.findall(r"ID_VALUE\s*(?:=|\()\s*32'h([0-9A-Fa-f_]+)", src)
        if not found:
            problem(f"windows: {w['name']}: no ID_VALUE in {w['rtl']}")
        elif not any(int(m.replace("_", ""), 16) in w["ids"] for m in found):
            problem(f"windows: {w['name']}: {w['rtl']} has ID(s) {', '.join(found)}, none in ids")
        if not re.search(r"\b" + re.escape(w["instance"]) + r"\b", top):
            problem(f"windows: {w['name']}: instance {w['instance']} is not in fpgamixer_top.sv")


def check_server(d):
    argv = sys.argv
    try:
        sys.argv = [argv[0]]
        import osc_mixer_server as s
        s.BACKENDS.update(s.build_backends(False, d["project"]["audio"]["inputs"]))
        s.build_inserts(False, s.BACKENDS)
        model = s.build_model(s.BACKENDS, s.system_settings(s.BACKENDS))
    except Exception as e:                      # noqa: BLE001
        problem(f"zones: can't build the server's model ({type(e).__name__}: {e})")
        return
    finally:
        sys.argv = argv
    served = {}
    for b in s.BACKENDS.values():
        zs, _m = b.describe()
        size = f"{zs.rows}x{zs.cols}" if zs.kind == "matrix" else zs.count
        served[b.zone] = (zs.kind, size, list(zs.modules))
    db = {z["name"]: (z["kind"], z["size"], z["modules"]) for z in d["zones"]["zone"]}
    for name in sorted(set(db) | set(served)):
        if name not in served:
            problem(f"zones: {name} is not served by the server")
        elif name not in db:
            problem(f"zones: the server serves {name}, missing from zones.toml")
        elif db[name] != served[name]:
            problem(f"zones: {name}: {db[name]} here, {served[name]} in the server")
    if list(model.system) != d["zones"]["system"]["settings"]:
        problem(f"zones: system settings {d['zones']['system']['settings']} here, {list(model.system)} in the server")


def check_docs(d):
    on_disk = set()
    for r, _dirs, files in os.walk(rel("docs")):
        r = os.path.relpath(r, ROOT).replace("\\", "/")
        if r == "docs/data" or r.startswith("docs/data/"):
            continue
        on_disk |= {f"{r}/{f}" for f in files}
    listed = {doc["path"] for doc in d["docs"]["doc"]}
    for p in sorted(on_disk - listed):
        problem(f"docs: {p} is not in docs.toml")
    for p in sorted(listed - on_disk):
        problem(f"docs: docs.toml lists {p}, which does not exist")


def check_images(d, md5):
    sd = rel("build/sd")
    if not os.path.isdir(sd):
        return "build/sd absent: images not checked against files"
    files = {f[:-len(".wic.xz")] for f in os.listdir(sd) if f.endswith(".wic.xz")}
    listed = {i["name"]: i for i in d["images"]["image"]}
    for n in sorted(files - set(listed)):
        problem(f"images: build/sd/{n}.wic.xz is not in images.toml")
    missing = sorted(set(listed) - files)
    if md5:
        for n in sorted(set(listed) & files):
            h = hashlib.md5()
            with open(os.path.join(sd, n + ".wic.xz"), "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != listed[n]["md5"]:
                problem(f"images: {n}: md5 {listed[n]['md5']} here, {h.hexdigest()} on disk")
    return f"images not on this machine: {', '.join(missing)}" if missing else None


# ------------------------------------------------------------- generated

def md_link(path, text=None):
    return f"[{text or path.split('/')[-1]}]({path.replace(' ', '%20')})"


def gen_features(d):
    label = {s["key"]: s["label"] for s in d["status"]["status"]}
    rank = {s["key"]: i for i, s in enumerate(d["status"]["status"])}
    out = ["| Feature | Status | Since | Evidence |", "|---|---|---|---|"]
    # best status first, then by date (a stable sort keeps the file's order for ties)
    for f in sorted(d["features"]["feature"], key=lambda f: (rank[f["status"]], str(f.get("since", "")))):
        since = str(f.get("since", ""))
        out.append(f"| {f['name']} | **{label[f['status']]}** | {since} | {md_link(f['evidence'])} |")
    return out


def gen_windows(d):
    status = {f["id"]: f["status"] for f in d["features"]["feature"]}
    label = {s["key"]: s["label"] for s in d["status"]["status"]}
    out = ["| Address | Size | Window | What | Status |", "|---|---|---|---|---|"]
    for w in sorted(d["windows"]["window"], key=lambda w: w["base"]):
        a = f"0x{w['base'] >> 16:04X}_{w['base'] & 0xFFFF:04X}"
        size = f"{w['size'] // 1024} KB"
        out.append(f"| `{a}` | {size} | `{w['name']}` | {w['about']} | {label[status[w['feature']]]} |")
    return out


def gen_images(d):
    keep = ("on-board", "baseline", "fallback")
    out = ["| Image | State | Built | MD5 |", "|---|---|---|---|"]
    for i in d["images"]["image"]:
        if i["state"] in keep:
            out.append(f"| `{i['name']}` | {i['state']} | {i['date']} | `{i['md5'][:8]}` |")
    return out


def gen_open(d):
    heading = {"work": "In progress", "bench": "Tests still to run", "issue": "Known issues",
               "backlog": "Backlog"}
    out = []
    for kind in ("work", "bench", "issue", "backlog"):
        items = [it for it in d["open_items"]["item"] if it["kind"] == kind]
        if items:
            out.append(f"**{heading[kind]}**")
            out.append("")
            out += [f"- {it['title']} ({md_link(it['ref'])})" for it in items]
            out.append("")
    return out[:-1]


def gen_docs(d):
    title = {"reference": "Reference", "design": "Design (one per feature)", "setup": "Setup"}
    out = []
    for role in ("reference", "design", "setup"):
        docs = [x for x in d["docs"]["doc"] if x["role"] == role and x["state"] == "current"]
        out.append(f"**{title[role]}**")
        out.append("")
        out += [f"- {md_link(x['path'])}: {x['about']}" for x in docs]
        out.append("")
    hist = len([x for x in d["docs"]["doc"] if x["state"] != "current"])
    out.append(f"Plus {hist} historical or superseded files (phase status docs, session prompts, plans, "
               f"the Arty-era archive), all listed in {md_link('docs/data/docs.toml')}.")
    return out


BLOCKS = {"features": gen_features, "windows": gen_windows, "images": gen_images,
          "open": gen_open, "docs": gen_docs}


def render_readme(d, text):
    for name, gen in BLOCKS.items():
        begin = f"<!-- facts:{name}:begin (generated by scripts/facts.py --write; edit docs/data/) -->"
        end = f"<!-- facts:{name}:end -->"
        pat = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.S)
        if not pat.search(text):
            problem(f"README.md: no generated block '{name}'")
            continue
        text = pat.sub(lambda _m: "\n".join([begin, *gen(d), end]), text)
    return text


def to_json(d):
    def plain(x):
        if isinstance(x, (datetime.date, datetime.datetime)):
            return x.isoformat()
        if isinstance(x, dict):
            return {k: plain(v) for k, v in x.items()}
        if isinstance(x, list):
            return [plain(v) for v in x]
        return x
    return json.dumps(plain(d), indent=1, ensure_ascii=False) + "\n"


def read(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="rewrite README.md's tables and facts.json")
    ap.add_argument("--md5", action="store_true", help="hash the images in build/sd")
    args = ap.parse_args()
    d = load()
    check_schema(d)
    check_tcl(d)
    import_tools()
    check_mixer_hw(d)
    check_rtl(d)
    check_server(d)
    check_docs(d)
    note = check_images(d, args.md5)

    readme = read(README) or ""
    new_readme = render_readme(d, readme)
    new_json = to_json(d)
    if args.write:
        if new_readme != readme:
            write(README, new_readme)
            print("wrote README.md")
        if new_json != read(FACTS_JSON):
            write(FACTS_JSON, new_json)
            print("wrote docs/data/facts.json")
    else:
        if new_readme != readme:
            problem("README.md: generated tables are out of date (run scripts/facts.py --write)")
        if new_json != read(FACTS_JSON):
            problem("docs/data/facts.json is out of date (run scripts/facts.py --write)")

    if note:
        print("note:", note)
    for p in problems:
        print("PROBLEM:", p)
    counts = ", ".join(f"{len(v)} {k}" for k, v in (
        ("features", d["features"]["feature"]), ("windows", d["windows"]["window"]),
        ("zones", d["zones"]["zone"]), ("images", d["images"]["image"]), ("docs", d["docs"]["doc"])))
    print(f"facts: {counts}: " + ("OK" if not problems else f"{len(problems)} problem(s)"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
