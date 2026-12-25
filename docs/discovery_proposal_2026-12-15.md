# Proposal: device discovery, a port pool and a 48 × 32 × 32 core (2026-12-15)

**State: D0, D1 and D2 DONE (2026-12-21/22); dynamics step C finished (Q8, image `dy1` on the board). D3 DECIDED (§15); its stage 1, the pool link's RTL, built and simulated.** All questions U1–U19 answered (the user, 2026-12-15).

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
| **D5** | **Many devices.** Several USB host devices at once (the 18i20 + the M2, one bridge and resampler each; *moved to D3 by PQ2, 2026-12-22*); the AVB engine and 8 + 8 streams (16 + 16 if the pool is 192 and the CPU allows), multi-device AVB once the switch is here; the computer at 16 in / 8 out. | Linux | D4's |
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
| ~~Q8~~ | The dynamics WIP is on `main` (unverified; three server tests failing until 2026-12-21), and D4 changes the router it touches. Finish dynamics step C first, or set it aside on its branch and build D3/D4 from the last verified state? | **D1 and D2 now** (software, no conflict). Decide before D3. **Decided (the user, 2026-12-22): finish dynamics step C first**, so that D3's bitstream and D4's router start from a verified core. |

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

### 13.11 The image and its bench

**The image:** `build/sd/d1-devices-20261221.wic.xz`, 109,470,976 bytes, MD5 `a2c27ff537529044a3bf847ee3edba55`, the same on both ends, `xz -t` OK. 15,143 tasks, all succeeded. Its `VERSION` reads `b576a0e-dirty`: built from that commit plus the D1 work, which was committed as `d69a86a` while the image built (the same files).

**What is in it:** `e3`'s boot files and kernel, unchanged (so `tc1`'s FPGA design and the AVB engine), plus D1: devd, the generic USB host bridge, and this branch's server. It is the first image with this branch's server: the server now runs without the dynamics pool (`POOLS[:router.pools]`), so the `e3` workaround (the released server) is gone.

**Checked inside the `.wic`:** both boot partitions hold the same files as `e3`'s (`BOOT.BIN`, `boot.scr`), and `/boot`'s kernel is the same. The 9 server and devd files match the repo byte for byte. `fpgamixer-devd` and `fpgamixer-osc` start at boot, the osc unit after devd; the bridge is the template `fpgamixer-usbhost-bridge@.service`, which devd starts per device. The image's own server, started from its files on the VM in simulation, answers with the `devices` capability, the three simulated devices and the `color` module.

**The bench** (the user; about 15 minutes). Use a **second SD card** and keep the current card untouched: going back is swapping the card. The new card starts blank, and the patch begins empty in any case (§5): store the mix from the app first if you want it. Flashing and rebooting pause the Mac's AVB audio; nothing else here does.

The board's endpoints, for the console: Computer (USB) inputs 1–8, outputs 9–16; Network (AVB) inputs 17–24, outputs 25–32; then the USB devices in the order devd lists them, each one's inputs, then its outputs. The app's source and destination pickers should already show them as a flat list of "Device · channel" until the grouped picker (the controller spec) is built. Channels in OSC paths count from 0.

1. **Flash, boot, forget the old card's SSH key**, with the M2 plugged in (full power-off after flashing):
   ```powershell
   ssh-keygen -R 10.0.0.2
   ```
2. **What devd sees** (read-only):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'cat /run/fpgamixer/devices.json; echo; sudo fpgamixer-health'
   ```
   Expect: Computer (USB), Network (AVB), and each interface by the name it gives itself, `connected`; the first to arrive has the ports. The health summary lists devd and one bridge per interface with ports. (Without `sudo` the health summary can't read the FPGA or the bridges' logs: "absent (PermissionError)", "no status line".)
3. **The M2 by name:** in the app, route a computer channel to an M2 output and hear it in the M2's headphones.
4. **Unplug the M2:** silent, the M2 shown `missing` (step 2's command), the routing kept. Plug it back: it plays again by itself.
5. **Any other class-compliant device at hand:** it appears by name with its channels, and plays.
6. **Both interfaces** (the 18i20 needs its class-compliant mode): the first plugged in has the 4 ports each way, the other shows its channels without ports ("no room"; for the 18i20, all but its first 4). Unplug the first: the second gets the ports and plays.
7. **Unplug the Mac's USB:** Computer (USB) shows `missing`. Plug it back.
8. **Names and colour across a reboot.** From the PC:
   ```powershell
   python tools\osc_console.py --host 10.0.0.2 --tcp-port 8000 --udp-port 8001
   ```
   then, with the M2's id from step 2 and one of its endpoints from the app (or `/mixer/get/system/config`):
   ```text
   /mixer/device/alias "<the M2's id>" Desk
   /mixer/device/label <endpoint> Kick
   /mixer/set/inputChannel/0/color 6
   ```
   Each is echoed, then `config/changed`. Reboot:
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo reboot'
   ```
   Expect afterwards: the alias, the label, input 1 blue, and the routing, all kept.

**Bench results so far (the user, 2026-12-21).** Flashed and booted. Step 2 passed: devd lists Computer (USB), Network (AVB), "Scarlett 18i20 USB" (20 in, 20 out, the class labels "Input 1"…, "Loop 1–2", "Digital 1–10") and "M2" (2 in, 2 out), all connected and supported. The 18i20 arrived first and has today's 4 ports each way (`short`), the M2 none (`none`), as PQ1 says. All services running, 0 restarts; one USB host bridge, for the 18i20's hub port. The M2's own steps wait for D3's pool, when both fit (the user's choice).

---

## 14. D2 plan: the board as AVDECC controller (2026-12-21, for the user's review)

**State: DECIDED (the user, 2026-12-21): DQ1 and DQ2 as recommended; DQ3: possibly a last-generation Intel Mac mini, if it supports AVB.** Nothing is built. Next: step 0 (§14.6).

**Already decided, not re-opened:** the board is its own controller (U3); D2 is software only, for today's one listener stream and one talker stream of 8 channels (§9); the board sets other devices to its media clock, and a talker that can't follow is shown as `mismatch` (U15); other controllers' connections are shown and not undone (§4.2); AVB devices get endpoints like USB devices (§5, D1), and `device/connect` / `device/disconnect` are the commands (§7.3). The bench's only AVB device is the Mac, now through the switch (U11).

**Goal:** "Network (AVB)" goes. In its place, every AVB device on the network, by its own name and channel names. Routing a channel to or from one connects the stream by itself, as plugging in does for USB.

### 14.1 What one stream each way means

The board has one listener sink (8 channels, link #2's 8 ports in, 13–20) and one talker source (8 channels, ports 13–20 out). That shapes everything in D2:

- **Hearing a device:** its talker stream is connected to the board's sink. Only one talker stream at a time, as only one USB interface fits in today's 4 ports.
- **Feeding a device:** its listener stream is connected to the board's talker. A talker stream is multicast, so any number of listeners can take it at once, but **they all hear the same 8 channels**: channel 3 of every connected listener is the board's AVB output 3 (question DQ1).
- **D5's 8 + 8 streams** lift both: a sink per talker heard and a talker per listener fed. The API is the same then; only the limits go.

### 14.2 The parts

```
 end0 ── avb_entityd (one process, one socket, as today)
           Entity      the board's own talker + listener (today's code, unchanged role)
           Controller  NEW: avdecc_controller.py: find, read, connect, clock
                 │ /run/fpgamixer/avb-devices.json     (what's on the network)
                 ▲ /run/fpgamixer/avb.sock             (connect / disconnect requests)
         fpgamixer-devd  AVB devices become devices; the board's sink and source are pool users
                 │ devices.json (as in D1)
         the server     endpoints, routing, device/connect|disconnect
```

- **The controller runs inside `avb_entityd`, not as its own service.** entityd ignores every frame the board itself sends (`PACKET_OUTGOING`), so a separate controller couldn't connect the board's own listener over the wire. In one process the controller hands that to the entity directly, and everything else goes over the network. It is still its own module, with no sockets or clock of its own, like `avdecc_entity.Entity` (`handle(src, pdu, now)`, `tick(now)`, `send`), so it's tested without a network.
- **devd stays the one place that gives ports** (D1, §13.2). The AVB ports belong to the board's *streams*: the sink has 13–20 in, the source 13–20 out. A device's endpoints get the ports of the board stream they're connected to. In D3, devd gives each of the board's 8 + 8 streams a block of the 192-port pool the same way.
- **The server** changes little: a new device state and the two commands.

### 14.3 The controller

- **Find (ADP):** an `ENTITY_DISCOVER` at start, then the announcements. An entity that departs, or isn't heard within its `valid_time`, is gone. The board's own entity is left out of the list. A changed `available_index` (it restarted) or a new model id means it's read again.
- **Read (AEM, read-only):**
  - The entity's name (its `entity_name`, the name its owner gave it; else its model name; else "AVB device" and the end of its id).
  - Its stream outputs and inputs: names, current format, supported formats.
  - Per channel, the names of its audio clusters through its audio maps. Where there are none: "Out 1"…, "In 1"….
  - Its clock domain and clock sources.
  - One command at a time per entity, with the standard timeouts and one retry. An entity that doesn't answer is listed by id with "not readable". Unsolicited notifications are registered for where the entity offers them, so a rename on the device shows; otherwise it's re-read when it restarts.
- **Connections (ACMP):** ACMP responses go to a multicast address, so the controller sees every connection any controller makes. At start it asks each listener stream for its state (`GET_RX_STATE`), which shows what's connected to the board's talker. The board's own listener it knows from the entity.
- **Connect / disconnect:** `CONNECT_RX` / `DISCONNECT_RX` to the listener, as Hive or macOS do. For the board's own sink, through the entity in-process.
  - **Formats:** the board's listener takes the talker's format if it is one of ours (AAF, 48 kHz, up to 8 channels, `avb_net.AAF_FORMATS`); entityd already changes its format on request. A remote listener is set to the board's talker format if it lists it; else its streams show the reason "format" and can't be connected.
  - **The board's talker never changes format and never pauses** in D2 (the Mac's stream stopping, §14.8).
- **Clock (U15):** when a device's listener is connected to the board's talker, and it has a clock source "input stream" for that stream, the controller sets its clock domain to it (`SET_CLOCK_SOURCE`), after reading the current one (`GET_CLOCK_SOURCE`: no set if it's already the board). When the board hears a talker, it also connects that device's listener to the board's talker if it has a free one, so it can follow. A talker that still can't follow is `mismatch`.
- **Report:** `/run/fpgamixer/avb-devices.json`: per entity its id, name, streams (direction, index, name, channel names, format, connectable or the reason), connections (to the board's sink or source, or to someone else), and clock (`board`, `own`, `mismatch`). It's rewritten when something changes.

### 14.4 devd and the server

- **devd** reads `avb-devices.json` and lists each AVB device:
  - `kind` `avb`, id `avb:<entity id>`.
  - `inputs` (its talker channels, which are the mixer's sources) and `outputs` (its listener channels), each with its `stream` index.
  - Ports where the stream is connected to the board.
  - `room`: `ok`, or `none` while the board's sink is taken by another talker.
  - A new `state`, **`available`**: on the network, nothing connected to the board (§7.1 had it).
  - "Network (AVB)" isn't listed any more. On a card that has it in its state it becomes `missing` and can be forgotten; a new image's card starts without it.
- **Automatic connects** (like USB's "gets ports when free"): the server tells devd which devices are in use (D1's `in-use`), now with the streams for AVB devices. Then:
  - When a routed channel's stream isn't connected and can be, devd asks the controller to connect it.
  - For the board's sink, that follows DQ2.
  - A remote listener connected to another talker is **not** taken automatically: its channels show "busy", and `device/connect` takes it (the user asked for exactly that).
  - devd never disconnects a stream by itself, except to hand the board's sink over under DQ2.
- **The server:**
  - The `devices` block gains `available`, per device `streams` (`index`, `direction`, `name`, `connected`, `reason`), and `clock` as in §7.1.
  - `device/connect "<id>" <stream>` and `device/disconnect "<id>" <stream>` go to devd and on to the controller. Echoed, `config/changed` when the state changes, refused with a reason (no such stream, format, the sink busy under DQ2, the device not available).
  - The output rule (DQ1).
  - Nothing else changes: endpoints are numbered and kept exactly as for USB devices, so a snapshot recalls "MacBook Pro · Out 3" whatever stream it lands on.
- **The simulator** gets AVB devices to plug (`sim/plug`): an interface with a talker and a listener (follows the board's clock), a talker-only stage box (`mismatch`), a listener-only speaker, and a device that only takes another format. The app can be built against them, as for D1.

### 14.5 Documents

The OSC Standard (*Devices*: `available`, `streams`, `clock`, `device/connect|disconnect`, the shared outputs of DQ1); the controller spec (`devices_controller_spec_2026-12-21.md`: AVB devices in the picker, connect / disconnect in the Devices panel, "busy", "format", `mismatch`, the simulator's AVB scenarios); the facts database; progress here.

### 14.6 The stages

0. **Step 0 (the user, one command, read-only):** the Mac's entity model, every descriptor's bytes, with a new `dump` command of `avdecc_probe.py` (copied to the board). Reading changes nothing on the Mac. As with D0's USB capture, it's the test fixture for a real device. The Mac's entity id contains its network address, so it's replaced before going into the public repo.
1. **The controller** (`avdecc_controller.py`) and entityd hosting it; the report and the socket. Tests:
   - Unit tests from PDUs, and against the Mac's dump.
   - On the VM: the board's entityd and one or two made-up entities (our own entity code with other models: two streams, cluster names, a clock source) over a virtual cable, as the engine's tests do. They cover discovery and departure, reading, connect and disconnect both ways, another controller's connections, formats, and the clock.
2. **devd's AVB devices**, the board's streams as pool users, `in-use` with streams, the automatic connects. Tests as D1's.
3. **The server**, the simulator, the documents. Tests, then mutants (`mutate_py`) for all of D2's Python.
4. **An image** with D2, checked inside as before. Then the bench.

### 14.7 The bench (the user, about 15 minutes, the Mac only)

Nothing can be listened to on the board's side today (nothing on the 18i20's outputs, the M2 no room), so the board's side is checked on the app's meters and the Mac's on its own meters (Audio MIDI Setup or a DAW).

1. **The Mac appears**, with its channels, as **"StudioRunner AVB"**: that is the name macOS gives its side of the pairing (§14.10). Rename it with `device/alias`. "Network (AVB)" is gone. A freshly flashed card starts with a blank state, so it never appears. On a card that kept its state, the server would show it as a disconnected device, and channels routed to it would be silent until routed to "StudioRunner AVB"'s channels (the server can't know it's the same audio); then forget it. *Then* restart the Mac, and check the device comes back as the same device, not a new one (§14.10, the id).
2. **Mac → mixer:** route a Mac channel to an input; the board connects the Mac's talker by itself if it isn't already; the Mac plays, and the meter moves.
3. **Mixer → Mac:** route an output channel to a Mac channel; the Mac's meter moves.
4. **Disconnect the Mac's talker** (`device/disconnect` from the console): the routing stays and goes silent, and the Mac shows `available`. Route it again: it reconnects. macOS made this connection itself and may make it again at once; either is fine, and which one happens is recorded.
5. **Coexisting:** the connections the board made show in the Mac's Network Device Browser; one the Mac changes there shows in the mixer, and the board doesn't undo it.
6. **Clock:** the Mac shows `clock: board`.
7. **Reboot the board:** the routing returns, and the board reconnects what's routed. After a reboot the Mac may stop sending (§14.8). The cure found so far: unplug the Mac's network cable briefly.

Multi-device AVB (two talkers fighting for the sink, a listener connected elsewhere, several listeners sharing the talker) is tested on the VM. On the bench too, if the Mac mini supports AVB (DQ3): it does if Audio MIDI Setup has *Window → Show Network Device Browser* and the board appears in it. Then steps 2–5 are repeated with both Macs: two talkers for the one sink (DQ2's hand-over), and both Macs as listeners on the board's talker (DQ1's sharing).

### 14.8 Risks

- **The Mac's stream stopping:** the Mac has stopped sending after the board's talker paused and came back (`avb_engine_proposal_2026-12-21.md` §14), cured only by unplugging its cable. D2 never stops the board's talker. The bench doesn't disconnect the Mac's *listener*: when our stream comes back to it, the same thing may happen.
- **Two controllers at once:** the Mac (Network Device Browser) and the board may both connect the board's streams. The board never undoes the Mac's connections and doesn't retry a connect the Mac reverses, so they can't fight in a loop. One exception is DQ2's hand-over of the board's own sink.
- **entityd carries the Mac's audio today,** and D2 grows it. The controller is a separate module with its own tests, the entity's code doesn't change, and the existing two-engine tests still run.

### 14.9 Questions for the user

| # | Question | My recommendation |
|---|---|---|
| ~~DQ1~~ | With one talker stream, every connected listener hears the same 8 channels. How are AVB outputs routed? | **To the device's own channels** ("MacBook Pro · In 3"), the same as USB. Channel 3 of every connected listener is one output, so routing an output channel to "X · In 3" **moves** it from whichever output channel had "MacBook Pro · In 3" (the standard's existing rule, by port), and both hear it; the config marks the listeners that share. In D5 each listener gets its own stream and the sharing goes, with no change to the API. *The other way:* the destinations are the board's own "AVB out 1–8", and listeners are connected to the whole stream in the Devices panel. Simpler now, but the app changes again in D5. **Decided as recommended.** |
| DQ2 | The board's one sink is taken by a talker (connected by the board or the Mac), and no channel of it is routed. The user routes a channel of another talker. | **Hand the sink over**: disconnect the first, connect the second. Nothing routed is lost, and the user just asked for it. The first shows `available`. *The other way:* "no room" until the user disconnects the first by hand, the D1 rule for USB. Strict, but routing then doesn't work by itself. **Decided as recommended.** |
| ~~DQ3~~ | Is there any AVB device besides the Mac you could put on the switch for the bench? | If not, the Mac only: multi-device AVB is tested on the VM with made-up entities, and on the bench in D5. **The user: a last-generation Intel Mac mini, if it supports AVB; they'll set it up if so.** |

### 14.10 Progress

**Step 0's tool, 2026-12-21:** `avdecc_probe.py dump [ENTITY_ID ...] [-o FILE]`. For each entity that answers (or those named), it reads every descriptor its current configuration lists, and follows from them: the audio unit's ports, the stream ports' clusters and maps, the locale's strings and the clock domain's clock sources. It then asks for the stream formats and info, the clock source, the sampling rate, the AVB info and the dynamic audio maps (AEM), and for each stream's connection state (ACMP `GET_RX_STATE` / `GET_TX_STATE`). Everything goes out raw, as JSON. Only reads; an unanswered request is retried once, recorded, and the dump goes on; an `IN_PROGRESS` reply is followed to the final one. The board's own entity isn't in it: the board doesn't hear its own frames.

Tests: `test_avdecc_probe` (6), against our own entity through a stand-in socket: every descriptor byte for byte, unanswered requests, `IN_PROGRESS`, a clock source only the clock domain names, nothing sent but reads, nobody there. Mutants (`scripts/mutants/d2_probe.json`): 8 of 8 caught (one only after the clock-domain test was added). The AVDECC and entity tests pass on Linux.

**Step 0 run (the user, 2026-12-21).** One entity answered, the Mac (the MacBook Pro the bench always uses, on its Thunderbolt Ethernet adapter): 24 descriptors, 10 state commands and 2 stream states, every request answered. The Mac mini wasn't connected; it's for the D2 bench (DQ3), not needed for step 0. The raw dump is in `build/d2/` (not in git); the fixture is `tools/testdata/avb_mac_2026-12-21.json`, made by `scripts/fake_avb_ids.py`, which replaces the Mac's ids, its network address, its clock identity and the switch's grandmaster id, and checks none is left. The board's own address stays: it's in the repo's tests already. What the Mac reports, and what it changes in this plan:

- **It's not "the Mac", it's macOS's side of its pairing with the board.** `entity_name` "StudioRunner AVB", model string "Mac14,5:ALM:StudioRunner AVB", and as its serial number the board's own network address. The device would be listed as "StudioRunner AVB". The generic answer is the user's alias (D1's `device/alias`), not a rule for Macs (U10). Bench step 1 says so.
- **Its entity id isn't derived from the Mac's address.** If macOS makes a new one when the pairing is redone or the Mac restarts, the server sees a new device, and the routing stays with the old, missing one. Checked at bench step 1. If it changes, a returning device could be recognised by its model id and name, which is generic. That is decided only if the bench shows it's needed.
- **Channel names:** one 8-channel cluster per stream, with no object name. Its localized name joins the channel names with "+" and is cut off at 64 bytes ("AVB out 1+AVB out 2+…+AVB "). **Rule:** a cluster with one channel gives its name to that channel. A cluster with several gives them to its channels only if its name splits on "+" into exactly that many names. Otherwise the channels are "Out 1"… and "In 1"…. For the Mac: "Out 1–8" and "In 1–8".
- **Formats:** one each way, AAF S32_BE, 8 channels, 48 kHz, the same as the board's: no format setting for the Mac.
- **Clock:** its only clock source is its stream input. **The Mac always follows the board's stream**, so it's `clock: board` with no `SET_CLOCK_SOURCE`. That also explains the Mac stopping when the board's stream pauses: it loses its media clock.
- **Connections:** both of its streams are connected to the board (one connection each), made by macOS. Its ADP doesn't advertise a controller.
- **Not used by the controller:** 2 memory objects (the entity's pictures), 3 controls, and one descriptor of type 0x0027, a 1722.1-2021 type. `GET_AUDIO_MAP` is NOT_IMPLEMENTED: the maps are static.

**Stage 1, the controller, 2026-12-21 (built and tested; not on the board yet).**

- **`tools/avdecc_controller.py`**, no sockets or clock, as planned (§14.3): ADP find and expiry, AEM reads (one command at a time per entity, 250 ms, one retry, `IN_PROGRESS` restarts the timer), ACMP state learned from everyone's multicast responses plus `GET_RX_STATE` after reading and every 30 s, `connect()` / `disconnect()`, the clock rules and the report.
- **`avb_entityd.Host`** joins the entity and the controller: a frame received goes to both; a frame either sends goes to the wire and, if it is multicast or to the board's own address, to the other too (through a queue, cut at 1000 frames, so two parts can't loop forever). Frames to the board's own address don't go on the wire. A fault in the controller is logged and goes no further: it can't stop the entity and the Mac's audio. The Entity's code is unchanged.
- **entityd** writes `/run/fpgamixer/avb-devices.json` (atomically, 0.2 s after a change, so several changes are one write) and reads `/run/fpgamixer/avb.sock` (datagrams, mode 0660): `connect <id> out|in <stream> [take]`, `disconnect <id> out|in <stream>`. No replies; the result shows in the report and the journal.
- **Changes from the plan:**
  - The board's own entity is **read like any other**, through the loopback, and kept out of the report. The formats its listener takes and its talker's format come from that, not from a second copy of the config.
  - Before setting a listener's format, its stream descriptor is **read again**: another controller may have changed it since.
  - `clock` is `board`, `own` (not fed, or doesn't follow) or `mismatch` (the board hears it and it doesn't follow the board).
  - A cluster name that fills its whole 64-byte field is never split on "+": it may be cut off. The Mac's is exactly 64 bytes and splits into 8 by chance ("…+AVB in 7+A"), so the count check alone would have named its last channel "A".
- **What it sends without being asked:** `ENTITY_DISCOVER`, `READ_DESCRIPTOR`, `GET_CLOCK_SOURCE`, `REGISTER_UNSOLICITED_NOTIFICATION` and `GET_RX_STATE`. Nothing that changes a device (a test checks it).
- **Tests:** `test_avdecc_controller` (32): a made-up network with the board (the real Entity, controller and Host), remotes running our own entity code, the Mac's fixture served byte for byte, and another controller.
  - Names, labels, departure, expiry and restarts, an entity that doesn't answer, `IN_PROGRESS`, answers for another controller.
  - Connecting both ways, the sink handed over, busy and `take`, formats set or refused, the clock set and the heard device fed, an ACMP timeout.
  - The Host's loopback, a controller fault, the socket's commands, the report file, and the Daemon's own housekeeping.

  `test_avdecc_cable` (1, Linux): the board and a remote over a veth pair with entityd's real raw sockets and filter, in a private network (`unshare -Urn`). The board's socket never receives the board's own frames, so its entity is reached only through the loopback; discovery and both connects work. All 714 tools tests pass on Linux.
- **Mutants** (`scripts/mutants/d2_controller.json`): 27 of 27 caught. Three survived the first run (the `IN_PROGRESS` wait, answers meant for another controller, the `take` word) and got tests; the socket's permissions are checked on Linux only.
- **Found by the tests:** `write_report`'s default path was fixed when the module loaded; the report's timer read the wall clock while everything else used the frame's time.

**Stage 2, devd's AVB devices, 2026-12-21 (built and tested; not on the board yet).**

- **Listing:** devd reads the controller's report (`avb-devices.json`) on every look, and at once when entityd says `avb` on `devd.sock` after writing it.
  - Each entity is a device, `kind` `avb`, id `avb:<entity id>`. It is `connected` while one of its streams is connected to the board, else `available`.
  - Its talker streams' channels are its `inputs`, its listener streams' its `outputs`, each with its `stream`.
  - Ports: the board sink's 13–20 for the talker the board hears; the board source's 13–20 for every listener of the board's talker (shared, DQ1); none otherwise.
  - `room` is `none` while another talker has the sink, and the device has a talker and nothing connected.
  - `clock` is the controller's. A per-device `streams` list gives each stream's `direction` (`input` / `output`, the mixer's side), `index`, `name`, `connected` (`board`, `other` or null) and `reason`.
  - An entity that doesn't answer is listed as not supported, with a reason.
- **The pool:** "Network (AVB)" isn't a device any more. Its pool user stays, under the same id `network`, and holds the board's two streams' ports. Devices reach them only through a connection. A card's saved blocks still fit.
- **`in-use`** tokens may name a stream: `<id>@input:<k>` / `<id>@output:<k>`. A stream token also marks its device as in use.
- **The automatic connects** (§14.4), at every look:
  - A routed talker stream gets the board's sink if it's free, or if none of the current talker's streams are routed (DQ2). One talker per look: of two routed talkers, the first keeps it.
  - A routed listener stream gets the board's talker unless another talker has it ("busy": only `connect … take` takes it).
  - Never a stream with a `reason`. Nothing is disconnected, except by the controller for a DQ2 hand-over.
  - A request that didn't happen is asked again after 10 s, not at every look.
- **Commands from the server** (for stage 3's `device/connect | disconnect`): `connect <id> input|output <k> [take]`, `disconnect <id> input|output <k>`.
  - devd checks them first: the device is there and read, the stream exists, its format fits, and the sink isn't in use by a routed talker unless `take`. A disconnect must be of a stream connected to the board.
  - devd passes them to the controller in the controller's terms (the device's `out` / `in`).
- **Not changed yet (stage 3):** the server and its simulator still have "Network (AVB)", and the server sends `in-use` with device ids only. With stage 2 alone on a board, AVB devices are listed and nothing is connected automatically.
- **Tests:** `test_devd_avb` (21). devd runs against the real controller on the made-up network of `test_avdecc_controller`, its requests passed on as entityd does.
  - The Mac's dump as macOS connected it: "StudioRunner AVB", ports 13–20 both ways, `clock: board`, nothing asked even when routed.
  - Available until connected, no room, shared listeners, an entity that doesn't answer, no controller.
  - Each automatic rule, including DQ2 both ways, one talker at a time, busy, format, the retry, and the clock and feed after an automatic connect.
  - The commands and their refusals.

  test_devd's tests changed for the network device. All 736 tools tests pass on Linux.
- **Mutants** (`scripts/mutants/d2_devd.json`): 18 of 18 caught; the poke to devd is checked on Linux only. Two more were dropped as equivalent:
  - A check that a device was read before connecting: a device being read has no streams. The check is gone.
  - "Already connected": the DQ2 and busy rules skip that stream anyway. The check stays, for the reader.

**Stage 3, the server, the simulator and the documents, 2026-12-21 (built and tested; not on the board yet).**

- **The device table** (`mixer_devices.DeviceTable`):
  - The state `available`.
  - Per AVB device, `streams` as devd lists them (`connected` is `"board"`, `"other"` or null, more than §7.1's true/false).
  - `sharesOutputsWith` while the board feeds two or more listeners (DQ1).
  - `in-use` now names the AVB streams with routed channels (`<id>@input:<k>`), which is what lets devd connect them.
- **`device/connect "<id>" "input"|"output" <stream> ["take"]` and `device/disconnect`:**
  - The server checks them, with the reason: the device is AVB and present, the stream exists, it's not connected already, and its `reason`.
  - DQ2: the board's input is refused while the talker it hears has routed channels. A listener connected to another device is refused too. `take` overrides both.
  - Then the command is echoed and goes to devd; the `config/changed` follows devd's next report.
- **The move rule by port (DQ1):** two destinations are one output if they're the same endpoint, or two active endpoints on the same port now, as for a `set` and a recall alike. Inactive endpoints are their own outputs.
  - When ports change under the patch (a second listener connected later), the full push gives each port to the lower channel only; the other stays routed and silent. Without this, two channels would write one port in the hardware patch.
- **The simulator** runs devd's own AVB code (`devd.Devd`: the listing, the automatic connects, the command checks) on `mixer_devices.SimAvb`, a made-up controller:
  - `sim:mac` (connected both ways, as macOS connects the Mac; plugged by default, in the old network device's place, so endpoint numbers and ports are as before);
  - `sim:avb-interface` (follows the board's clock);
  - `sim:avb-stagebox` (`mismatch` when heard);
  - `sim:avb-speaker`;
  - `sim:avb-busy` (fed by another device);
  - `sim:avb-24bit` (`reason` `format`).
- **Tests:**
  - `test_mixer_devices`: 13 new (the simulator's AVB devices and the table's AVB parts).
  - `test_osc_mixer_server`:
    - `AvbDevices` (7): routing connects, DQ2 both ways, connect and disconnect with echoes on two controllers, every refusal, the move rule by port, a recall.
    - `DevicePortsInProcess`: the one-channel-per-port push.
  - Existing tests: "Network (AVB)" became `sim:mac` (same endpoint numbers and ports, new labels).
  - All 755 tools tests pass on Linux.
- **Mutants** (`scripts/mutants/d2_server.json`): 23 of 23 caught. Four survived the first run and got tests: the simulator's busy check, endpoints without a port, the recall by port, the full push.
- **Documents:**
  - The OSC Standard: *Devices* (`avb` devices, `available`, `streams`, `sharesOutputsWith`, `own` / `mismatch`, the two commands), *I/O patch* (one output, several endpoints), and the change log.
  - The controller spec: §5a, the simulator's AVB devices with scenarios 6–9, the checklist.
  - The facts database: discovery and colours brought up to date.
- **On the board's state:** "Network (AVB)" becomes a missing device, and channels routed to it go silent until routed to the AVB device again (bench step 1 says so).

**Next:** stage 4, the image with D2 and the bench (§14.7, §14.11).

### 14.11 The image and its bench

**The image:** `build/sd/d2-avb-20261222.wic.xz`, 109,469,444 bytes, MD5 `ecfa2f31c1c5d9039e7a43b9175d67ad`, the same on both ends, `xz -t` OK. 15,143 tasks, all succeeded.

**A first build was replaced before anyone flashed it** (MD5 `75c1fe02…`). While I was writing the bench steps, I found that devd reconnected a routed stream within a second of the user's `device/disconnect`. That went against §14.7 step 4: the routing stays and goes silent. Fix: a user's disconnect holds the stream (`Devd.held`) until a `connect`, or until its channels are unrouted and routed again. Two new tests in `test_devd_avb` and three new mutants in `d2_devd.json`, all caught. All 759 tools tests pass on Linux. Only devd's package was rebuilt. Its `VERSION` reads `d69a86a-dirty +untracked`: D1's commit plus all of D2, uncommitted when it was built.

**What is in it:** d1's boot files and kernel, unchanged (so tc1's FPGA design and the AVB engine), plus D2: the controller in `avb_entityd`, devd's AVB devices, and the server's.

**Checked inside the `.wic`:**
- The partition table is d1's but for the root partition's size.
- Both boot partitions hold the same files as d1's (`boot.bin`, `boot.scr`; the second is empty in both).
- `/boot`'s kernel is the same.
- The 10 AVDECC, devd and server files match the repo byte for byte, and they import.
- `fpgamixer-avb-entity`, `fpgamixer-devd` and `fpgamixer-osc` start at boot.
- The image's own server, run from its files on the VM in simulation:
  - lists `sim:mac` connected both ways with `clock: board`;
  - plugging `sim:avb-speaker` and `device/connect` give the echo and `config/changed`;
  - both devices then list each other in `sharesOutputsWith`;
  - no errors in its log.

**The bench** (the user; about 15 minutes, the Mac only, §14.7).
- **Keep d1's card as the fallback** and flash another one: tc1's, if there are only two cards. d1 replaces it as the fallback.
- The new card starts blank: the patch begins empty, and no "Network (AVB)" appears. Store the mix from the app first if you want it.
- Flashing and rebooting pause the Mac's AVB audio. Step 6 stops the board hearing the Mac, but the Mac keeps hearing the board: the board's talker never pauses.
- Start the Mac's AVB audio before booting the board, as usual.
- The Mac's channels are new endpoints, after the computer's and the USB devices'. The app's flat pickers list them as "StudioRunner AVB · Out 1"… and "… · In 1"…. Channels in OSC paths count from 0.

1. **Flash, boot, forget the old card's SSH key** (full power-off after flashing):
   ```powershell
   ssh-keygen -R 10.0.0.2
   ```
2. **What the controller and devd see** (read-only):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'cat /run/fpgamixer/avb-devices.json; echo; cat /run/fpgamixer/devices.json; echo; sudo fpgamixer-health'
   ```
   Expect:
   - In `avb-devices.json`, one device "StudioRunner AVB", `state` `ready`, its `out` and `in` streams `connected` `board`, `clock` `board`; `board.sink` is it.
   - In `devices.json`, `avb:<its id>` `connected`, its inputs and outputs on ports 13–20, and no "network" device.
   - The health summary as for d1, with 0 restarts.
   - If macOS hasn't connected the board yet, the Mac shows `available` (no ports): note it and go on.
3. **The controller's own log** (read-only):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo journalctl -b -u fpgamixer-avb-entity --no-pager | grep -e avdecc-ctl -e fault'
   ```
   Expect "found …", then "… read: 'StudioRunner AVB', 1 talker / 1 listener stream(s)", and no "controller fault".
4. **§14.7 step 1, the name and the alias.** From the PC:
   ```powershell
   python tools\osc_console.py --host 10.0.0.2 --tcp-port 8000 --udp-port 8001
   ```
   then, with the Mac's id from step 2:
   ```text
   /mixer/device/alias "avb:<the Mac's id>" "MacBook Pro"
   ```
   It's echoed, then `config/changed`. Restarting the Mac comes last (step 8).
5. **§14.7 steps 2–3:** in the app, route "MacBook Pro · Out 1" to an input channel, and an output channel to "MacBook Pro · In 1". Play on the Mac: the input meter moves. Send a tone or the input back: the Mac's meter moves.
6. **§14.7 step 4, a disconnect** (the board stops hearing the Mac; the Mac keeps hearing the board). In the console:
   ```text
   /mixer/device/disconnect "avb:<the Mac's id>" input 0
   ```
   Expect the echo, then `config/changed`, and the input meter stops, the routing kept, the Mac's inputs inactive. The board doesn't connect it again by itself (unless macOS does; write down which happens). Wait 15 s to be sure, then reconnect:
   ```text
   /mixer/device/connect "avb:<the Mac's id>" input 0
   ```
7. **§14.7 steps 5–6:** in the Mac's Network Device Browser, the board's connections show as before. Step 2's command shows `clock` `board` for the Mac.
8. **Restart the Mac** (§14.7 step 1's check), then run step 2's command again. Is it the same `avb:` id? If the id is new, the routing stays with the old one, now `missing`. Write down which happens.
9. **Reboot the board** (§14.7 step 7):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo reboot'
   ```
   The alias and the routing come back, and the board reconnects what's routed. If the Mac stops sending, unplug its network cable briefly.

**Bench results (2026-12-22):**

- **Flashing:** the first boots stopped in U-Boot. It printed "Sdhci card detect state not stable", then "probe failed", so Linux never started and nothing answered on 10.0.0.2. The first-stage loader had read the same card fine. Reseating the card fixed it. If the board is silent after a flash, check the serial console (COM4) for this line first.
- **Step 2:**
  - The Mac is listed as "StudioRunner AVB", `ready`, with `Out 1–8` / `In 1–8`. Both streams are `connected` `board`, `clock` `board`, and the board's sink is the Mac.
  - devd gives it ports 13–20 both ways. There's no "network" device.
  - All services have 0 restarts; the AVB engine runs at 48 kHz both ways; the media clock is locked.
  - **One fault:** the Mac's listener showed `reason` `"format"` while it was listening to the board.
    - **Cause:** the board's talker starts at the config's first format, `S24_3BE`, AEM `0205031802006000`. macOS sets it to the 32-bit form `0205021802006000` (SET_STREAM_FORMAT), the only one its listener takes. The controller had read the board's descriptor before that, and nothing told it of the change.
    - **Fix:** the entity now sends a SET_STREAM_FORMAT notification to the other registered controllers. The controller applies such notifications, and after registering asks each stream's format again (GET_STREAM_FORMAT), in case it changed during the read.
    - Three tests (`FormatChanges`); four mutants added to `d2_controller.json`, all caught by hand; all 762 tools tests pass on Linux.
    - **Effect on this image:** the stream is shown `format`, and `device/connect` of the Mac's listener would be refused. Nothing that is connected is touched. Steps 3–9 don't depend on it. The fix is in the next image.
- **Step 3:** passed. The controller found the board's own entity and the Mac and read both (1 talker / 1 listener each); no faults. (The command first given had a `grep -E "a|b"`: Windows PowerShell drops the inner quotes, and the board ran `fault` as a command. It's now `grep -e a -e b`.)
- **Step 4:** passed. The echo came back as sent, then `config/changed`.
- **Step 5:** passed. With MacBook Pro · Out 1 on input 1 and an output on MacBook Pro · In 1, the app's meter and the Mac's both showed the audio.
- **Step 6: the board can disconnect the Mac's talker but can't connect it again.**
  - `device/disconnect … input 0` worked (echo, `config/changed`, silence). The routing stayed and the board didn't reconnect by itself.
  - Then `device/connect` was echoed, but no `config/changed` followed.
  - The journal shows every attempt, the command's and devd's retries every 10 s, ending in `CONNECT_RX_RESPONSE status 16`. That is **CONTROLLER_NOT_AUTHORIZED**, from the Mac's talker (its CONNECT_TX_RESPONSE, passed on by the board's listener). macOS's talker takes connections only from macOS's own controller (`5ce91e…`, which registers with the board).
  - So for the Mac:
    - the board's automatic connect never worked for its talker; macOS had connected it itself;
    - a DQ2 hand-over away from the Mac can only be undone in the Mac's Network Device Browser.
  - **Fix (the user's choice: mark it):** a stream whose connect gets ACMP 16 gets the reason `"own controller"`, so devd stops retrying and `device/connect` is refused, even with `take`.
    - The reason isn't shown while the stream is connected, and it clears when the device restarts or is read again.
    - It's generic: any device that answers 16, not only macOS.
    - Five tests (`OwnControllerOnly`, and devd's one try); four mutants added to `d2_controller.json`, all caught by hand. All 767 tools tests pass on Linux.
    - The OSC Standard and the controller spec list the reason; the spec says to warn before disconnecting a Mac's stream.
    - In the next image.
  - To restore it on the Mac: Audio MIDI Setup, Network Device Browser, untick the board and tick it again. That brought the AVB connections back (both ways, 32-bit), but see the next point.
- **macOS's entity id isn't stable (answers §14.7 step 8).**
  - The re-tick made macOS depart as `…0132` and come back as `…0133`, the same name and MAC. It was `…00ae` on the dump's day.
  - macOS seems to count up its entity id each time the board is enabled.
  - Today's devices are keyed by entity id, so the app showed the routed input "disconnected": the old device was missing, and the new one was another device with new endpoints.
  - **Fix (the user's choice: by MAC and model):**
    - The controller's report gives each device's `mac` and `model_id`. devd remembers each `<mac>/<model id>` with the id it was first known by, in its state file, and lists a returning entity under that id. It translates back to the entity's own id only in commands to the controller.
    - The server, the endpoints and the routing see the same device. `forget` ends it: back again, it is new.
    - Two entities with one MAC and model at once: the original keeps the id, the other is new.
    - A sink still bound to the departed entity is the returning device's own, so it doesn't count as "in use" (DQ2).
    - Five tests (`test_devd_avb.ComingBack`); eight mutants added to `d2_devd.json`, all caught by hand (one after the two-at-once test was made to check both orders). All 772 tools tests pass on Linux.
    - The OSC Standard's `id` row and the controller spec say so.
    - In the next image. *Replaced by the MAC alone after d2b's bench (§14.12): macOS changes its model id too.*

### 14.12 The second image (d2b) and its bench

**The image:** `build/sd/d2b-avb-20261222.wic.xz`, 109,465,600 bytes, MD5 `e5b177e62876d2bae2aa7a30f9d54e4f`, the same on both ends, `xz -t` OK. 15,143 tasks, all succeeded.

**What is in it:** d2's image, plus the three fixes from §14.11's bench: format notifications, the `"own controller"` reason, and AVB devices recognised by MAC and model.

**Checked inside:**
- Same as d2's: the boot partitions' files, the kernel and all of `/etc`; the root file system is clean.
- Exactly the four fixed files differ (`avdecc_controller.py`, `avdecc_entity.py`, `avdecc_pdu.py`, `devd.py`), plus `VERSION` (`26567bd-dirty`), and they match the repo.
- The image's own server, in simulation on the VM, lists `sim:mac` with both streams connected and no reason; no errors.

**The bench** (the user; about 10 minutes, the Mac only). Steps 1–5 of §14.11 passed, and these fixes don't change them, so this repeats only what the fixes touch.
- Flash it onto the card that is in the board (d2's): d1's card stays the fallback. Push the card in firmly; the first d2 boots failed on its seating.
- The card starts blank again, so the alias and the routing are gone.

1. **Flash, full power-off, boot, forget the old key:**
   ```powershell
   ssh-keygen -R 10.0.0.2
   ```
2. **The Mac's streams:**
   ```powershell
   ssh -t amd-edf@10.0.0.2 'cat /run/fpgamixer/avb-devices.json'
   ```
   Expect the Mac with `mac` and `model_id`, both streams `connected` `board`, both `reason` `null` (the format fix), and `clock` `board`.
3. **Alias, routing, audio** (§14.11 steps 4–5 again, to have something routed): the alias from the console, then input channel 1 from MacBook Pro · Out 1 and an output to MacBook Pro · In 1. Both meters move.
4. **Disconnect, then try to connect** (step 6 again). In the console:
   ```text
   /mixer/device/disconnect "<the Mac's id>" input 0
   /mixer/device/connect "<the Mac's id>" input 0
   ```
   - Expect, for each, the echo and then `config/changed`.
   - After the connect, step 2's command shows the Mac's `out` stream with `reason` `"own controller"`.
   - The journal shows a single status 16, with no retries:
     ```powershell
     ssh -t amd-edf@10.0.0.2 'sudo journalctl -b -u fpgamixer-avb-entity -u fpgamixer-devd --no-pager -n 20'
     ```
5. **Restore it on the Mac:** Audio MIDI Setup, Network Device Browser, untick the board and tick it again.
   - macOS comes back with a new entity id (step 2 shows it as `entity_id`).
   - **In the app nothing changes:** the same device, its alias, and input channel 1 plays again without being touched.
6. **Restart the Mac** (§14.7 step 8). Afterwards the same as step 5: the same device, and its routing plays.
7. **Reboot the board** (§14.7 step 7):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo reboot'
   ```
   The alias and the routing come back and play. If the Mac stops sending, unplug its network cable briefly.

**Bench results (2026-12-22):**

- **Steps 1–2:** passed. The Mac (`…0135`) has its `mac` and `model_id`, both streams are `connected` `board` with `reason` `null` (the format fix works), and its `clock` is `board`.
- **The recognition by MAC and model fails for macOS.**
  - The app listed "StudioRunner AVB" twice, one of them disconnected.
  - devd's state held two keys for the one MAC: `00:23:a4:0d:54:94/…0025` → `avb:…0134` and `/…0026` → `avb:…0135`. During this boot the Mac came up twice, as entity `…0134` (model `…0025`) and then `…0135` (model `…0026`).
  - **macOS counts up its entity model id with its entity id**, so only the MAC stays the same.
  - **Fix (the user's choice: the MAC alone):**
    - `avb_key` is the device's MAC, lower case.
    - devd's state keeps `{"<mac>": "<id>"}`; old `<mac>/<model>` keys are dropped on load, so a card with d2b's state makes the Mac new once.
    - The two-at-once rule now holds for one MAC: the original keeps the id.
    - **Why the MAC is safe:** AVB is wired-only. The random private addresses of phones and computers are Wi-Fi's; wired adapters keep their own MAC, and AVB itself names stations and streams by MAC (the Mac's stream id `0023a40d5494:0001` is its MAC).
    - **Limits:** another adapter on the same Mac is another device. A Linux host can be set to randomize a wired MAC (NetworkManager's cloned MAC), though not by default.
    - Three more tests: the bench's case (new entity id *and* model id), another MAC, old keys dropped. Three mutants added to `d2_devd.json`, all caught by hand. All 775 tools tests pass on Linux.
    - The OSC Standard and the controller spec are updated.
    - In the next image.

### 14.13 The third image (d2c) and the rest of the bench

**The image:** `build/sd/d2c-avb-20261222.wic.xz`, 109,465,860 bytes, MD5 `6ae33a082369830ce0b1f3d89f48858d`, the same on both ends, `xz -t` OK. 15,143 tasks, all succeeded.

**Checked inside, against d2b:** the boot partitions' files, the kernel and `/etc` are the same; the root file system is clean. Only `devd.py` differs, and it matches the repo; its `avb_key` gives the lower-case MAC. The image's own server, in simulation, lists `sim:mac` connected with no reason; no errors.

**The bench** (the user; §14.12's steps, from the alias on):
- Flash it onto the board's card, push it in firmly, full power-off, boot, `ssh-keygen -R 10.0.0.2`.
- The card starts blank, so §14.12's duplicate is gone with it.
- Then §14.12 steps 2–7: the streams, the alias and routing, disconnect and the "own controller" mark, the re-tick on the Mac, a Mac restart, a board reboot.

**Bench results (2026-12-22):**
- **Step 2:** passed. One Mac device (`…0137`), `mac` and `model_id` reported, both streams `connected` `board` with `reason` `null`, `clock` `board`. Its model id is `…0028` this time (`…0025`, `…0026` before), which confirms that only the MAC stays the same.
- **Audio after a disconnect:** the user tested the audio after a disconnect, and everything came back.
- **Mac restart:** passed. The Mac came back under a new entity id as the same device, with its alias and routing, and played.
- **Board reboot:** the alias and the routing came back. The Mac needed one untick and re-tick in its Network Device Browser before it played.
  - This is §14.8's known risk, not a D2 fault: a reboot stops the board's talker, and macOS doesn't recover on its own. It did the same before D2.
  - The board can't do the re-tick for it: macOS lets only its own controller connect its talker (ACMP 16, §14.11).
  - After the re-tick, nothing had to be redone in the app, which is what the MAC-only fix is for.
- **The D2 bench is complete.** Not shown on the bench, covered by tests: the "own controller" reason after a refused connect. The user chose to skip it, as it means breaking the Mac's input on purpose.

---

## 15. D3 plan: the wide link and the 192-port pool (2026-12-22, for the user's review)

**State: DECIDED (the user, 2026-12-22): PQ1–PQ3 as recommended. Stage 1 DONE 2026-12-22 (§15.11), not committed.** Next: stage 2 (§15.7).

**Already decided, not re-opened:**
- A new wide DMA link replaces the three Audio Formatter links (U1, U7).
- A pool of **192 ports each way** (U19).
- D3 and D4 are **two bitstreams** (U17): D3 changes the link and the pool and leaves the mixing core at 20 × 20 × 20, so a fault points to the link, not the core.
- devd hands out the ports (§5, §13). Its D3 table, one segment of 192 ports for every kind of device, is already written (`tools/devd_pool.py`, `D3`).
- Dynamics step C was finished first (Q8). D3 starts from `dy1`, which is on the board.
- No device-specific code (U10).

**Goal:** every device the board can reach gets all its channels. With the pool, the 18i20 (20 + 20), the M2 (2 + 2), the computer (8 + 8) and the board's AVB stream (8 + 8) together use 38 ports of the 192 each way. Any of them can feed any of the core's 20 input channels, and any output channel can feed any of them.

**What you'll notice afterwards:** the M2 has room, so there is a way to listen. Nothing changes in the app or the OSC API: since D1 a channel's source and destination are endpoints (a device's channel), and the server works out the port. The core still has 20 inputs, 20 buses and 20 outputs until D4.

### 15.1 The shape

```
 Linux                                            PL
 usbhost bridge (one per device) ─┐
 usb bridge (the computer) ───────┼─ libpcmpool ─ /dev/fpgamixer-pool ─ rings in DDR ◄─DMA─► pcm_pool_link
 avb engine (the board's streams) ┘                (mmap; read() waits                          │ ports as a stream,
                                                    for the interrupt)                          │ 192 beats a frame
                                                                                     input patch │ ▲ output patch
                                                                                                 core 20 × 20 × 20
```

Today, three formatters, three ALSA cards, three status windows and the out-of-tree card driver carry 20 ports. After D3, one DMA engine, one memory area and one small driver carry 192 ports.

### 15.2 The PL: `pcm_pool_link`

One new front door (`src/rtl/pcm_pool_link.sv`). Like `pcm_link`, it knows AXI, its two clocks and nothing else: no devices, no patch, no core.

- **Two rings in DDR, one per direction.** A ring holds `R` frames. A frame is 256 slots of 4 bytes (1 KB), of which 192 are used. The 1 KB stride keeps every frame inside one 4 KB page, so a burst never crosses a page (an AXI rule). It also leaves room for 256 ports without a new layout. With R = 1024 frames (21 ms), each ring is 1 MB.
- **Samples:** one int32 per port, the 24-bit sample sign-extended, the same as the bridges' own format (ALSA's S24_LE) today. The bridges convert nothing new.
- **Into the core (Linux → PL):** on the frame strobe for frame `f`, the engine reads the 192 words of frame `f + 2` from the ring (a burst of 768 bytes) into an async FIFO. It then writes zeros back over that frame in the ring. So a bridge that is late gives **silence, never old audio**, the same rule as today's link (an underrun is zeros). Every bridge is handled separately: one late bridge silences only its own ports.
- **Out of the core (PL → Linux):** each frame's 192 output ports go through an async FIFO and are written to the ring at frame `f`.
- **The frame counter:** a 32-bit count of frames, the ring's clock. Each frame `f` lives at slot `f mod R`. Linux reads it to know where the PL is. An interrupt every `K` frames (a register, 48 = 1 ms to start) wakes the bridges.
- **Towards the core: a stream of ports.** The ports are delivered in the PCM **stream** contract that the core already uses inside: one beat per port, `s_ch` = the port number, 192 beats a frame. They fit in the 256 cycles a frame has (§3). There is no 4,608-bit packed bus, which 192 ports would need in today's packed contract: it would cost about 18,000 flip-flops and wide multiplexers, just to be thrown away in D4.
- **Clocks:** the AXI side runs on `pl_clk0` (100 MHz), the ports on `mclk`. The only clock crossings are the two async FIFOs and the counter, as in `pcm_link`.
- **DMA:** one AXI4 master, 128 bits, into `S_AXI_HPC0_FPD`, where the formatters are today. 768 bytes read and 2 × 768 bytes written per frame (the output ports, and the zeros) is about 110 MB/s in all, a small share of the port.
- **Registers:** two 4 KB windows, one binding (`pcm_pool_regs_axil`). Built in stage 2 as two windows instead of one 8 KB window with two pages: each has the standard header, and the bridges map only the status window.
  - `poolctl` at `0x8001_6000` (ID `0x5043_5001`), control, only for the driver: enable, the two ring addresses, `R` (RING_LOG2), `K` (IRQ_PERIOD), and a STATE word;
  - `poolstat` at `0x8001_7000` (ID `0x5053_5001`), status, read-only, which the bridges and `mixer_hw.py` may map: the port count (CONFIG: 192), the frame counter, RX_NEXT, TX_LAST, and free-running counters for frames fetched, skipped, late and stale, frames written, dropped and overrun, AXI errors and interrupts.
- **Size:** estimated at 3–4 k LUTs and 2–3 BRAMs. The three formatters and their interconnect, which go, were about 14.5 k LUTs (§2).

### 15.3 The core's edges

The middle of the core (levels, matrices, inserts, meters) doesn't change. Its two edges do, because they are where ports meet channels:

- **Input patch** (`pcm_portpatch_in`, replacing `pcm_patch2stream`): it writes the frame's 192 port beats into a small memory, and in the next frame reads the port each input channel's `source` names. That adds one frame of latency (21 µs), and the core's timing stays exactly as today.
- **Output patch** (`pcm_portpatch_out`, replacing `pcm_stream2patch`): each output channel's beat is written to the port its `destination` names. Then the 192 ports go out as a stream; a port no channel names is silence. The memory is cleared as it is read, so nothing is left over from the last frame.
- **The patch windows** keep their addresses and meaning (0 = None, port + 1). The entries grow from 5 to 8 bits, so they reach 192.
- **Timecode** listens to the input port stream (the beat whose `s_ch` is its port) instead of the packed bus. It works the same.
- **The seam** (`docs/architecture_modules.md`): the front door ↔ core contract for I/O becomes the PCM stream of ports. It's written there before the RTL.

### 15.4 Linux: the driver and `libpcmpool`

- **A small driver of our own, `fpgamixer-pool`** (question PQ1). It replaces the card driver, `fpgamixer-link-card`, which goes:
  - It allocates the two rings (`dma_alloc_coherent`, 2 MB) and programs page 0.
  - It gives userspace `/dev/fpgamixer-pool`:
    - `mmap`: the status page (read-only), the to-core ring (writable) and the from-core ring (read-only);
    - `read()`/`poll()`: wait for the next interrupt, and say how many were missed.
  - Every bridge opens it and waits on it; one interrupt wakes them all.
  - About 250 lines, the size of today's card driver.
  - *Why not UIO, as §2 said:* UIO maps memory as device memory on this CPU. It's slow, and a copy that isn't aligned faults. Our driver maps it as normal, uncached memory, which is what ordinary C code expects.
- **`libpcmpool`** (C, a small library in `fpgamixer-bridge-core`):
  - `pool_open`, then a block of ports per direction (first port, count).
  - `pool_now`: the PL's frame, unwrapped to 64 bits.
  - `pool_write`, frames ahead of the PL for my ports; `pool_read`, the frames the PL has finished, for my ports.
  - `pool_wait`.
  - It counts "late" (a write that arrives after the PL took the frame) and "lost" (a read more than `R` frames behind).
  - A **simulated pool** (a thread acting as the PL over memory) for the tests on the VM, like the AVB engine's `link_sim.c`.

### 15.5 The bridges

All three move from their ALSA link card to the pool. Their other side (USB, the gadget, the network) doesn't change.

| Bridge | Today | D3 |
|---|---|---|
| **usbhost** (one per device, template unit) | `hw:FPGAmixerLink3`, 4 ports | its block of the pool, any size the device has. The M2 and the 18i20 **at the same time**, each with all its channels (question PQ2) |
| **usb** (the computer) | `hw:FPGAmixerLink`, 8 + 8 | a block of 8 + 8 (16 + 8 stays D5) |
| **avb engine** (the board's stream) | `hw:FPGAmixerLink2`, 8 + 8 | a block of 8 + 8, through a new `link_pool.c` behind its existing `link.h` (8 + 8 streams stay D5) |

- **`bridge_core`:** its link side becomes a pool side. The design stays the same: one `poll` over both sides, the queue held at a target, the servo, the xrun and stall handling. The queue is how far the bridge writes ahead of the PL's frame, and the targets start at today's values (8 ms). Lower latency can come later.
- **devd** gives each bridge its block: the usbhost bridges in their arguments (as their card number today), the computer's and the AVB engine's in a ports file under `/run/fpgamixer`, written before devd starts them. Blocks never move while a bridge runs (PQ2 of D1).
- **A card with an older state:** devd drops what it remembers of segments the bitstream doesn't have (today's `usbhost`, `computer`, `network`) and gives new blocks. The server's endpoints and routing are untouched, so a restored state keeps its routing.

### 15.6 The server, the tools, the documents

- **The server:** it reads the port count from `poolstat` (192) instead of its fixed 20; the patch entries grow to 8 bits. `mixer_hw.py`: `info`, `patch` and `health` read `poolstat` instead of the three link windows; the fixed `IO_PORTS` table goes (labels come from devices since D1). The health service the same. The simulator uses devd's `D3` table.
- **No change to the OSC API or the app.** Only the health output changes (one link instead of three).
- **The windows:** `poolctl` and `poolstat` are new. `linkstat` (`0x8000_1000`), `linkstat2` (`0x8000_4000`), `linkstat3` (`0x8000_C000`) and `formatter1–3` (`0x8010_0000`–`0x8012_0000`) go. Their addresses stay unused.
- **Documents:** `architecture_modules.md` (the seam, the new front door), the OSC Standard's health section if it names the links, `docs/data/windows.toml` and the facts, the README's tables, and progress here.

### 15.7 The stages

1. **The seam, then the link's RTL.** `architecture_modules.md` first. Then `pcm_pool_link`, with an XSim testbench against a DDR model of our own that is slow and random in when it answers. Checks:
   - every port lands in the right slot of the right frame;
   - a late bridge gives zeros;
   - the zero write-back;
   - wraps of the ring and of the counter;
   - the FIFOs on two clocks;
   - AXI rules (no page crossing, bursts as declared).
   Then mutants, as for the library blocks.
2. **The core's edges and the platform.** The two port patches and timecode on the stream, with tests (`tb_pcm_patch` grows). `fpgamixer_top` with `P` = 192 and no `INCLUDE_LINK*`. The block design: the three formatters and `link_dma_smc` out, the pool link on HPC0 with one interrupt. Then a Vivado check build `d3chk`, compared with `dy1`.
   - Expected LUTs: from 36.9 k to about 26 k.
   - WNS stays positive.
3. **Linux.**
   - The driver and its device tree node. sdtgen is blocked here by Device Guard, so the SDT is derived by hand as for `dy1`, now with nodes removed as well as added.
   - `libpcmpool` with its simulated pool, its tests and mutants.
   - The three bridges ported, each tested on the VM against the simulated pool.
   - devd's `D3` table and the ports files.
   - The server, `mixer_hw.py`, health and the simulator, then the tools tests and mutants.
4. **The image** (`gen-machine-conf` first: a new SDT always needs it), checked inside as before. Then the bench.

### 15.8 The bench (the user, about 20 minutes)

The state can be saved before flashing and put back after, as for `dy1`. The routing survives (§15.5).

1. **Boot:** `mixer_hw.py info` shows `poolstat` with 192 ports, its frame counter running and no errors; the formatters and link windows are "not available".
2. **The computer:** the Mac plays to the board over USB, and the app's meters move, as before.
3. **AVB with the Mac,** as before. It may need the known untick and re-tick after the flash.
4. **Both interfaces:** devd lists the M2 2 + 2 and the 18i20 20 + 20, all with ports, none "no room".
5. **Listen:** route something (the Mac, over USB or AVB) through a channel to the M2's outputs, and hear it. **The first path to listen on.**
6. **The dynamics by ear** (deferred from `dy1`): a compressor on that channel, its meter, removal back to the original sound. It is also D3's check of the dynamics through the new link.
7. **After about 10 minutes:** `health` shows no late or lost frames, and each bridge's 10 s line is clean.

### 15.9 Risks

- **The DMA engine is new RTL, with an AXI master.** It's the main risk. Mitigations: the randomised DDR model, the mutants, and the counters on the board (late, dropped, AXI errors) to tell where a fault is.
- **Everything moves at once** (PQ3). If the image is bad, the board has no audio at all. Mitigations: `dy1` is the fallback card; every bridge is tested against the simulated pool on the VM; each image is checked inside first.
- **The deadline into the core:** the engine reads two frames ahead (42 µs), and DDR answers in about a microsecond, even with the CPU busy. "Late frames" would show it.
- **CPU:** the 18i20 at 20 + 20 through our resampler is about 46 % of one core (§12.7); with the M2, the computer and the AVB engine, under half of the four cores.
- **The hand-derived SDT** now removes nodes as well as adding them. Checked as before, by the `.hwh` memory map's differences against `dy1`.
- **macOS and AVB after a reboot** (§14.8, known): the re-tick.

### 15.10 Questions for the user

| # | Question | My recommendation |
|---|---|---|
| PQ1 | How Linux reaches the rings: UIO (generic, as §2 said) or a small driver of our own? | **Our own driver.** UIO maps the rings as device memory on this CPU: slow, and a copy that isn't aligned crashes the bridge. Ours maps them as normal uncached memory, and replaces the card driver rather than adding one. About 250 lines. **Decided as recommended.** |
| PQ2 | §9 put several USB interfaces at once in D5. With the pool they cost nothing more, as the bridges are already one per device (D1). Move "the M2 and the 18i20 together" into D3? | **Yes.** It's the setup you can actually use, and it's on D3's bench (step 4). D5 keeps the AVB engine's 8 + 8 streams and the computer at 16 + 8. **Decided as recommended.** |
| PQ3 | Move all three bridges to the pool in one image, or build a transition bitstream that keeps the formatters next to the pool, and move them one at a time? | **All at once.** A transition bitstream would add a build and a bench, and code to keep both kinds of link working. The fallback is the `dy1` card, and each bridge is tested against the simulated pool first. **Decided as recommended.** |

### 15.11 Progress

**Stage 1 (2026-12-22): the seam and the pool link's RTL.**

- **The seam, first:**
  - `architecture_modules.md` §2.2: the port stream contract. It's §2.1's stream with `s_ch` as the port; every port once per frame; zeros for a frame not supplied; the output side's frame number read at the port-0 beat.
  - §2.3: the rings. 1 KB frames of 256 slots, S24 in int32. The frame counter, `RX_NEXT` and `TX_LAST`. A bridge writes frame *g* only while `RX_NEXT` < *g* − 1 and *g* < `RX_NEXT` + `R`, and reads it once `TX_LAST` ≥ *g*. The driver zeroes the rings before enabling.
  - The block table has the new front door.
- **`src/rtl/pcm_pool_link.sv`** (+ `constraints/pcm_pool_link.xdc`), as §15.2:
  - One AXI4 master, 128 bits, one burst of 48 beats per frame.
  - Into the core: ring frame *f* + 2 fetched on strobe *f*, then zeroed in the ring. Each FIFO frame's first word carries the low 8 bits of its frame number, so a frame can only play on its own strobe: one not whole by its strobe is `late` (zeros), one that arrives after its strobe is `stale` (dropped).
  - Out of the core: each output frame is taken whole or dropped whole, and written to the ring frame named by its port-0 frame number.
  - While disabled, every frame is zeros and nothing moves on the bus.
- **Two faults the testbench found, both fixed in the design:**
  - When the fetcher fell behind (a stalled write channel), it skipped frames without zeroing their slots. Audio a bridge had written there played one ring lap later (frame 277 played frame 261). Now a frame that isn't fetched (behind, or no room) is still zeroed by a write-only job, and `RX_NEXT` passes a frame only once its slot is zero. More than a ring behind, it zeroes the last `R` frames, which cover every slot.
  - A frame that was half in the FIFO at its strobe (a read that paused mid-burst) is late, then stale, and is dropped. The drop gave up as soon as the FIFO ran dry, so the frame's second half was left behind as junk (15 `rx_errors`). Now the drop waits for the rest, since the link always pushes whole frames.
- **`src/sim/tb_pcm_pool_link.sv`** (XSim target `pool`; added to `sim.mk` too):
  - Unrelated clocks. A DDR model that is random in every handshake, its read latency and the gaps between beats, and that checks the AXI rules.
  - A bridge that writes the ring by §2.3's rule. Samples that carry their port and frame number, and random top bytes.
  - Eight phases:
    - A, disabled: zeros, no traffic;
    - B, normal: 80 frames played, 80 output frames, 20 interrupts;
    - C, the bridge skips every 7th frame: those 10 frames were silence;
    - D, DDR reads 2.4 frames late: 33 late, 15 stale, 18 skipped. Then two quiet ring laps, which must be silence (an unzeroed skipped slot would show). Then 15 % of reads pause half-way for 2.2 frames, so a frame can be half in the FIFO at its strobe: 56 played, 14 late, 11 stale, and nothing half-played;
    - E, the write channel stalls: 19 output frames dropped whole, then in order again;
    - F, error responses counted, audio on;
    - G, disable just as an output burst starts, with slow write responses: `busy` covers the burst and its response, then no traffic at all;
    - H, enable again with other bases and a 32-frame ring.
  - 514 strobes, so the 8-bit tags wrap. **PASS.**
- **Mutants** (`scripts/mutants/d3_pool_link.json`): **25 of 27 killed.** The two that survive are marked `expect` in the spec:
  - The frame-tag check at the strobe is unreachable. A wrongly numbered frame at the head would need a fetch skipped for no room while a later one is fetched first, and room only runs out with five frames queued. It stays as a cheap guard.
  - `busy` without the write channel is equivalent: each writer stays busy until its own burst's response. Phase G checks that `busy` covers a burst and a slow response.
  - Tooling: XSim was often blocked by Windows Defender here ("child exe not found"), so `mutate_sv.ps1` now tries a run three times and `xsim_regress.ps1` waits for a snapshot that is still held open. Neither counts as a verdict.
- **Not yet:** the register windows (`poolctl`/`poolstat`, §15.2) and everything of stage 2.

**Stage 2 (2026-12-22): the core's edges, the windows, the block design.** Committed in `bc5c71a`; the check build after it.

- **The core's edges** (`architecture_modules.md` §2.2): `pcm_portpatch_in` / `pcm_portpatch_out` take the port stream (`P` = 192) and give the core its channels, and back. Timecode reads its port from the same stream.
- **`pcm_pool_regs_axil`**: the two 4 KB windows, `poolctl` (ID `0x5043_5001`) and `poolstat` (ID `0x5053_5001`), as §15.2. `docs/data/windows.toml` lists them; the link windows and the formatters are gone from it.
- **The block design** (`create_project.tcl`): the three formatters and `link_dma_smc` out. The pool link's master goes through a 1 × 1 SmartConnect to `S_AXI_HPC0_FPD`; its interrupt is `pl_ps_irq0[0]` (GIC SPI 89). The control interconnect has two more ports, at `0x8001_6000` and `0x8001_7000`.
- **XSim, the full regression: 24 of 24 targets pass.** New or changed:
  - `topwin`: the top with 192 ports. Ports 20–191 stay silent; channel 17 is patched to port 191 in and port 190 out, then back.
  - `poolregs`: every word of both windows, the IDs, the resets, and that `poolstat` ignores writes.
  - `portpatch`: 51 094 checks.
- **The check build `d3chk`**, against `dy1`'s:

  | | dy1 | d3chk |
  |---|---|---|
  | CLB LUTs | 36 944 | **25 545** |
  | CLB registers | 45 789 | **20 276** |
  | Block RAM tiles | 44.5 | 44.5 |
  | DSPs | 53 | 53 |
  | WNS / WHS | | +3.896 / +0.010 ns, no failing paths |
  | Methodology | | no critical warnings |

  The first try failed timing on the pool link's enable crossing. Its `set_max_delay -datapath_only` had no `-from` (Vivado ignores it then), so `rw_flat_reg[0]` → `en_m_s_reg[0]` was timed as a normal path (−3.568 ns). Now the crossing starts at a register of its own, `en_q` (on `aclk`, `DONT_TOUCH`), and the constraint names it. The `pool` testbench passes with the change.

**Stage 3 (2026-12-22): Linux, the bridges, devd, the server.** Committed as `310a58f`.

- **The driver, `fpgamixer-pool`** (`recipes-kernel/fpgamixer-pool`, ~300 lines; `fpgamixer-link-card` is removed):
  - A platform driver for `compatible = "fpgamixer,pcm-pool"`, with `reg-names` `ctl` and `stat`. It checks both IDs and the frame size.
  - It allocates both rings with `dmam_alloc_coherent` (ring_log2 10: 1 MB each), stops the PL (waits ≤ 10 ms for `busy`), writes the bases, `RING_LOG2` and `IRQ_PERIOD` (48 frames: 1 ms), then enables.
  - `/dev/fpgamixer-pool` (mode 0660): `mmap` gives the status page at 0 (read-only, uncached), the ring into the core at 16 MB (read-write) and the ring out of it at 32 MB (read-only). `read()` returns a u32: the interrupts since this file's last read. `poll()` wakes on the next interrupt.
  - Module parameters `ring_log2` and `irq_period`. It cross-compiles clean with `W=1` against the image's kernel.
  - The DT node is in `system-user.dtsi` (the pool link is RTL, not IP, so sdtgen gives it no node): `fpgamixer-pool@80016000`, both windows, `interrupts = <0 89 1>`. The link-card nodes and the formatter overrides are gone.
- **`libpcmpool`** (`fpgamixer-bridge-core/pcmpool.{c,h}`):
  - `pool_open` (the device, or `sim:PATH` for the simulated pool; `FPGAMIXER_POOL` overrides) checks the ID, P and the ring.
  - Blocks: `pool_block_init` (first port, count, direction), `pool_restart` (to the core: a queue ahead of `RX_NEXT`, at least LEAD and less than a ring; from the core: the frame after `TX_LAST`), `pool_queued`, `pool_write`, `pool_skip`, `pool_avail`, `pool_read`.
  - A write inside LEAD is `-EPIPE` and counted `late`. A write past a ring is `-EAGAIN`. A read more than a ring behind is `-EPIPE` and counted `lost`. A read is checked again after the copy, in case the PL came round meanwhile.
  - Counters are unwrapped to 64 bits.
- **The simulated pool** (`pcmpool_sim.{c,h}`, also a program `pcmpool-sim`): a thread or process acting as the PL on a file laid out as the driver's map. It runs in 50 µs batches, fetching frame *f* + 2 and zeroing it as the PL does. It can loop ports, generate a pattern on ports, and check a pattern on ports (good, silent, wrong, jumps, gaps, delay). `-s mono` starts its frame counter at the machine's clock, so that two simulated pools agree.
- **Tests, on the VM with ASan and UBSan:**
  - `test_pcmpool`: open, a loop through the core, two blocks in one ring, late, room, lost, the counter wrapping, bounds, and the edges (256 ports, an ID that isn't the pool's, wake-ups and missed ones, where a restart puts a block, a write inside LEAD, the oldest frame). **PASS**, five runs in a row.
  - **Mutants** (`mutate_pcmpool.py`): **23 of 23** killed. The first run caught 13 of 25. Two survivors were equivalent and are left out (unwrap without its sign: the counters never go back; `first > ports`: the count check refuses it anyway); the rest were gaps, now tested. Two of those gaps were checks that raced the simulated pool: a check that a write past a ring is refused could pass because the pool had moved on meanwhile. Every check is now a bound that holds whatever the pool does meanwhile.
- **The bridges.** `bridge_core` gets a side layer: a side is an ALSA PCM or a pool block, picked by the device string `pool:N` (N, the first port, from 1). A pool side must be S24_LE at 48 kHz; its buffer is clamped to the ring. The rest of the direction loop (the queue at its target, the servo, xruns, stalls) is as it was. `test_bridge_pool`: one direction pool → pool, through a simulated core, every frame good and in order; a block outside the pool and an S32 pool side are refused. **PASS.**
  - **usb** (the computer): `-l` the block into the core, `-L` the block out (default: the same); the unit reads `POOL_ARGS` from `/run/fpgamixer/ports/computer.env`.
  - **usbhost**: `-l` / `-L` likewise, from devd. On the pool its link side has exactly the carried channels, any number. The cap at 8 now applies to a link card only.
  - **The AVB engine**: `link_pool.c` behind `link.h`. `link_wait` returns when a block has played (at most queue − 1 left). It doesn't wait for the next interrupt: within one interrupt of the boundary it sleeps the frames that are left, since the engine times each block by when it is woken. The first run woke up to 1 ms late, and the engine re-centred and clicked. A late writer, a reader a ring behind and a stopped pool are each one restart, counted as xruns or stalls. The unit reads `/run/fpgamixer/ports/network.env`. Tests:
    - `test_link_pool`: a round trip through a loop in the core, in order, 4.1 ms; the three restarts; refusals. **PASS.**
    - `test_engine.py` with `POOL=1`: the engine built with `link_pool.c`, each end's core a `pcmpool-sim`. **10 of 10** cases pass. The link-fault cases are link_sim's and don't run on the pool. The delay check allows 4 ms more on the pool, since the pool counts the queue to the core. Without `POOL`, as before: 13 of 13. `run_tests.sh` runs both, and `test_link_pool`.
  - Every recipe that builds `bridge_core` builds `pcmpool.c` too; the AVB engine no longer needs alsa-lib.
- **devd**:
  - `D3` is the default table.
  - Remembered blocks in segments the table doesn't have (TODAY's) are dropped on load.
  - A usbhost bridge gets `-l pool:<its first port in> -L pool:<its first port out>`. A direction without ports takes the other's, and isn't opened.
  - The computer's and the network's blocks go into `/run/fpgamixer/ports/computer.env` and `network.env`, as `POOL_ARGS=…`. A file is written only when it changes. Its unit is restarted (`try-restart`) only if the file existed with something else in it, so a restart of devd never pauses the board's talker. At boot the units retry (`RestartSec`) until their file is there.
  - On a fresh pool: the computer 1–8, the network 9–16, USB devices from 17 on.
  - Tests: the D3 class in `test_devd` (the default table, the two ports files, no restart on a devd restart, a restart when a file changed, TODAY's blocks forgotten, inputs-only and outputs-only links).
- **The server and the tools:**
  - `mixer_hw.py`: `LinkStatHW` and the three `linkstat` windows go; `PoolCtlHW` (read only: the driver owns it) and `PoolStatHW` come. `io_ports()` returns the pool's P, or None without the pool. `IO_PORTS` goes.
  - The `pool [seconds]` command replaces `link`, `link2` and `link3`. `health` prints one pool line instead of three link lines. `patch` and `timecode` print port numbers, since the names are devd's.
  - The server checks the patch windows' port count against the pool's P (without the pool, against each other), and the timecode window's likewise.
  - The simulator uses `D3`. The synthetic timecode's behaviours moved with the ports to the simulated interface's inputs (17–20) and the computer's 1–2. `timecode_controller_spec` §8 says so.
  - `avb_net.py`: the AVB block is bounded by the pool's ring (queue × period + LEAD < 1024), no longer by the link card's 6–1600 frames.
  - Facts: OK.
- **Tests:** all 32 tools suites pass on the VM. Many server and simulator tests named literal port numbers, and now use D3's. The test helper `ep()` still names a channel by its old port, and `d3_port()` gives its port now. Two tests changed meaning: on 192 ports a 20-channel device fits, so running out of room is tested on TODAY's table, in `test_mixer_devices` and `test_devd_pool`.
- **Mutants:**
  - `scripts/mutants/d3_tools.json` (devd, devd_pool, avb_net): **15 of 15** caught, with `mutate_py.ps1`, which now copies the top and `avb.conf` for the tests that read them. The first run caught 14 of 16. One survivor was a gap (filled). The other was a dead branch (removed).
  - `scripts/mutants/d3_hw.json` (the pool windows and the server's port checks): **14 of 14** caught, run on the VM, because those tests need Linux's `mmap` flags. The one survivor of the first run (a stopped pool in `health`) was a gap.
- **Not yet, for stage 4:**
  - the hand-derived SDT from `d3chk`'s XSA. It needs nodes named `…@80016000` and `…@80017000`, since `mixer_hw` looks a window up by its node before it touches the bus, and the formatter and link nodes removed;
  - `gen-machine-conf`, the image, and the check inside it;
  - the driver, the units and the ports files on real hardware;
  - the bench.

### 15.12 Stage 4: the image and its bench

**Stage 4 (2026-12-23): the SDT, the image, the check inside.** Stage 3 is committed as `310a58f`.

- **The SDT, by hand from `d3chk`'s XSA**, the way dy1's was made: dy1's SDT with only what the XSAs differ in.
  - The two XSAs' `psu_init` files are byte-identical; HPC0 is 128-bit and `pl_ps_irq0` is used in both. The hwh address maps differ by exactly: the three `LINK*STAT` windows and the three formatters (and their HPC0 ranges) gone, `M_AXI_POOLCTL` at `0x8001_6000` and `M_AXI_POOLSTAT` at `0x8001_7000` added, `S_AXI_POOL` on HPC0. `pool_irq` is `EDGE_RISING`.
  - In the SDT: `fpgamixer_d3chk.bit` (MD5 `3a1698124d0636b88ec70484245ba605`) in place of `dy1chk`; `pl.dtsi`'s `firmware-name` and the formatter nodes (and `misc_clk_0`, only their `aud_mclk`); `pcw.dtsi`'s `LINK*STAT` nodes out and `POOLCTL` / `POOLSTAT` nodes in; their lines in `system-top.dts`'s four ranges lists (24 out, 8 in). A `diff -r` against dy1's SDT shows these and nothing else.
  - On the VM, dy1's SDT and machine conf are kept as `~/edf/sdt.dy1`, `conf/machine/genesys-zu3eg.conf.dy1` and `conf/dts.dy1`.
- **The build:** `gen-machine-conf` (a new SDT always needs it), then `edf-linux-disk-image` and `xilinx-bootbin`: 15,101 tasks, all succeeded, 7.5 minutes; 23 warnings of the kinds dy1 had.
- **A fix from the build:** `fpgamixer-avb-engine.service` and `fpgamixer-usb-bridge.service` restart every 1 s and 5 s until devd has written their ports file. systemd's default start limit (5 starts in 10 s) could stop the AVB engine for good if devd is slow at boot. Both now have `StartLimitIntervalSec=0`, as `fpgamixer-usbhost-bridge@` had. Rebuilt; it is in the image.
- **The image:** `d3-pool-20261223` (`build/sd/d3-pool-20261223.wic.xz`, 108,969,800 bytes, MD5 `3a370fc5502ce97b995dd7c5386c6eff`, the same on the VM and the PC). `VERSION` reads `bc5c71a-dirty`: the tree that became `310a58f`.
- **The check inside** (`xz -t`, the partitions, boot.bin, the device trees, the rootfs):
  - **boot.bin:** all 6 distinctive pieces of `d3chk.bit` found, none of `dy1chk.bit`; the deployed bitstream's MD5 is the SDT's. (The checker first said 3 of 6. It byte-swapped pieces that didn't start on a word boundary. With the pieces word-aligned it is 6 of 6, and dy1's still 0.)
  - **Both device trees in boot.bin:** `M_AXI_POOLCTL@80016000` and `M_AXI_POOLSTAT@80017000` present (the nodes `mixer_hw` looks a window up by); `DYNPOOL` and `TIMECODE` present; no `LINK*STAT`, no formatter, no link card; `firmware-name = "fpgamixer_d3chk.bit.bin"`. The pool node: `fpgamixer-pool@80016000`, `compatible = "fpgamixer,pcm-pool"`, both windows by `reg-names` `ctl` and `stat`, `interrupts = <0 0x59 1>` (SPI 89, edge rising), its `interrupt-parent` the GIC-400 at `f9010000`.
  - **The rootfs:** `e2fsck` clean. `fpgamixer-pool.ko` in `updates/` (vermagic the image's kernel); `modules.alias` has `of:N*T*Cfpgamixer,pcm-pool`, so udev loads it at boot; no link-card module. The four bridges (usb, usbhost, avb-bridge, avb-engine) all open `/dev/fpgamixer-pool` and take `pool:N`; the AVB engine needs only libc. The units: `EnvironmentFile=/run/fpgamixer/ports/network.env` (AVB engine) and `computer.env` (usb), `ExecStart=… $POOL_ARGS`, `StartLimitIntervalSec=0` on all three.
- **Not checked before the bench:** anything that needs the hardware (the driver's probe, the interrupt, the DMA), and the bridges' timing on the real pool.

**The bench, for the user (about 20 minutes).** This replaces §15.8's list with the commands.

Before flashing:
- Keep dy1's card as the fallback: `dy1-dynamics-20261222` (or `d2c-avb-20261222`).
- A flashed card starts blank. Store the mix first if you want it back.
- AVB stops while the board is off. The Mac may need its known untick and re-tick afterwards.
- At boot, `fpgamixer-usb-bridge` and `fpgamixer-avb-engine` may restart a few times while they wait for devd's ports files. After boot they should not restart again.

1. **Flash and boot** `build/sd/d3-pool-20261223.wic.xz`. On the PC, forget the board's old host key: `ssh-keygen -R 10.0.0.2`.
2. **The pool:**
   `ssh -t amd-edf@10.0.0.2 'lsmod | grep fpgamixer; ls -l /dev/fpgamixer-pool; sudo journalctl -b -k --no-pager | grep -i fpgamixer-pool; sudo python3 /usr/lib/fpgamixer/mixer_hw.py pool 2'`
   Expect: `fpgamixer_pool` loaded; `/dev/fpgamixer-pool` (crw-rw----); the probe line `192 ports, rings of 1024 frames at … / …, irq every 48 frames`; `frames` and `rx_next` / `tx_last` about 48000/s, `irqs` about 1000/s; no `<-` marks; `ring 1024 frames, enabled`.
3. **The ports and the devices:**
   `ssh -t amd-edf@10.0.0.2 'cat /run/fpgamixer/ports/computer.env /run/fpgamixer/ports/network.env; sudo fpgamixer-health'`
   Expect: `POOL_ARGS=-l pool:1 -L pool:1` and `POOL_ARGS=-l pool:9 -L pool:9`; every unit active; the M2 2 + 2 and the 18i20 20 + 20 with ports from 17 on, none "no room"; one pool line, no trouble.
4. **The computer:** play from the Mac to the board over USB. The app's meters move.
5. **AVB with the Mac,** as before (untick and re-tick if it doesn't come).
6. **Listen:** route a source (the Mac, over USB or AVB) through a channel to the M2's outputs, and hear it. **The first path to listen on.**
7. **The dynamics by ear,** deferred from dy1. In `python tools\osc_console.py --host 10.0.0.2 --tcp-port 8000 --udp-port 8001`:
   - `/mixer/set/inputChannel/0/inserts "dyn"` (use the channel from step 6). The echo gives `dyn:N`.
   - `/mixer/set/dyn/N/dyn_threshold -40` and `/mixer/set/dyn/N/dyn_ratio 8`: a hard compressor. It is heard, and the app's dyn meter shows the reduction.
   - `/mixer/set/dyn/N/dyn_on 0`, then `1`: bypass and back.
   - `/mixer/set/inputChannel/0/inserts ""`: removed, the original sound.
8. **After about 10 minutes:** `ssh -t amd-edf@10.0.0.2 'sudo fpgamixer-health; sudo python3 /usr/lib/fpgamixer/mixer_hw.py pool 10'`. Expect no trouble marks, no late or lost frames, and each bridge's 10 s line clean (no xruns).
