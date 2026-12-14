# docs/data: the facts database

The platform's hard facts are kept here in a form that tools can read: what works and how well it's tested, the register address map, the OSC zones, the insert pools, the front doors, every SD-card image, every doc, and what's still open. The prose docs explain things; these files are where the facts live.

`scripts/facts.py` checks the files and keeps what is generated from them current:

```
python scripts/facts.py            # check; exit 1 on any problem
python scripts/facts.py --write    # also regenerate README.md's tables and facts.json
python scripts/facts.py --md5      # also hash the images in build/sd (slow)
```

Run it after any change that adds a feature, window, zone, pool, image or doc, and commit the data with that change. It needs Python 3.11+ (for `tomllib`) and nothing outside the standard library.

## The files

| File | One entry per | Checked against |
|---|---|---|
| `project.toml` | (fixed facts: board, audio format, counts, ports, toolchain) | |
| `status.toml` | status word (`benched`, `works`, `built`, `wip`, `planned`, `retired`) | |
| `features.toml` | feature: status, the date it got there, the evidence doc, the image | statuses, images, doc paths |
| `frontdoors.toml` | front door: connector, link, I/O ports, clocking | features |
| `windows.toml` | register window: address, size, kind, IDs, RTL binding, instance, Python class | `scripts/create_project.tcl`, `tools/mixer_hw.py` `WINDOWS`, the RTL's `ID_VALUE`, `fpgamixer_top.sv` |
| `pools.toml` | insert pool: index, library block, window, slots, DSPs | `mixer_hw.POOLS`, zones, windows |
| `zones.toml` | OSC zone: kind, size, modules; the `system` settings | the server's own model (`tools/osc_mixer_server.py`, simulator mode) |
| `images.toml` | SD-card image: date, state, MD5, purpose, doc | `build/sd` where present (`--md5` hashes them) |
| `docs.toml` | file under `docs/`: role and state | the files under `docs/` |
| `open_items.toml` | open item: work in progress, test to run, issue, backlog | doc paths |
| `facts.json` | (generated: everything above in one JSON file, dates as ISO strings) | |

## Rules

- **Status words mean exactly what `status.toml` says.** Never give a feature a better word than its evidence supports: "works" (on the hardware, confirmed, no formal test) isn't "benched" (a formal test passed on the hardware). When a test passes, change the word, the date and the evidence together.
- **`since` is when the status was reached**, not when work started.
- **Addresses are written as TOML hex with underscores** (`0x8001_2000`), sizes in bytes.
- **`images.toml` has exactly one `on-board` image** (the last image recorded on the bench board) **and one `baseline`** (the last formally benched).
- **Docs:** `current` docs are kept up to date; `historical` ones are records of their time and are not edited to match today; `superseded` ones were replaced.
- **README.md's tables between `<!-- facts:… -->` markers are generated.** Edit the data, then run `--write`; hand edits inside the markers are overwritten.
- `zones.toml` was generated from the server's model once; after that it's edited like the rest, and the checker compares the two.

## Later

A docs site for technicians and users will read from these files. Historical docs may move into a history folder then; `docs.toml` will move with them. The decisions recorded across the docs (C1…, D…, LF…, Q…) are not collected here yet.
