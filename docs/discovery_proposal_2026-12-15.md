# Proposal: device discovery, a port pool and a 48 × 32 × 32 core (2026-12-15)

**State: PROPOSED, all questions answered (U1–U19, the user, 2026-12-15).** Nothing is built. Dynamics (step C) is paused for this. Next: D0.

**Goal:** a user clicks a channel's source or destination and picks from every device the board can reach, by its real name, then picks a channel:

- **USB host:** every class-compliant interface on the board's Type-A ports. Several at once: a Scarlett 18i20 (3rd gen) next to the MOTU M2.
- **The computer:** the board as a USB audio device.
- **AVB:** every talker and listener on the network. The board is its own AVDECC controller, so it can make the connections itself.

The labels "Analog", "USB" and "AVB" only make sense on the bench, so they go. The FPGA can't change at run time without an audio dropout, so the bitstream gets a **pool of anonymous channels** big enough for any mix of devices, and Linux decides at run time which device uses which channels.

**Decided by the user (2026-12-15):**

| # | Decision |
|---|---|
| U1 | A **wider DMA link** if it's worth the work. It is (§2), so it replaces the three 8-channel Audio Formatter links. |
| U2 | The core becomes **48 input channels × 32 buses × 16 output channels** (today 20 × 20 × 20). *Outputs raised to 32 by U8.* |
| U3 | The board is **its own AVDECC controller**: StudioRunner is the system's audio "brain". |
| U4 | The computer link becomes **16 × 8** (today 8 × 8). *Direction settled by U9: 16 from the computer.* |
| U5 | The proposal includes the **controller app and the OSC API**. |
| U6 | Check that the PS can carry these channel counts (§6). |

**Second round (the user, 2026-12-15), after reading the proposal:**

| # | Decision |
|---|---|
| U7 | **The new DMA link** (§2), confirmed. |
| U8 | **48 × 32 × 32**: the output channels go from 16 to **32** (supersedes U2's 16), so 32 physical outputs can be fed with today's one-destination-per-output-channel model. This adds no PS load: output channels live in the PL. |
| U9 | **The computer link: 16 channels computer → board, 8 board → computer.** It's low priority: it is there for Windows computers until a real network audio solution exists, so it may drop to 8 × 8 or less if anything is tight. |
| U10 | **Class-compliant devices only, no device-specific code.** StudioRunner is a "sit there and work" box: a connected device must never need StudioRunner to run a driver or code written for that device. Only the kernel's generic USB audio class support is used. A way for users to add device support may come later; not now. |
| U11 | The AVDECC controller (U3) is welcome. **No AVB switch yet; one is on the way.** Until it arrives AVB is tested point to point with the Mac, as today. |

**Third round (the user, 2026-12-15): Q2–Q8 as recommended, except Q4.**

| # | Decision |
|---|---|
| U12 (Q2) | One destination per output channel for now; the port-side output patch with direct outs (§7.4) comes later. |
| U13 (Q3) | A pool of **128 ports each way**. *Raised to 192 by U19.* |
| U14 (Q4) | **AVB grows to 8 listener streams + 8 talker streams of 8 channels** (64 channels each way), rather than 4 + 4; 16 + 16 if possible (§4.2). |
| U15 (Q5) | The board, as controller, sets other AVB devices to its media clock; a talker that can't follow is shown as `mismatch`. |
| U16 (Q6) | Direct outs (when the output patch comes) tap after the inserts, before the fader. |
| U17 (Q7) | D3 (link + pool) and D4 (core) are two bitstreams. |
| U18 (Q8) | D1 and D2 (software) first; the dynamics WIP on `main` is decided before D3. |
| U19 | **A pool of 192 ports each way** (the user, 2026-12-15), so 16 + 16 AVB streams stay possible without a new bitstream. AVB starts at 8 + 8; 16 + 16 is a software step once the CPU measurements allow it (§4.2). |

**Baseline:** `tc1` / `eq2` on the board (complete, untested); `p15e` is the last formally benched image. `main` holds the unverified dynamics step C code (three server tests fail, `docs/data/open_items.toml`).

---

## 1. The shape

```
 Devices                  Linux (PS)                                    PL
 18i20 ─┐
 M2 ────┴ Type-A hub ─ usbhost bridge, one per device (resampler) ─┐
 Mac ──── Type-C ───── usb bridge (pitch servo, no resampler) ─────┼─ pool ring ◄─DMA─► 192 in / 192 out ports
 AVB ──── end0 ─────── avb bridge, one per stream ─────────────────┘  (DDR, mmap)            │
                                                                                     input patch, output patch
 fpgamixer-devd     finds USB devices, names them, gives each a block of ports,              │
                    starts its bridge                                               core 48 × 32 × 32
 AVDECC controller  finds AVB entities, reads their names, connects streams
 OSC server         routing by device ("18i20, Analogue 3"), the device list for the app
```

Three layers, each knowing nothing of the layer below it:

1. **PL: a pool of anonymous ports.** 192 in and 192 out (U19), moved by one DMA engine. A port is "port 37", nothing more. The input patch picks which ports feed the 48 input channels; the output patch picks what each out-port carries.
2. **Linux: the device layer.** A new service, `fpgamixer-devd`, finds devices, reads their names and channel counts, gives each a block of pool ports and starts one bridge per device. The AVDECC controller does the same for AVB streams.
3. **Control: routing stored by device, not by port.** A channel's source is saved as "Scarlett 18i20 (serial …), input 3". The server works out the pool port at run time. A missing device's channels go silent and come back when it does.

This follows the modularity rule (front doors, core and control plane stay decoupled): the core never learns what a device is, and the server never learns which bridge carries it.

---

## 2. Is the wider DMA link worth it? Yes

Today each front door has its own AMD Audio Formatter (8 channels each way at most, PG330) plus a shared DMA SmartConnect. From the `eq1` build's per-module report:

| Piece | LUTs |
|---|---|
| 3 formatters (`link_formatter`, `link2_`, `link3_`) | 3 × ~2,700 |
| `link_dma_smc` (their DMA interconnect) | 6,393 |
| **Total for 24 channels each way** | **~14,500 (21 % of the device)** |

The whole design is 30.9 k LUTs (44 %), so the links are about half of it.

**Staying with formatters** for 192 channels each way would need 24 instances: roughly 70 k LUTs with their interconnect: the whole chip. It would also mean 24 ALSA cards and 48 interrupts. Worse, one device would straddle several cards (the 18i20's 20 outputs need three), and each card's DMA starts at its own moment, so a device's channels could sit a period apart from each other after a boot.

**A wide link instead** (working name `pcm_pool_link`):

- **PL:** one AXI4 master that, once per frame, writes the 192 in-port samples into a ring in DDR and reads the 192 out-port samples from another ring. That's 768 bytes each way per frame, about 37 MB/s each way, a small fraction of an HP port. It raises an interrupt every N frames and has a frame counter register. Estimate: **2–4 k LUTs**, so it **frees about 10 k LUTs** compared with today.
- **Linux:** no ALSA card on the PL side at all. The ring is reserved memory, mapped into the bridges with UIO (`uio_pdrv_genirq` maps both the register window and the ring; its `read()` waits for the interrupt). So the out-of-tree card driver goes away rather than growing.
- **Bridges:** a small C library, `libpcmpool`, replaces their ALSA link-card code: attach to the ring, find the PL's frame position, read or write *my* ports. Every bridge writes its own slice in place, so the whole pool is aligned to the sample for every device.

**Risks:** a new AXI master in RTL (simulated against an AXI memory model, with mutants like the library blocks); cache coherency (non-cached reserved memory is simplest at these rates; the HPC port with coherency is the alternative); and porting three bridges. All three are ordinary engineering, nothing unknown.

---

## 3. The core at 48 × 32 × 32 (U8)

From the matrix sizing rule (`docs/phase9_status_2026-09-26.md`, C-matrix budget; since LF1 a block only has to keep up with the frame rate, about 256 cycles of work per frame):

| Block | Today | 48 × 32 × 32 | DSPs (lanes) |
|---|---|---|---|
| Input matrix | 20 → 20 | 48 → 32 (1,536 crosspoints) | ~8 (⌈32/8⌉ × 48 = 192 cycles) |
| Bus matrix | 20 → 20 | 32 → 32 (1,024 crosspoints) | ~5 (⌈32/5⌉ × 32 = 224 cycles) |
| Level, meters | 60 channels | 112 channels | 0 |
| Insert points | 60 | 112 (pools keep 32 slots each) | 0 |

- **DSPs:** about 42 → 52 of 360.
- **LUTs:** the meters (~900 LUTs per 20 channels today) and the smoothing grow with the counts, about +8–10 k. With the ~10 k the wide link frees, the total stays near today's 44 %. If the meters turn out the biggest item, they can move from registers to BRAM.
- **BRAM:** small (2,560 coefficients + smoothing state).
- **Address map:** the matrix windows outgrow 4 KB (1,536 and 1,024 crosspoints) and become 8 KB, like `eqpool`; `docs/data/windows.toml` and `facts.py` track it.
- **Streams:** 192 ports per frame still fit in the 256 beats a frame has.
- **The PS:** none of this touches it. Channel, bus and output counts are PL work; the PS only carries the *ports* that devices use (§6).

**Outputs (Q2):** each output channel feeds **one** I/O output (the OSC Standard's `destination`), so 32 output channels feed at most 32 physical outputs. That covers the 18i20 (20), the computer (8) and the M2 (2) together, which 16 couldn't. It still can't feed every AVB talker channel as well (32 more), and recording input channels to the computer still costs an output channel each. Q2 asks whether that's enough for now; the alternative (a port-side output patch with direct outs) can come later without changing the core's sizes.

---

## 4. Discovery

### 4.1 USB (host and device)

`fpgamixer-devd` (Python, standard library only, like the server) watches udev's netlink socket for sound cards.

For each USB card it reads:
- **Identity:** vendor and product id, serial number, the hub port it's on (sysfs).
- **Name:** the USB product string ("Scarlett 18i20 USB", "M2").
- **Channels:** from `/proc/asound/cardN/stream0`, the channel counts at 48 kHz in each direction.
- **Channel names**, best effort, from the class standard only (U10):
  - UAC2 descriptors can carry channel names (`iChannelNames`), read from the device's sysfs `descriptors` file.
  - Otherwise "In 1 … In N", "Out 1 … Out N". The user can rename channels in the app (§7).

A device's **identity** is vendor + product + serial, so two identical interfaces stay distinct and keep their routing across replugs and reboots. With no serial, it falls back to the hub port.

**Class-compliant only (U10).** Nothing in `devd` or the bridges knows a vendor or a model: every USB interface is handled the same way, through the kernel's generic USB audio class driver (`snd-usb-audio`). Consequences:

- A device's own settings (its internal routing, preamp gain, phantom power) are set on the device, or with its maker's app on a computer, and the device keeps them. StudioRunner takes its USB channels as they are.
- **The 18i20 (3rd gen):** it is class compliant. It ships in a "mass storage" mode for first-time setup on a computer, and reports say its audio doesn't work on Linux until that mode is off. It is switched off on the device itself (hold the 48V button for 5 s while powering on) and stays off. D0 confirms this on the board.
- The kernel itself carries vendor mixer code for some interfaces (for Focusrite, `scarlett2`, inside `snd-usb-audio`) and may load it on its own. StudioRunner never reads or writes those controls and doesn't depend on them.
- A device that isn't class compliant is listed as "not supported", not worked around.

**The computer** is one fixed device: "Computer (USB)", **16 channels in from the computer, 8 out to it** (U9). USB gives a device no way to learn the host's name, so the user can rename it (§7, `alias`). It's low priority: if anything is tight (the gadget, USB bandwidth, CPU), it drops to 8 × 8.

### 4.2 AVB: the board as controller

The board already has its own AVDECC entity (`avdecc_entity.py`, one talker and one listener stream of 8 channels) and a bench controller (`avdecc_probe.py`: discover, read a model, connect). The controller grows out of that code into a service.

- **Find:** listen for ADP announcements; keep a list of entities and when they leave.
- **Name:** read each entity's model (AEM READ_DESCRIPTOR): the entity name, its stream outputs and inputs, and the audio cluster names (the per-channel names, where a device has them).
- **Connect:** when the user picks an AVB channel as a source, the board connects that talker's stream to a free listener sink of its own (ACMP CONNECT_RX). When the user picks an AVB listener's channel as a destination, it connects one of the board's talker streams to that listener.
- **Coexist:** another controller (Hive, macOS) may make connections too. The board shows them and doesn't undo them.

**The board's own streams (U14):** from 1 + 1 to **8 listener streams and 8 talker streams of 8 channels each**. What limits the count:

| Limit | 8 + 8 | 16 + 16 |
|---|---|---|
| **Network:** a class A talker stream of 8 channels takes ~16.5 Mb/s (S32_BE); gigabit allows 750 Mb/s of class A | 132 Mb/s: fine | 264 Mb/s: fine |
| **Pool ports** (with the computer 16/8, the 18i20 18/20, the M2 2/2) | ~100 in, ~94 out | ~164 in, ~158 out: fits the **192** (U19) |
| **CPU:** each stream moves 8,000 packets/s each way. Today's bridge is one alsa-plugins AAF device per stream, one system call per packet, its cost not measured | needs the engine below | needs the engine below, and measuring |
| **The core:** it takes at most 48 inputs and feeds at most 32 outputs at once | already more than the core can use at once | twice that |

- **What more streams buy:** not more audio at once (the core caps that), but more *devices* at once. Each AVB device sends its own streams, so 8 listener streams means hearing from 8 devices together, even if only a couple of channels of each are used.
- **Streams run only when connected.** An idle stream costs no CPU and reserves no bandwidth.
- **The AVB engine (part of D5):** one process for all streams instead of one AAF device per stream, using batched packet I/O (a packet ring for receiving, `sendmmsg` for sending: one wake-up per period instead of per packet). The GEM's credit-based shaper already spaces the packets on the wire (`avb_net.py`), so batching costs no timing accuracy. This also replaces the third-party AAF plugin with our own standard AAF code (no device-specific code, U10). D0 measures today's per-stream cost to size it.
- **16 + 16:** possible on the network, and with the engine probably on the CPU. The pool is **192 ports each way (U19)**, so going from 8 + 8 to 16 + 16 is software only, once D0 and D5 show the CPU can carry it.

Four or more class A talker streams change `avb.conf`'s shaper reservation (`idleslope_kbps`, today 20,000 for one stream), and `msrp.py` declares one stream per connection.

**Testing (U11):** there is no AVB switch on the bench yet. Until it arrives, D2 is tested point to point with the Mac, as Phase 10 was; discovering and connecting *several* devices waits for the switch. The switch has to be AVB-capable (gPTP and SRP/MSRP, ideally Milan-certified): an ordinary switch passes neither the clock nor the stream reservations.

**Media clock (question Q5):** the board's clock follows gPTP. A talker whose media clock runs free can't be heard without a resampler. As controller, the board can set each entity's clock source to a stream from the board (AEM SET_CLOCK_SOURCE), so the whole system runs on the board's clock. That fits StudioRunner as the brain, and it avoids resampling AVB.

---

## 5. Routing by device

- **Endpoints.** An endpoint is one channel of one device in one direction. The server numbers each endpoint the first time it sees it and keeps the number for good, in its saved state. A channel's `source` holds an endpoint number, not a port.
- **Run time.** The server maps endpoint → pool port through what `devd` reports and writes the input patch (and the output patch) accordingly. A device that disappears leaves its endpoints "missing": routed channels go silent, and the routing returns with the device.
- **Snapshots and persistence** keep endpoint numbers, so a snapshot recalls "18i20 input 3" whatever port it lands on that day.
- **Timecode** (`system/timecodeSource`) picks an endpoint too.
- **Port allocation:** `devd` gives each device a contiguous block and tries to give it the same block next time (easier to read in logs; nothing depends on it).
- **Migration:** flashing a new image resets the state, as it always has. There's no conversion from port numbers.

---

## 6. Can the PS carry it?

Four Cortex-A53 cores (one core = 100 %, all four = 400 %). The costs, from what's measured:

| Load | Basis | Estimate |
|---|---|---|
| **USB host resampling, libsamplerate "fastest"** | measured 2026-10-07: 8.2 % of a core per direction for 2 channels, about **4.1 % per channel** | 18i20 (18 + 20 = 38 channels): **~156 %**. M2 (4): ~16 %. **Together ~170 %, over 1.5 cores.** |
| The computer link (16 + 8) | no resampling (the Mac follows the board's pitch servo); copying only | a few % |
| AVB, 8 + 8 streams (U14) | today's 1 + 1 not measured; one AAF device per stream, a system call per packet, 8,000 packets/s each way per stream | **unknown: measure (D0)**; the batched engine (§4.2) is the plan |
| OSC server, meters, AVDECC, gPTP, media clock | today's baseline, not measured as a whole | measure (D0) |

**My reading:** the counts are fine on paper except for the USB host resampling, which with today's resampler would take over a third of the whole CPU for the 18i20 alone. That's the one thing to fix, and it's very fixable:

- **A cheaper resampler.** libsamplerate is general-purpose (any ratio, plain C, no NEON). The ratio here only wanders by a few hundred ppm around 1. A fixed polyphase filter (e.g. 32 taps, interpolating between two phases) written with NEON should cost **well under 1 % per channel**, an order of magnitude less. Estimate, not measured; that's D0's job. speexdsp's resampler (NEON on aarch64) is the off-the-shelf candidate to compare.
- **Fallbacks**, if neither is enough:
  - Resample in the PL (an ASRC block of ~10 DSPs). A real change to the front door's design, so only if needed.
  - Clock the 18i20 from the board so it needs no resampler. It syncs to ADAT or S/PDIF in, which the board doesn't have today, so new hardware. Not proposed.

**The CPU needs measuring before any FPGA work (D0).**

---

## 7. The OSC API (changes to `docs/FPGA Mixer OSC Standard.md`)

Everything here is additive except the output patch (Q2). `schemaVersion` stays 1 unless Q2 replaces `destination`.

### 7.1 The device list, in the config

A new top-level `devices` array in `get/system/config`:

```json
"devices": [
  { "id": "usb:1235:8215:P9X4A1B2", "kind": "usbHost", "name": "Scarlett 18i20 USB",
    "alias": "Drum rack", "state": "connected",
    "clock": { "mode": "resampled", "ppm": -12.4 },
    "inputs":  [ { "endpoint": 101, "label": "Analogue 1" }, ... ],
    "outputs": [ { "endpoint": 201, "label": "Line 1" }, ... ] },
  { "id": "computer", "kind": "usbDevice", "name": "Computer (USB)", "state": "connected", ... },
  { "id": "avb:001b92fffe0a1c3d", "kind": "avb", "name": "MacBook Pro", "state": "available",
    "streams": [ { "index": 0, "direction": "output", "name": "Output 1-8", "connected": false } ],
    "inputs": [ ... ], "outputs": [ ... ] }
]
```

- **`kind`:** `usbHost`, `usbDevice`, `avb`.
- **`state`:**
  - `connected`: ready to use.
  - `available`: AVB, seen on the network but none of its streams connected to the board. Picking one of its channels connects it.
  - `missing`: remembered, not present. Its endpoints stay pickable and stay silent.
- **`clock`:** how the device is clocked (`board`, `resampled` with its servo's ppm, `mismatch` for an AVB talker on its own clock).
- **`source` and `destination` keep `options` and `optionLabels`**, now endpoint numbers and labels like "Scarlett 18i20 · Analogue 1". An old controller still works, with a flat list.

### 7.2 Notifications

A device arriving, leaving or changing state sends the existing `config/changed`. Controllers already re-read the config on it, so there's no new mechanism. Hotplug is rare enough that a full re-read is fine.

### 7.3 New commands

```
/<name>/device/alias      "<deviceId>" "<text>"      rename (stored; "" clears)
/<name>/device/forget     "<deviceId>"               drop a missing device and its endpoints
/<name>/device/connect    "<deviceId>" <stream:int>  AVB: connect that talker stream to a free board sink
/<name>/device/disconnect "<deviceId>" <stream:int>
/<name>/device/label      <endpoint:int> "<text>"    rename one channel (stored; "" restores the device's own name)
```

They're echoed to every controller like a `set`, and refused with an *Error reply* when they can't happen (no free sink, unknown device, a forget while connected).

### 7.4 The output patch (only if Q2 is "port-side")

A new command kind:

```
/<name>/set/patch/out  <endpoint:int> <tap:int>
/<name>/get/patch/out  <endpoint:int>
```

- **`tap`:** 0 = nothing; otherwise one of the taps the config lists (`patchTaps`, with labels): each output channel, each bus, and each input channel's direct out (its tap point is question Q6).
- Several endpoints may carry the same tap.
- Kept across a power cycle and carried by snapshots, like the input patch.
- **`destination`** on `outputChannel` either stays as a shortcut that writes `patch/out`, or is retired (schemaVersion 2). Question Q2.

---

## 8. The controller app (StudioRunner)

The app is the user's repo. At its step I write a controller spec (like `timecode_controller_spec_2026-11-18.md`); the app changes follow from it:

1. **Grouped source and destination picker.**
   - Sections by kind (USB, Computer, AVB network), then device, then channel.
   - Missing devices greyed out, with "(disconnected)". AVB devices not connected yet marked as such; picking one of their channels connects them.
   - A search field: 48 channels × several devices is a long list.
2. **Strip labels:** the device's short name (its alias if set) and channel, e.g. "Drums · A3".
3. **A Devices panel:**
   - Every device with its state, clock (locked, resampled and its ppm, mismatch) and dropouts.
   - Rename (alias), forget a missing device.
   - AVB: the network's entities, their streams, which are connected to the board, connect and disconnect.
4. **An output patch page** (if Q2 is port-side): every output endpoint, grouped by device, with a picker of taps.
5. **48 / 32 / 16 strips:**
   - The channel views need banking or scrolling at 48 inputs.
   - The matrix view grows to 48 × 32.
   - The mock device's profile (`MockProfile.swift`) gets the new counts, a `devices` block and the commands, so the app can be built and tested without the board.
6. **`config/changed` on hotplug:** already handled. Check it's not disruptive mid-edit (a picker that's open when a device leaves).

---

## 9. The steps

Each step ends in something that runs, and the bench check is the user's (as always).

| Step | What | Where | Bitstream |
|---|---|---|---|
| **D0** | **Measure.** The 18i20 on the current image, no change: `lsusb`, `/proc/asound/cards`, `stream0`, with its mass storage mode switched off on the device (48V button at power-on); that it plays and records as a plain class-compliant device. The CPU: `test_bridge_rate --bench` gains `--channels N`; libsamplerate at 38 channels vs a NEON polyphase candidate vs speexdsp; `top` with today's AVB and USB bridges running. | board, user | unchanged |
| **D1** | **Discovery and naming, software only.** `devd`, endpoints in the server, the `devices` config, alias and forget, the OSC Standard section, the mock profile. Works on today's ports: the interface on the Type-A (if ≤ 4 channels, as the M2 is) and the computer, with real names. | server, Linux | unchanged |
| **D2** | **AVDECC controller.** Discover, name and connect, for today's one listener and one talker stream. Media clock (Q5) if decided. | Linux | unchanged |
| **D3** | **The wide link and the pool, core unchanged.** `pcm_pool_link`, 192 + 192 ports, the input patch over the pool, UIO + `libpcmpool`, the three bridges ported. Regression: everything that works today still works, through the new link. | PL + Linux | new |
| **D4** | **The core to 48 × 32 × 32** (and the output patch, only if Q2 asks for it). Windows, router, meters, smoothing; the server's counts; regressions and mutants. | PL + server | new |
| **D5** | **Many devices.** Several USB host devices at once (the 18i20 + the M2, one bridge and resampler each); the AVB engine and 8 + 8 streams (16 + 16 if the pool is 192 and the CPU allows), multi-device AVB once the switch is here; the computer at 16 in / 8 out. | Linux | D4's |
| **D6** | **The app** (§8), from the controller spec. | app (user) | — |

D1 and D2 give visible results on the current hardware before any FPGA work. D3 and D4 are split so that a regression points to either the link or the core, not both. They could be one bitstream if speed matters more (question Q7).

---

## 10. Questions for the user

**All answered (U9, U12–U18).** Kept for the record.

| # | Question | My recommendation |
|---|---|---|
| ~~Q1~~ | ~~The computer link, "16 × 8": which way is 16?~~ | **Answered (U9):** 16 computer → board, 8 board → computer; low priority. |
| ~~Q2~~ | With 32 output channels (U8), keep one destination per output channel for now? | **Yes, for now.** 32 covers the 18i20, the computer and the M2 together. Add the port-side output patch with direct outs (§7.4) later, when AVB talker channels and multitrack recording need more feeds than 32; the core's sizes don't change for it. |
| ~~Q3~~ | Pool size: 64, 96 or 128 ports each way? | **128.** Today's devices need about 68 in and 62 out (computer 16/8, 18i20 18/20, M2 2/2, AVB 32/32). The cost difference is small (§3), and a bigger pool means no rebuild for a second big interface. |
| ~~Q4~~ | The board's AVB streams: how many listener sinks and talker sources? | **4 + 4 of 8 channels.** More is possible but every stream is a process and network bandwidth. |
| ~~Q5~~ | Should the board, as controller, set other AVB devices to its clock? | **Yes**, it's the brain. A talker that can't follow is shown as `mismatch` rather than resampled. |
| ~~Q6~~ | Where is an input channel's direct out tapped? | **After its inserts, before its fader** (the usual recording tap). |
| ~~Q7~~ | D3 and D4 as two bitstreams or one? | **Two.** Slower, but a fault is easier to place. |
| ~~Q8~~ | The dynamics WIP is on `main` (unverified, three server tests failing), and D4 changes the router it touches. Finish dynamics step C first, or set it aside on its branch and build D3/D4 from the last verified state? | **D1 and D2 now** (software, no conflict). Decide before D3. |

---

## 11. What this doesn't cover

- Sample rates other than 48 kHz. A device that only runs at 44.1 or 96 kHz is listed with `clock: unsupported`.
- Controlling devices' own settings (preamp gain, phantom power, internal routing): ruled out by U10 (no device-specific code). They are set on the device or with its maker's app.
- MIDI over the same devices.
