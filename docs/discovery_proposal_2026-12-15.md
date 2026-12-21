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

**Baseline:** `tc1` / `eq2` on the board (complete, untested); `p15e` is the last formally benched image. `main` holds the unverified dynamics step C code; since 2026-12-21 on `dynamics-step-c` it is safe on a card without the dynamics pool, and its server tests pass (`dynamics_proposal_2026-11-22.md` §11.5).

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
| **Pool ports** (with the computer 16/8, the 18i20 20/20 as measured in §12.7, the M2 2/2) | 102 in, 94 out | 166 in, 158 out: fits the **192** (U19) |
| **CPU:** each stream moves 8,000 packets/s each way. Today's bridge is one alsa-plugins AAF device per stream, one system call per packet, its cost not measured | needs the engine below | needs the engine below, and measuring |
| **The core:** it takes at most 48 inputs and feeds at most 32 outputs at once | already more than the core can use at once | twice that |

- **What more streams buy:** not more audio at once (the core caps that), but more *devices* at once. Each AVB device sends its own streams, so 8 listener streams means hearing from 8 devices together, even if only a couple of channels of each are used.
- **Streams run only when connected.** An idle stream costs no CPU and reserves no bandwidth.
- **The AVB engine (part of D5):** one process for all streams instead of one AAF device per stream, using batched packet I/O (a packet ring for receiving, `sendmmsg` for sending: one wake-up per period instead of per packet). The kernel's credit-based shaper spaces the packets on the wire (`avb_net.py`). *Corrected 2026-12-21: this said the GEM does it in hardware; on this chip it runs in software and costs CPU per packet.* Designed in `avb_engine_proposal_2026-12-21.md`. This also replaces the third-party AAF plugin with our own standard AAF code (no device-specific code, U10). D0 measures today's per-stream cost to size it.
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

**Measured since (2026-12-21, §12.7): AVB is the larger problem, not the resampler.** The estimates here are kept as written.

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
| ~~Q8~~ | The dynamics WIP is on `main` (unverified; three server tests failing until 2026-12-21), and D4 changes the router it touches. Finish dynamics step C first, or set it aside on its branch and build D3/D4 from the last verified state? | **D1 and D2 now** (software, no conflict). Decide before D3. |

---

## 11. What this doesn't cover

- Sample rates other than 48 kHz. A device that only runs at 44.1 or 96 kHz is listed with `clock: unsupported`.
- Controlling devices' own settings (preamp gain, phantom power, internal routing): ruled out by U10 (no device-specific code). They are set on the device or with its maker's app.
- MIDI over the same devices.

---

## 12. D0 plan: measure first (2026-12-15, for the user's review)

D0 builds nothing for the image. It answers four questions before any design work starts:

1. Does the 18i20 (3rd gen) work on the board as a plain class-compliant device, next to the M2?
2. What does resampling cost per channel, with today's resampler and with cheaper ones, and at what quality?
3. What does today's AVB bridge cost per stream?
4. How much CPU is left with everything running?

### 12.1 The 18i20 (no build; the user, on the current image)

- On the 18i20: switch off mass storage mode once (hold 48V while powering on).
- Plug it into the board's second Type-A port, the M2 staying in the first.
- On the board: `lsusb` (both on the hub), `/proc/asound/cards` (two cards), the 18i20's `stream0` (expect 18 capture and 20 playback channels at 48 kHz).
- One by-ear check: `speaker-test` on its first output pair while the M2's bridge keeps running (the hub carries both; no dropouts on either).

The USB host bridge only opens the card named `M2` (`usbhost.conf`), so the 18i20 is free for the test.

### 12.2 The resampler benchmark (a test binary, built on the VM)

`test_bridge_rate --bench` today runs 2 channels of libsamplerate only. It gains:

- **A channel count:** 2, 8, 20 and 38 channels (38 = the 18i20 both ways), reported as % of one core per channel.
- **A quality figure** for each converter: a sine through it at +100 ppm, at 1 kHz, 10 kHz and 18 kHz, and the error against a fitted ideal sine (SNR in dB). Cost alone would favour a converter that just sounds worse.
- **Two cheaper candidates** next to libsamplerate "fastest":
  - **speexdsp's resampler** (in oe-core, NEON on aarch64): off the shelf.
  - **Our own polyphase prototype** (`bridge_rate_poly.c`, same `bridge_rate` interface as today's stage, so a drop-in): a windowed-sinc filter table computed once; for each output frame the filter for that frame's phase is computed once and then applied to every channel, so the per-channel cost is a short multiply-accumulate that the compiler turns into NEON. Its taps are set so its quality at least matches libsamplerate "fastest".
- Quality numbers are the same on any machine, so they're measured on the VM. **Cost is only meaningful on the board's A53s.**

### 12.3 AVB and the whole system (no build)

With today's services running and in use (the Mac streaming AVB both ways, the M2 bridge running, the app connected with meters): `top` in batch mode over 30 s. It gives each process's share, so today's AVB bridge cost per stream (one each way) and the idle CPU left.

### 12.4 Getting the binary to the board

Copy one file: the binary is in `build/d0/` on the PC, and `scp` takes it straight to the board. Nothing in the image changes. (Decided by the user, 2026-12-15. Since 2026-12-18 the board, the Mac and the PC share the AVB switch's network, so the PC reaches the board at `10.0.0.2` itself; before that only the Mac could.) A new image was the alternative: not worth it for one benchmark, and a reflash resets the saved routing.

### 12.5 What D0 decides

- The resampler for D5 (and whether its prototype becomes the real stage).
- Whether 16 + 16 AVB streams look affordable, and how urgent the batched AVB engine is.
- Whether the 18i20 needs anything beyond U10's "plain class compliant".

The results go into this section, and the facts database records the measurements' doc.

### 12.6 D0 built, and the quality results (2026-12-15)

**Built:**

- `fpgamixer-bridge-core/bridge_rate_poly.{c,h}`: the polyphase prototype (64 taps × 256 phases by default, Kaiser β 9, cutoff 0.90 of Nyquist; the filter computed once per output frame and applied to every channel). Not used by any bridge.
- `fpgamixer-bridge-core/bench_rate.c`: the benchmark (`quality`, `cost [seconds]`, or both).
- `recipes-apps/fpgamixer-rate-bench`: builds it with the board's toolchain, with speexdsp 1.2.1's `resample.c` compiled in from its release tarball (NEON on), so the binary needs only libsamplerate, which the image has (0.2.2). Not in any image; `do_deploy` puts the binary in `deploy/images/`. Its inner loops use NEON (`fmla v.4s` in `rate_poly_process`).
- The binary: `build/d0/fpgamixer-rate-bench` on the PC (not in git), MD5 `1e212e12ea845b6efc65ad835712053e`.

**Quality** (run under QEMU on the VM: the same binary as on the board, and the numbers don't depend on the CPU). A −6 dBFS sine at +100 ppm; SNR in dB against the fitted ideal sine, gain in dB in brackets. Channel 1 stayed exactly silent for every stage.

| Stage | 1 kHz | 10 kHz | 18 kHz | 20 kHz |
|---|---|---|---|---|
| lsr-fastest (today) | 119.7 (0.00) | 107.1 (0.00) | 97.7 (−0.51) | 96.1 (**−6.27**) |
| lsr-medium | 135.5 | 128.5 | 120.5 | 118.9 |
| spx-5 | 112.1 | 113.8 | 105.6 | 105.5 |
| spx-8 | 120.8 | 113.4 | 109.5 | 104.6 |
| **poly-64** | 106.5 | 105.8 | 105.4 | 98.0 (−0.07) |
| poly-32 | 98.4 | 99.4 | 98.2 | 95.0 (−1.22) |

- Every stage is far below audibility (100 dB SNR is about the 24-bit converters' own noise floor at −6 dBFS).
- Today's stage cuts 6 dB at 20 kHz (its passband ends at 80 % of Nyquist). poly-64 is flat to 20 kHz and at least as clean from 10 kHz up.
- poly-64's ~106 dB ceiling comes from interpolating between 256 table rows; more rows would raise it, if it ever mattered.

**Cost:** to be measured on the board (§12.1–12.3, the user's bench, run from the PC). `cost 2` (2 s of audio per run) is enough and should take about a minute; `cost 10` would take several. Under QEMU the timings mean nothing.

### 12.7 Bench results (2026-12-21, the user's run, from the PC)

**The 18i20 enumerates as a plain class-compliant device next to the M2.** Both sit on the same hub at high speed (`1.1` and `1.2`), and the card id is `USB`. At 44.1 / 48 kHz it offers **20 playback and 20 capture channels**, not 18 capture as assumed (the extra two are probably its loopback pair, not checked). S32_LE, 24 bits, asynchronous, implicit feedback. At 88.2 / 96 kHz it is 18 + 18, at 176.4 / 192 kHz 10 + 10. Pool totals: 102 in / 94 out with 8 + 8 AVB streams, 166 / 158 with 16 + 16, so 192 still holds.

**Not shown yet:** that it plays (the tone test isn't in the terminal), and that the M2 is undisturbed while it does. The M2 log that was captured is from process 327, but the running bridge was 323, so it is from another start of the bridge, probably an earlier boot (the command lacked `journalctl -b`).

**Resampler cost**, % of one A53 core for all the channels together. First run with audio playing, second without:

| Stage | 2 ch | 8 ch | 20 ch | 38 ch |
|---|---|---|---|---|
| lsr-fastest (today) | 7.5 / 9.4 | 28.4 / 35.7 | 62.6 / 64.1 | 120.4 / 109.3 |
| spx-5 | 8.2 / 8.0 | 32.8 / 32.1 | 82.9 / 80.9 | 158.4 / 154.5 |
| **poly-64** | 9.8 / 9.6 | 11.7 / 11.4 | **23.1 / 22.6** | 46.0 / 45.2 |
| poly-32 | 5.2 / 5.1 | 6.4 / 6.3 | 12.6 / 12.4 | 25.3 / 24.5 |

(lsr-medium and spx-8 cost 140-300 % at 20-38 channels: out.)

- **The 18i20, 20 + 20 channels:** ~46 % of a core with poly-64, against ~127 % with today's stage: **2.8 times cheaper**. §6 hoped for about ten times and well under 1 % per channel; it is 1.1-1.2 %.
- **At 2 channels poly-64 is no cheaper than today's stage** (its loop only pays off across many channels), so the M2 gains nothing from it as written.
- speexdsp is dearer than libsamplerate from 20 channels up: dropped.
- The prototype is plain C. A hand-written NEON loop may improve it; not tried.

**The whole system**, `top` over 30 s, % of one core:

| Process | % |
|---|---|
| **AVB bridge** (1 stream in + 1 out) | **52.7** |
| USB host bridge (M2, 2 + 2, resampled) | 20.2 |
| OSC server (largest `python3`) | 3.2 |
| USB device bridge (8 + 8) | 1.9 |
| Everything else | ~2 |
| **Total** | **~80 of 400** |

- `top`'s summary line says only 3.5 % of the CPU (14 % of one core) was busy, which contradicts the ~80 % its processes add up to. The per-process figures are the ones used here: the M2 bridge's 20.2 % agrees with the benchmark (two directions at 7.5-9.4 % each). The likely reason: this kernel samples CPU use 250 times a second, and work repeating every 2 ms can fall between the samples (`avb_engine_proposal_2026-12-21.md` §1).
- The AVB bridge's accumulated CPU time (30 min 20 s in 61 min of uptime) gives the same ~50 %, so it is not a momentary peak.

**What it means:**

| Load, % of one core (400 available) | Today's code | With poly-64 |
|---|---|---|
| 18i20 (20 + 20) | ~127 | ~46 |
| M2 | ~20 | ~20 |
| Computer (16 + 8), server, the rest | ~8 | ~8 |
| **Everything but AVB** | **~155** | **~74** |
| AVB 8 + 8, today's bridge (8 x 52.7) | **~420** | ~420 |

*Measured better since (`avb_engine_proposal_2026-12-21.md` §8): with the kernel's work included, today's bridge takes 84 %, not 53 %, so 8 + 8 would need ~675 %.*

1. **8 + 8 AVB streams can't run on today's bridge:** it would need more than the whole CPU by itself. The batched engine (§4.2) is required, not an optimisation. Even 4 + 4 would take ~210 %.
2. **Target for the engine:** to keep the whole system near half the CPU (200 %), 8 + 8 has to fit in ~125 %, i.e. ~16 % per in + out pair, **about 3.4 times cheaper than today**. 16 + 16 in the same budget needs ~6.7 times.
3. **The resampler for D5 is the polyphase stage**, on cost and on quality (§12.6). It needs the full unit tests before it goes into a bridge.
4. AVB is the largest unknown left in the plan, so the engine should be prototyped and measured **before D3**, not first met in D5. The plan: `avb_engine_proposal_2026-12-21.md`.

**The 18i20 playing (2026-12-21):** `speaker-test` streamed a stereo tone to it for 30 s at 48 kHz without an xrun. **Not shown:** that it was heard (nothing was plugged into its outputs), and that the M2 bridge ran on undisturbed: its log was only read minutes later (clean: 48,000 frames/s, no new xruns between the two readings).

## 13. D1 plan: discovery and the port allocator (2026-12-21)

**State: DECIDED (PQ1, PQ2 as recommended, the user, 2026-12-21).** Step 0 (the capture) done 2026-12-21. Next: building.

*An earlier draft of this section, the same day, set fixed rules for today's ports and asked DQ1–DQ3. It is withdrawn (the user): §5 already makes `devd` the allocator, U18 already puts the software first, and §5 already says old saved states aren't converted.*

**What D1 delivers:** the system as designed, on today's bitstream. `devd` finds every sound device, names it, and gives it ports from the pool at run time. The server routes by device and channel, not by port. A device that is unplugged keeps its routing and gets it back when it returns. D3 only replaces the pool underneath: nothing above it changes.

### 13.1 The pool

One table (`devd`'s only knowledge of the bitstream) lists the pool's ports, in **segments**: a run of ports that one bridge serves.

| Segment | Today (`tc1`) | From D3 |
|---|---|---|
| USB host | ports 1–4 (link #3), **one** device: one bridge holds the link | one segment of **192 each way**, for every kind, any number of devices |
| Computer | ports 5–12 (link #1), the computer, 8 / 8 | |
| Network (AVB) | ports 13–20 (link #2), the board's one stream each way, 8 / 8 | |

Today the segments are fixed by the FPGA (each link is opened by one program), so only one USB interface can have ports at a time, at most 4 channels each way. That is a limit of today's bitstream, not of the allocator: the allocator's tests run it against the D3 pool as well.

### 13.2 `fpgamixer-devd` (new: Python, standard library only, its own service)

- **Finds:** the kernel's device events (netlink) for sound cards coming and going, with a rescan every few seconds as a safety net.
- **Identifies** each USB sound card by vendor + product + serial, else the hub port (§4.1). The ALSA card id can't be used: the 18i20's is just `USB`.
- **Names** it from the USB product string, and its channels from the device's own channel names where it has them, else "In 1 … In N" / "Out 1 … Out N"; counts its channels per direction at the rate used (§13.3).
- **The computer** is a device too, "Computer (USB)", connected while a computer has the board's USB port configured (the gadget's UDC state). **The network** is the device "Network (AVB)" until D2 names what is connected.
- **Allocates** (the rules in §13.4), then **starts the bridge** for each USB device on its block: the USB host bridge becomes a template unit (`fpgamixer-usbhost-bridge@`), one instance per device, given the card's number, its ports and its channel count. Today at most one instance runs; in D5 several. Nothing knows a vendor or model (U10).
- **Reports** to `/run/fpgamixer/devices.json` (replaced whole on each change): every device, its state, its channels and each channel's port (or none).
- **Remembers** each device's last block in `/var/lib/fpgamixer/devd.json`.
- **Takes one command** from the server, `forget <id>`, on a local socket.

### 13.3 Any class-compliant device (the user, 2026-12-21)

**D1 must work for any class-compliant USB audio device, not just the M2 and the 18i20.** Nothing is written for a vendor or a model (U10). Everything comes from what the class standard and the kernel's generic driver report: the USB descriptors, `stream0`, the sysfs strings. The two real devices are test examples, not the target.

**The capture (2026-12-21, both plugged in, `build/d0/usb_capture.txt`)** shows the kind of variety to expect:

- **Channels depend on the sample rate.** The 18i20 offers 20 each way at 44.1 / 48 kHz, 18 at 88.2 / 96 and 10 at 176.4 / 192, as separate alternate settings. The M2 offers 2 at every rate. `devd` counts the channels of the setting that carries the rate used.
- **Channel names:** the 18i20's streaming descriptors point to channel names (UAC2 `iChannelNames`, string indexes 19 and 39); the M2's don't (0). The strings aren't in sysfs, so `devd` reads them from the device with the USB standard's own string request, through the kernel's generic USB file interface. Every device that has names gets them; every other gets "In N" / "Out N".
- Both are UAC2, high speed, S32_LE, asynchronous. Other devices won't be.

**What today's USB host bridge assumes, and D1 removes:**

| Today | D1 |
|---|---|
| The device's sample format is S32_LE | Any format the generic driver offers: the bridge's shared code already handles S24 and S32 in their layouts; **S16_LE** is added (common on UAC1 devices) |
| The same channel count both ways (`-n`) | In and out counted apart; **capture-only** (a USB microphone) and **playback-only** (a USB DAC or headphone amp) devices run one direction |
| The device runs at 48 kHz | 48 kHz when offered (nearly every device). **Otherwise its nearest rate, resampled**: the resampler already runs on every USB host channel, so only its centre ratio changes (48000 / the device's rate) |
| One audio stream per direction | A device with several (`stream1` …, more PCM devices) has all their channels listed; they run once D5 gives a bridge per stream |
| Found by its ALSA card id | Found by its card number, which `devd` passes (card ids aren't unique: the 18i20's is `USB`) |

**Listed as "not supported", with the reason:** a sound card that isn't USB audio class (vendor-specific, `scarlett2`-only controls, MIDI only), or a format no bridge can take. Never worked around.

**Checked by tests, not by hand:**

- `devd` and the bridges are run against **made-up devices of many shapes**, generated in the tests: capture only, playback only, mono, 1 in / 8 out, 32 × 32, UAC1 full speed, S16_LE, S24_3LE, 44.1 kHz only, channels that change with the rate, several streams, no serial, no product string, channel names partly empty.
- **A source check:** the tests fail if `devd` or the bridge code contains a USB vendor or product id, or a maker's or model's name.
- The two real captures stay as examples, **with their serial numbers replaced** by made-up ones (the repo is public).
- **The bench** adds whatever other class-compliant device is at hand (a USB headset, a microphone, a phone in USB audio mode), unprepared: the point is that it just appears.

### 13.3a Channel colours (the user, 2026-12-21)

Added to D1 by the user, built with the server's part, before the image: **a colour per channel**, mostly a controller change, but held by the mixer as a config field so every controller shows the same one. Decided the same day: a fixed palette, and per channel.

- **The module `color`** on `inputChannel`, `busChannel` and `outputChannel`: an `enum`, **0 = None** (the default: the controller's own look), then a fixed, named palette: 1 Red, 2 Orange, 3 Yellow, 4 Green, 5 Cyan, 6 Blue, 7 Purple, 8 Pink, 9 White. The config lists them (`options`, `optionLabels`); each controller draws them in its own shades (light and dark themes, and later a surface with few LED colours), so the colours are names, not RGB values. Colours are appended, never renumbered.
- An ordinary parameter, like `name`: set, get, echo to every controller, kept across a power cycle, carried by snapshots. **Never linked:** each channel of a virtual group keeps its own colour.
- **Documents:** the OSC Standard gets a *Channel colours* section; the controller spec covers where the app shows it (strip, picker rows, the matrix).
- **Tests:** in the server's suite, as for names; the bench sets one and reboots.

### 13.4 The allocation rules

1. First come, first served.
2. A device asks for a contiguous block of its channel count each way, in a segment of its kind.
3. **Sticky:** it gets its last block again if that is free. A missing device's block is held for it, until a newcomer needs the room; then the newcomer takes it and the missing device gets another block on its return (nothing depends on the numbers, §5).
4. **A device that doesn't fit** (PQ1): it gets the channels that fit, in order; the rest are listed as "no room". Today: the 18i20's first 4 each way, and a second interface none.
5. **When room is freed** (PQ2): a device short of ports gets more only when none of its channels are routed, or on its next plug-in, so a device in use never drops out to grow.
6. Changing a running device's block is never done: its bridge would have to restart.

### 13.5 The server

- **Endpoints** (§5): one channel of one device in one direction, numbered when first seen and kept for good in the saved state.
- `source`, `destination` and `system/timecodeSource` take endpoint numbers. Options and labels list every endpoint, "Device · channel", grouped by device in the config's order. The server maps endpoint → port from `devices.json` (checked every half second, as the AVB engine checks its table) and writes the patch.
- **Missing or "no room":** the channel's patch entry goes to 0 (silent) and its `source` / `destination` stays. When the device or its room returns, the patch is written again.
- **The API** (§7.1–7.3): the config's `devices` block; `device/alias`, `device/label` (stored by the server) and `device/forget` (refused while connected; passed on to `devd`); `config/changed` when a device comes, goes, is renamed or gets ports. `device/connect` / `disconnect` are D2's.
- **Old saved state** isn't converted (§5): the first boot of the D1 image starts unpatched, as a new image always has.
- **The simulator** gets made-up devices that can be plugged and unplugged, for the tests and for the app without the board.

### 13.6 Documents and the app

The OSC Standard: a new *Devices* section; *I/O patch* rewritten for endpoints. A controller spec for the app (the grouped picker, the Devices panel, "no room" and "disconnected"), as for the timecode. The app's changes are the user's (D6), and the mock profile follows the spec.

### 13.7 Tests and the bench

- **`devd`:** against the made-up devices and the two recorded ones (§13.3), plug / unplug sequences, two identical interfaces, no serial, a card that isn't USB, the computer coming and going.
- **The allocator, against both pools** (today's segments and D3's 192): sticky blocks, a newcomer taking a missing device's block, not fitting, growing only when idle, never moving a running device.
- **The server:** endpoints across restarts and snapshots, missing and returning devices, alias / label / forget and their refusals, `config/changed`, channel colours (§13.3a); then mutants (`mutate_py`). The image is checked inside as before.
- **The bench** (the user, about 15 minutes):
  0. ~~Before building, one command: the M2's and the 18i20's sysfs entries and descriptors.~~ Done 2026-12-21.
  1. The M2 appears by name; route it, hear it.
  2. Unplug it: shown disconnected, silent. Plug it back: the routing returns by itself.
  3. Any other class-compliant device at hand: it appears by name, with its channels, and plays.
  4. Both interfaces: the first plugged in has ports, the other shows "no room". Unplug the first: the second gets its 4.
  5. Unplug the Mac's USB: "Computer (USB)" shows disconnected.
  6. Rename a device and a channel and give a channel a colour, reboot: names, colour and routing kept.

### 13.8 Not in D1

More than one USB interface with ports, and more than 4 channels from one (D3's pool); the computer at 16 in (D3); AVB device names and connections (D2); the polyphase resampler (D5); the app itself.

### 13.9 Questions for the user

| | Question | Recommendation |
|---|---|---|
| ~~PQ1~~ | The pool is full, or a device needs more than is free: | **It gets the channels that fit, in order**; the rest show "no room". The alternative, nothing until it all fits, leaves a usable device silent. **Decided as recommended.** |
| ~~PQ2~~ | Room is freed (another device unplugged) while a device is short: | **It grows only when none of its channels are routed, or on its next plug-in.** Growing a device in use means restarting its bridge: a dropout on audio that is playing. **Decided as recommended.** |

### 13.10 Progress

**Stage 1, 2026-12-21: the device reader and the allocator.** Done and tested, not yet on the board; uncommitted.

- **`tools/devd_scan.py`** reads every USB sound card from what the class standard and the kernel's generic driver report: identity, names, and for each stream and direction the rate, format and channel count the bridge will use (48 kHz when offered, else the nearest, resampled). It reads the device's own channel names (UAC1 and UAC2 `iChannelNames`, from the streaming setting or its terminal) with the USB standard's string request through usbfs, without claiming any interface. It lists a device that isn't audio class, has no streams, or offers no format the bridge takes as not supported, with the reason.
- **`tools/devd_pool.py`**: today's three segments and D3's 192-port pool, with the rules of §13.4 (PQ1, PQ2).
- **The bridge's shared code** converts 16-bit samples (S16_LE) as well: rounded and saturating on the way out, exact both ways for every 16-bit value.
- **Tests:**
  - `test_devd_scan` (39): the captured 18i20 and M2 (serial numbers replaced), and made-up devices: a UAC1 16-bit mono microphone, a playback-only DAC, 1 in / 8 out, 32 × 32, 44.1 kHz only, channels that change with the rate, several streams, no serial, no product string, two identical devices (by port, and with the same serial), names after predefined channels, names on the terminal, a second configuration, other interfaces beside the audio (MIDI, CDC, vendor-specific), unreadable descriptors.
  - `test_devd_pool` (22): both pools, and a randomised run of 600 plug / unplug / grow steps per seed, on each pool, that checks the rules after every step: no port given twice, segment limits kept, a device's block never changes unless it grew while idle.
  - `test_devd_generic` (4): no vendor, product, maker or model in the code of `devd` or the bridge's shared code (the check is itself tested on a planted sample), and `devd`'s format list is exactly what the bridge converts.
  - `test_bridge_convert` (C) for the 16-bit conversion, also under the undefined-behaviour checker.
  - Mutants (`scripts/mutants/d1_devd.json`): **35 / 35** caught (36 / 36 since stage 2). The first run caught 27 of 38: three of the survivors were dead code (removed), and eight were gaps in the tests (filled).
- On Windows and Linux: all pass.

**Stage 2, 2026-12-21: the `devd` service and the generic bridge.** Done and tested; built into packages on the VM, not yet on the board; uncommitted.

- **`tools/devd.py`** (`fpgamixer-devd`, its own recipe and unit):
  - finds devices from the kernel's events (netlink), with a rescan every 5 s;
  - lists every USB sound card, "Computer (USB)" (connected while a computer has configured the board's USB port) and "Network (AVB)";
  - gives them ports (stream 0 of each USB device; further streams are listed without ports until D5);
  - starts one `fpgamixer-usbhost-bridge@<hub port>` per USB device with ports, restarts it when its card number or ports change, stops it when the device goes;
  - reports to `/run/fpgamixer/devices.json`, keeps its memory (ports, and the channel names read from devices, read once per device) in `/var/lib/fpgamixer/devd.json`, and takes `forget` and `in-use` from the server on `/run/fpgamixer/devd.sock`.
  - **Split of work:** `devd` reports what is there now, with its ports; the server keeps the history (endpoint numbers, devices seen before, the user's names).
- **The USB host bridge** knows no device any more: no default card, the card by number, the format, rate and channel count each way from `devd`, either direction optional, only the channels with ports carried and resampled, the resampler centred on the two rates' ratio. The shared bridge code got a rate per side and a carried-channel limit; the USB device and AVB bridges build unchanged against it.
- Its unit is now a template, started only by `devd`, and stopped with it; `usbhost.conf` keeps only the resampler quality. The health summary lists `devd` and each bridge instance.
- **Tests:**
  - `test_devd` (18, and on Linux the real service loop for a few seconds): the bench devices at boot (the lower card number arrives first: the 18i20 gets today's 4 ports, the M2 "no room"), unplugging the first (the second gets the ports and its bridge, the first's stops), a replug and a new card number, the computer without a host, names read once and kept across restarts, ports kept across restarts, growing only when not in use (on D3's pool), a microphone at 44.1 kHz, an unsupported device, a second stream, `forget` and `in-use`.
  - `test_devd_generic` now also covers `devd.py`, the bridge's code, and the units and config (5).
  - The health summary's tests: every bridge instance, none running.
  - Mutants: the service **18 / 18** (`scripts/mutants/d1_devd_service.json`).
  - Built with the board's compiler (`-Wall -Wextra`, no warnings); the packages hold the expected files.
- **Not yet checked:** the bridge's new paths with real devices (different rates, one direction, carried channels): only the bench can. Until the server's part is done, the server still shows today's fixed port labels; with an image built now, whichever interface `devd` gives the ports to plays on "Analog 1–4" as before.

**Stage 3, 2026-12-21: the server, the documents, channel colours.** Done and tested off the board; not yet on the board; uncommitted.

- **`tools/mixer_devices.py`** (new, no OSC or hardware): the device table.
  - Endpoints are numbered the first time the mixer sees a device (in the order devd lists them, each device's inputs then its outputs, one series for both directions), and kept until the device is forgotten. More channels later get new numbers; none are dropped.
  - The table keeps every device seen, in that order, with devd's name, the user's alias, and per endpoint devd's label and the user's. It lives in the state file (`devices` branch, `MixerState.get_branch` / `set_branch`).
  - At run time: endpoint → port from the report, only while the device is connected and devd gave that channel a port.
  - `FileDevices` reads devd's report (when the file changes) and sends `in-use` / `forget` to devd's socket. `SimDevices` is the simulator's devd, with devd's own allocator on today's pool.
- **The server:**
  - `source`, `destination` and `system/timecodeSource` take endpoints; their options and labels ("Device · channel") come from the table; the patch windows and the timecode decoder get each endpoint's port now (0 while missing or without room).
  - devd's report is looked at every 0.5 s. When it changes, the table follows, the patch is pushed again if a port changed, and `config/changed` goes out if the config changed. devd is told the routed devices when that set changes and after every new report (in case devd restarted).
  - The config's `devices` block and the `"devices"` capability; `device/alias`, `device/label`, `device/forget` (echoed, then `config/changed`; forget sets every channel using the device to 0, and the timecode source); refusals as error replies.
  - A snapshot's unknown endpoint is recalled as None, not refused.
  - A state without the table (from before D1) has its patch and timecode source cleared at the first start (§5, no conversion); the rest is kept.
  - The simulator: `--sim-devices` (default `sim:interface`), `/<name>/sim/plug` and `/sim/unplug` (`sim:interface` 4 × 4, `sim:big` 20 × 20, `sim:mic`, `sim:unsupported`).
  - **Channel colours** (§13.3a): the `color` module on the three channel zones.
  - The stress tool (`osc_stress.py`) draws endpoints from the config; its speaker rule is now "a USB host device's outputs" (the Analog ports before).
- **Documents:** the OSC Standard (*Devices*, *I/O patch* by endpoint, *Channel colours*, *Timecode* and *Config changed* updated, `device` in the command kinds, the change log); the controller's spec `devices_controller_spec_2026-12-21.md` (the grouped picker, the Devices panel, colours, hotplug, the simulator's scenarios, a checklist); a note in the timecode spec.
- **Tests:** `test_mixer_devices` (23); in `test_osc_mixer_server`: `Devices` (7), `DevicesFromState`, `StateFromBeforeDevices`, `DevicesAndTimecode`, `DevicePortsInProcess` (3), `ChannelColors` (3), and the existing patch, timecode, config and snapshot tests moved to endpoints. The stress tool's tests (one new). Every test in `tools/` on Linux: 677, OK.
  - Mutants (`scripts/mutants/d1_server.json`, the device table and the server's device code): the full run caught 33 of 37. The four survivors were gaps in the tests (a device devd reports missing, forget clearing the timecode source, forget telling devd, the timecode options following the devices); the tests added for them catch all four.
- **Packages:** `fpgamixer-osc` installs `mixer_devices.py`, and its unit starts after `fpgamixer-devd`; both packages built on the VM.

**Next:** an image with D1, and the bench (§13.7).
