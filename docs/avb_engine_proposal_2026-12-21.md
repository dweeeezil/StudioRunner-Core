# Proposal: the AVB engine (2026-12-21)

**Goal:** one program that carries 8 listener + 8 talker streams of 8 channels (U14) in about 125 % of one core, instead of the ~420 % today's bridge would need (`discovery_proposal_2026-12-15.md` §12.7). It comes before the FPGA steps (D3, D4).

**State (2026-12-21):** approved (AE1–AE3 as recommended). **E0 done: the chip has the hardware shaper. E1 done on the VM (§6). E2 run on the board (§8): the hardware shaper wins; E2b run too (§10–§11): nearly the whole 8 + 8 load at once costs 116 % of one core, so it fits. OPEN: the Mac stops sending after our stream has paused, until it is reconnected (§11). E3, the engine in place of the bridge, is built (§12) and works on the board (§14). The Mac breaks when our stream returns after a pause of a few seconds, and then needs its network cable unplugged.**

## 1. Where today's 52.7 % goes

The bridge runs one ALSA "AAF" device per stream and direction (alsa-plugins 1.2.7.1, `aaf/pcm_aaf.c`). One stream is 8,000 packets per second each way.

| Cost | Where in the code | How often, per stream |
|---|---|---|
| **Receive: the program wakes for every packet.** Each wake is a `poll`, a `recv`, then one full pass of the bridge's loop (descriptor lists, device states, queue level, clock-step and stall checks) | `aaf_socket_new_data`; `bridge_core.c` `bridge_run` | 8,000/s |
| **Send: one system call per packet.** The packets go in groups of 16, but each has its own `sendmsg` | `aaf_tx_pdus` → `aaf_tx_pdu` | 8,000/s |
| Header fields set and checked one at a time through library calls (11 reads per received packet) | `is_pdu_valid` | 8,000/s |
| Audio copied channel by channel by a general ALSA routine, then converted twice more in the bridge | `snd_pcm_areas_copy_wrap`; `unpack` / `remap` / `pack` | every sample |

**52.7 % over 16,000 packets/s is 33 µs per packet.** The target, 125 % for 128,000 packets/s, is **under 10 µs per packet**. How the 33 µs splits between these rows isn't measured; the prototype measures each stage.

**Two corrections to the discovery proposal:**

1. **It said the network hardware spaces the packets, so sending in batches is free. It doesn't, today.** The Linux driver switches its hardware shaper on for AMD's Versal chips only (`macb_main.c`: `MACB_CAPS_TC` is in `versal_config`, not `zynqmp_config`). On this board the spacing is done in software, with a timer wake-up inside the kernel for most packets. `phase9_status_2026-09-26.md` §6.12 had this right.
2. **That kernel work belongs to no process, so the 52.7 % leaves some of it out.** The kernel here also samples CPU use only 250 times a second (`TICK_CPU_ACCOUNTING`, `HZ=250`), and work that repeats every 2 ms can fall between the samples every time. That would explain why `top`'s summary line said 3.5 %. The per-process figures don't rely on those samples. So the true cost of AVB is somewhat **above** 52.7 %.

## 2. The engine

One process, `fpgamixer-avb-engine`, for all streams. It needs two threads (receive and send), because the target is more than one core.

Every 2 ms (96 frames, as today):

| Step | How | Instead of |
|---|---|---|
| Wake | once, on the FPGA link's own period interrupt | once per packet, plus a system-clock timer |
| Read the gPTP time | once, straight from the network clock (`/dev/ptp0`) | the system clock plus a hard-coded 37 s |
| Receive | read packets out of a memory area shared with the kernel (`TPACKET_V2` ring). **No system call per packet.** Sorted to streams by stream ID | a `poll` and a `recv` per packet |
| Unpack | one pass, network format to the link's 24-bit format | three passes |
| Send | build every stream's packets from a prepared header, then one `sendmmsg` for all of them | one `sendmsg` per packet |

**What else it improves:**

- **The clock faults of the last months can't recur in the audio path.** It doesn't use the system clock, so the 37 s offset, the `-O 33554395` setting and the restart after a clock step no longer matter to AVB audio. (`phc2sys` stays for whatever else uses the system clock.)
- **Streams start and stop on their own.** Today any connection change restarts the whole bridge, which cuts the other direction. The engine gets a stream table, re-read on change, and touches only the stream that changed.
- **Streams from different devices can line up.** The AAF plugin hides the presentation time, so today's delay is constant but arbitrary (decision V4). The engine places each packet by its timestamp, so two devices playing the same moment arrive together.

**What it keeps:** the same formats (24-bit, and 32-bit holding 24, Milan's base), the same packets on the wire, the same entity and reservations, the stall watchdog, and the counters in the log. The packet code is standard IEEE 1722 AAF with nothing device-specific (U10).

**What it connects to:** today's 8-channel link #2 first, then the port pool after D3. The engine sees only "an audio block in, an audio block out", so the change at D3 stays in one file.

**Faults it has to handle**, each with a test:

| Fault | Behaviour |
|---|---|
| Lost packet | silence for those 6 frames, counted |
| Talker stops | that stream goes silent; the others don't notice |
| gPTP time jumps (new grandmaster, switch restart) | timestamps re-anchored, counted, no restart |
| Talker not on our media clock | its queue drifts: re-centred, counted and **reported by name** |
| Wrong format, size or stream ID | dropped, counted |

## 3. The open question: who spaces the packets

Class A reserves bandwidth on the promise that each stream sends one packet per 125 µs. If 16 go out together, a switch may drop some. Something has to space them, and at 8 streams that is 64,000 packets/s.

| Option | CPU | Risk |
|---|---|---|
| **A. The hardware shaper**, if this chip has it | none per packet | a one-line kernel change, for which we would carry the patch |
| **B. The software shaper**, as today | a kernel timer wake-up for up to every packet, growing with the streams | none new; may be too dear at 8 streams |
| **C. The engine sends every 125 µs**, one packet per stream | 8,000 wake-ups/s in total, however many streams | the send thread has to be punctual 8,000 times a second |

AMD's Versal manual lists the shaper's registers; I couldn't find the equivalent page for this chip. So ask the chip: `tools/gem_cbs_probe.py` writes a test pattern to two registers that do nothing while the shaper is off, reads them back and restores them. It takes a second and doesn't disturb audio. The registers keeping their value is strong evidence, not proof: E2 then has to see the packets actually spaced.

**E0 result (board, 2026-12-21): `hardware shaper: yes`.** Both registers kept both patterns and were restored (GEM module ID `0x50070106`). Option A is possible.

**One cost option A may keep:** the chip reports every packet it has sent with an interrupt, and spaced packets finish one at a time. Later relatives of this chip have a register that groups interrupts (`0x05C`); E2 tries it here too.

## 4. Steps

| Step | What | Where |
|---|---|---|
| **E0** | The shaper probe | board, one command |
| **E1** | The packet code and the engine's receive and send halves, with unit tests; then 8 + 8 streams through a virtual cable, every sample and timestamp checked, and each fault in §2 provoked | VM (checked: it can make the virtual cable, VLAN and shaper without root) |
| **E2** | A bench program, copied to the board as in D0. **CPU at 1, 2, 4, 8 and 16 streams**, each stage on its own, and shaper options A–C | board, about a minute per run |
| **E3** | The engine replaces today's bridge on link #2, 1 + 1 streams; the entity drives the stream table; new image; by ear with the Mac | board |

After E3 the engine waits for the port pool (D3) to carry more than 8 channels each way.

**How E2 measures:** not with `top` (§1). A lowest-priority loop on every core counts how much work it gets done, so whatever is missing was taken by something else, kernel work included. Today's bridge is measured the same way first, so the comparison is fair.

**What E2 can't show:**

- **Receiving 8 real network streams.** Only the Mac can send one. E2 measures one real stream from the network, and 8 made on the board over a virtual cable. The virtual cable leaves out the network chip's share, which is scaled up from the one real stream.
- Behaviour over hours. That is E3.

**On the network:** the send test puts up to 16 streams (~264 Mb/s) on the board's cable. They are addressed to the board's own MAC: a switch has learned that address on the port they come in on, so it doesn't forward them. AVB audio is off during the test.

**What E2 decides:**

| Result for 8 + 8, kernel work included | Then |
|---|---|
| ≤ ~125 % | as planned; 16 + 16 judged from the 16-stream row |
| 125–200 % | 8 + 8 fits, with less room for USB; 16 + 16 is out |
| > 200 % | settle for 4 + 4, or move the packet work into the FPGA, which is a different project |

## 5. Questions

| | Question | Recommendation |
|---|---|---|
| **AE1** | Build E1 and E2 as above? | yes |
| **AE2** | Place received audio by its timestamp rather than at a constant delay? It lines devices up. The delay is then set by the sender: the Mac asks for 2 ms today, plus our 2 ms block and a margin | yes |
| **AE3** | If the chip has the hardware shaper, carry the one-line kernel patch? | yes |

**Answered 2026-12-21: build it, with AE2 and AE3 as recommended.**

## 6. E1: built and tested on the VM (2026-12-21)

`yocto/meta-fpgamixer/recipes-apps/fpgamixer-avb-engine/`:

| File | What |
|---|---|
| `aaf.c` | the packet's layout and the sample formats |
| `avb_stream.c` | the timeline and each stream's state: where received audio goes, what a fault does. No network and no clock in it, so every fault can be tested exactly |
| `pkt_io.c` | packets in and out in batches |
| `avb_engine.c` | the two halves, receive and send, a block at a time |
| `test_avb.c`, `test_avb_net.sh`, `mutate_avb.py` | the tests |
| `bench_avb.c`, `avb-bench.sh` | E2, and E2b with `tools/avb_load.py` on the PC |

| Check | Result |
|---|---|
| Unit tests, with memory checking; also as board code (under emulation: the board uses its own vectorised conversion) | 5,256 checks, 0 failed, on both |
| Streams over a virtual cable with VLAN 2, both formats mixed, every sample compared: 1, 8 and 16 streams through the kernel's queues, 8 sent straight to the driver | 36.8 million samples at 16 streams, 0 wrong, 0 lost |
| A capture of that traffic read by `tools/aaf_check.py`, written earlier and separately | format, VLAN, priority and numbering as they should be |
| 33 planted bugs | all caught (27 at first; the tests grew) |

**Differences from the plan in §2:**

- **A talker on another clock** is re-centred once it is 4 frames (83 µs) off: about once a second at 100 ppm, each time a small click. It is counted; reporting it by name is E3.
- **When the network's time jumps forward**, up to 16 ms of silence: the engine waits 8 blocks before believing it, so that one late wake-up isn't taken for a jump. Back: at once.

**Not built yet (E3):** the program itself (link #2, the stream table, the log), the entity's side, and the stall watchdog.

## 7. E2: the run on the board

`avb-bench.sh` takes about 80 s. It stops AVB audio, measures, and puts back the bridge and the shaper, also after Ctrl-C (tested with stand-in commands on the VM). USB audio keeps running. The Mac should be sending to the board, or the "real stream" part has nothing to measure.

From the PC, in the repo's folder:

```powershell
scp build/avb/avb-bench.sh build/avb/fpgamixer-avb-bench amd-edf@10.0.0.2:
```

```powershell
ssh -t amd-edf@10.0.0.2 'sudo sh avb-bench.sh'
```

| Part | Question |
|---|---|
| Today's bridge, by the new meter | the fair baseline |
| Sending, 1–16 streams, five ways | which of A, B, C is cheapest; "no spacing" is the floor |
| On the wire, from the chip's own send times | does each way really give 125 µs? "No spacing" has to look bad here, or the check itself is broken |
| Receiving, 1–16 streams, virtual cable | kernel and engine, without the chip's driver |
| Receiving the Mac's stream | the driver's share, and whether grouping interrupts lowers it |

## 8. E2 results (board, 2026-12-21, the user's run)

% of one core, kernel work included, unless it says otherwise.

**Today's bridge really costs 84.4 %**, not the 52.7 % `top` shows for it (§1 expected more, not this much more). At 8 + 8 that would be ~675 % of the 400 % there is.

**Sending** (in brackets: the engine's own thread):

| Streams | 1 | 2 | 4 | 8 | 16 |
|---|---|---|---|---|---|
| No spacing (reference) | 10.3 (6.9) | 19.2 | 33.7 | 64.9 (47.2) | 125.2 (93.9), 7 % refused |
| **A: hardware shaper** | **20.3** (6.8) | **37.1** | **43.7** | **68.9** (46.9) | 126.0 (94.1), 7 % refused |
| B: software shaper | 35.3 (6.7) | 66.2 | 110.0 | can't keep up | can't keep up |
| C: every 125 µs | 39.3 (16.2) | 48.7 | 66.4 | 95.1 (57.7), 29 turns late | can't keep up |

- **A it is:** cheapest at every count, and at 8 streams barely dearer than no spacing at all.
- **16 streams don't fit in one send thread:** it was busy 94 % of the time, and the chip's queue filled up.
- Building a packet takes 0.3–0.5 µs. Sending one takes about 7 µs in all, so nearly all of it is the kernel's.
- Grouping interrupts in the chip isn't possible: the register isn't there.

**On the wire** (time between one stream's packets, from the chip's own clock): the reference shows its bursts (8.4 µs apart, then a 1.8 ms pause), so the check works. The hardware shaper gives 98.4 µs for one stream, which is exactly what 246 bytes take at the 20 Mb/s we reserve; then a pause of ~0.5 ms until the next block. **The shaper works, and does what it is told.** The stream needs only ~16 Mb/s, so reserving that plus a percent or two spreads the packets to ~123 µs and closes the pause. That is a setting for E3.

**Receiving:**

| | Kernel + engine | The engine's thread |
|---|---|---|
| Virtual cable, 1 / 2 / 4 / 8 streams | 3.9 / 3.8 / 10.8 / 20.7 | 1.6 / 2.1 / 3.4 / 6.3 |
| **The Mac's stream, 1** | **21.6** | 1.5 |

(The 16-stream row isn't usable: the board had to make the streams too, and couldn't.)

**The engine's own part is cheap; the network chip's driver isn't.** One real stream costs 17.7 % more than one virtual stream, or 22 µs per packet, because each packet raises its own interrupt. How that grows with more streams isn't measured:

| Send + receive | If the streams share interrupts fully | If they don't at all | Today's bridge |
|---|---|---|---|
| 1 + 1 | | **42** (measured, each half on its own) | 84 |
| 4 + 4 | 55 | 125 | 338 |
| 8 + 8 | 90 | 231 | 675 |

The truth for 8 + 8 is somewhere between. Sending suggests the lower half: at 1 stream spacing adds 10 %, at 8 streams only 4 %, so interrupts that come close together do get shared.

**What it decides:** 4 + 4 fits the 125 % target even in the worst case. 8 + 8 is 2.9–7.5 times cheaper than today and fits the board either way, but whether it meets the target depends on the driver's share. 16 + 16 is out as it stands.

## 9. E2b: the driver's share (run 2026-12-21; results in §10)

1. **Group the interrupts in software.** Linux can hold off the next interrupt after a packet and look again a little later (`napi_defer_hard_irqs` and `gro_flush_timeout`, two settings per network interface; this driver uses the calls they work through, `macb_rx_poll`). No kernel change. It delays every incoming packet by up to the time set; gPTP's timestamps are taken by the chip, so they aren't affected, but that is to be watched.
2. **Measure 8 streams' worth of real packets.** Only the Mac can send AVB, so the PC sends ordinary network packets of the same size and rate (8,000 to 64,000 a second) to the board. The driver does the same work for them.

Both together answer the 8 + 8 question.

**How to run it** (from the PC, in the repo's folder; about a minute; the Mac has to be playing to the board):

```powershell
scp build/avb/avb-bench.sh build/avb/fpgamixer-avb-bench amd-edf@10.0.0.2:
```

```powershell
python tools/avb_load.py
```

`avb_load.py` logs in to the board, starts `avb-bench.sh receive` there, and sends what the board asks for. It sends to the board only, and stops within a second if the board goes quiet. AVB audio stops meanwhile; the bridge, the shaper and the interrupt settings are put back at the end, also after Ctrl-C.

| Part | Question |
|---|---|
| 1, 2, 4, 8 streams' worth of packets from the PC, an interrupt each and at most one per 250 / 500 / 1000 µs | the driver's share, and how much grouping saves |
| 8 streams' worth arriving 8 at a time | does it matter how the talkers' packets fall? |
| The Mac's stream through the engine; plus 7 streams' worth; sending 8; **all at once** | close to 8 + 8, measured directly. Left out: the engine's own work for the other 7 streams, ~5 % by §8 |
| The shaper at the streams' own rate + 1 % | are the packets ~124 µs apart? (§8) |
| `ptp4l`'s log | does the clock stay as good? |

**Checked before the board:** this PC holds 64,000 packets a second to the VM (measured there: 64,015). The whole sequence ran in a private network on the VM with a stand-in for the Mac's stream, no faults. The wrapper restores everything, with stand-in commands. `tools/test_avb_load.py`: 8 tests. **Not tried yet:** the two interrupt settings, which the VM doesn't allow without root; if the board refuses them, the test says so and stops.

## 10. E2b results (board, 2026-12-21, the user's run)

**Packets from the PC** (% of one core, driver and kernel, no engine):

| Streams' worth | 1 | 2 | 4 | 8 | 8, bunched |
|---|---|---|---|---|---|
| An interrupt each | 17.4 | 32.4 | 60.3 | 87.8 | 65.4 |
| **Grouped, every 250 µs** | **9.6** | **15.4** | **26.8** | **50.8** | **51.2** |
| Every 500 µs | 8.8 | 15.5 | 26.1 | 49.3 | 49.0 |
| Every 1000 µs | 8.9 | 14.1 | 25.1 | 47.7 | 47.9 |

- **Correction (from the board's own settings, read afterwards):** the driver already groups interrupts for 20 µs by default. §8 was measured that way, so its "raises its own interrupt" for each packet holds only while packets are further apart than that, as one stream's are. The first row here had grouping switched off altogether, which is *not* how the board runs. What today's setting costs is in §11.
- **Grouping works on this driver** and nearly halves the cost. 250 µs is enough; waiting longer gains almost nothing. The chip's interrupts fall from up to 28,600 a second to about 15.
- **gPTP doesn't notice:** 2–3 ns rms in all nine log lines, during the test and before it.

**Sending 8 streams at exactly their own rate:** 121.7 % with an interrupt each (evenly spaced packets share none), **57.3 % grouped**: cheaper than any row in §8. On the wire: 123.8 µs in the middle, for 1 and for 8 streams, as calculated (99 in 100 within 149 and 240 µs).

**8 + 8, added up:** receiving 51 (driver and kernel) + 6 to 21 (the engine, and what the kernel does for it: §8's virtual cable, partly the same work) + sending 57 = **about 115–130 %, against today's ~675 %. That is the 125 % target.**

**Not measured: everything at once.** The Mac's stream wasn't arriving, so those columns stayed empty. Done in §11.

**A fault (it happened again: §11): AVB audio from the Mac didn't come back after E2** (the user, 2026-12-21). `avb-bench.sh` said "Restored", having checked only that the bridge ran. From `tools/avb_diag.py` (seconds since the board's boot):

| Time | What |
|---|---|
| 4,654 | The Mac's stream stops, long before any of these tests. Silent for 58 minutes |
| 8,126–8,139 | The Mac disconnects and connects the board again: audio is back within 10 s |
| 8,175–8,247 | E2. The bridge is stopped, so the Mac gets no stream from the board for 72 s. The Mac's own stream still arrives in E2's last part |
| 8,247 on | The bridge runs again and sends 8,000 packets/s. From the Mac: nothing, but for ~180 frames around 8,320 |
| ~9,790 | The check: **no packet of the Mac's stream reaches the port**, even listening to everything. The binding, both reservations (talker advertised, listener ready) and the board's address filter are in place |

- **So the stream ends before the board:** the Mac isn't sending it, or the switch isn't passing it on. Nothing on the board refuses it.
- **Not known:** which of the two, and whether E2 caused it. The timing points at E2. The likely trigger is the 72 s without a stream from the board: the Mac may stop its AVB device when its input disappears. Not shown.
- **What helps:** disconnecting and reconnecting the board on the Mac did at 8,126 s.
- **For E3:** a stream of ours must not pause when something else changes. Today every change restarts the bridge, and both directions with it.

The script now refuses to start when no audio is arriving, and compares before and after.

## 11. E2b again, with the Mac's stream (board, 2026-12-21, the user's run)

**With the engine** (% of one core, kernel included):

| Interrupts | Mac alone | Mac + 7 from the PC | Sending 8 | **All at once** |
|---|---|---|---|---|
| Every 20 µs (the driver's default, today) | 21.6 | 65.1 | 72.1 | 129.6 |
| Every 125 µs | 11.8 | 55.0 | 60.2 | 118.3 |
| **Every 250 µs** | **10.9** | **53.2** | **58.4** | **115.5** |
| Every 500 µs | 9.6 | 54.6 | 57.1 | 113.4 |

- **8 + 8 fits: 115.5 %, measured in one go**, about 120 % with the engine's own work for the seven streams it didn't unpack here (~5 %, §8). The target was 125 %; today's bridge would need ~675 %.
- **Grouping gains less than §10 suggested** against the driver's default: 14 points at full load, but half the cost for one stream (21.6 to 10.9), which is what E3 starts with. **250 µs it is.**
- Packets only, at the default: 21.3 / 38.6 / 43.9 / 60.9 % for 1 / 2 / 4 / 8 streams' worth; at 250 µs 10.1 / 15.6 / 28.8 / 50.6.
- Spacing on the wire 123.8 µs again; gPTP 2–3 ns rms throughout.

**The Mac stopped sending again.** 48,000 frames/s before the test, 0 after; disabling and enabling the board in the Mac's Network Device Browser brought it back (the user). What the two runs have in common:

- The Mac's stream **survives the pause itself**: it was still there when measured about a minute after the bridge had stopped, in both runs.
- It is gone by the first log lines after the bridge starts again. So it ends **when our stream comes back, or at a time limit shortly before that**. These runs can't tell the two apart.
- The Mac's device has needed the same cure before: on 2026-10-17, after a period of bad timestamps, it recovered only by being disabled and enabled (`hardening_status_2026-10-10.md`).
- Not shown: that it's the Mac and not the switch. A reconnect on the Mac renews both.

**What E3 has to do about it:**

1. Our stream runs from start to stop without a pause: silence when there is no audio, and no restart when the Mac connects, disconnects or changes a format on the receiving side.
2. A restart of the engine itself (a crash, an update) still makes a gap. How long a gap the Mac tolerates is one bench check of E3: gaps of 1, 5 and 30 s, watching the Mac's stream in between, stopping at the first one it doesn't survive.

## 12. E3: the engine in place of the bridge (built 2026-12-21, not yet on the board)

**How it works now:**

| Part | What it does |
|---|---|
| `fpgamixer-avb-engine` | runs from boot; two real-time threads, one wake-up per 2 ms each; reads what to receive and send from `/run/fpgamixer/avb-streams` and looks for changes every 100 ms |
| `avb_net.py` (at boot) | network set-up as before, interrupts grouped at 250 µs, and a first stream table **with nothing to send** |
| `avb_entityd.py` | once the network clock is right: hands the spacing to the network chip and puts our stream in the table. On every connection or format change: a new table. It restarts nothing |
| Kernel | one flag, `MACB_CAPS_TC` for the ZynqMP (`0002-net-macb-zynqmp-hardware-shaper.patch`). Without it the kernel's own shaper stays in use and the log says so |

**When our stream pauses, and when not:**

| Event | Our stream to the Mac |
|---|---|
| The Mac connects, disconnects or changes the format of what it sends | goes on |
| No audio from the mixer, or the FPGA link restarts | goes on, silent |
| `avb_entityd` restarts | goes on |
| A bad stream table | goes on with the last good one; logged |
| The format of what we send changes | goes on in the new format, packet numbers unbroken |
| The engine crashes | about a second's gap (systemd restarts it) |
| Boot, before the clock is right | hasn't begun |

**Two decisions made while building:**

- **Nothing is sent until the clock is right** (gPTP `SLAVE`, or `MASTER` for about 15 s). Timestamps from a wrong clock are what the Mac failed to recover from on 2026-10-17.
- **The first 128 ms after a start are silent on the wire.** The engine works out the audio clock from its own wake-ups; a late first one would put the first timestamps up to a millisecond off, and correcting that would be a click at the receiver.

**Delay**, network to core: the sender's presentation time, plus `rx_margin_us` (500 µs) and the 2-block queue (4 ms). Core to network: one block (2 ms) and the transit time the Mac asks for.

**To go back** to the bridge until the next boot, or to compare the two (each start pauses our stream):

```bash
sudo systemctl start fpgamixer-avb-bridge
```

**Tests** (`run_tests.sh`, about 15 s on the VM): the packet and timing code, the table parser, the ALSA side against a made-up sound card with its own clock, 1–16 streams over a virtual cable, and 13 cases with two whole engines connected to each other: connection and format changes, the other end dying, bad tables, an audio clock 200 ppm off, the FPGA link lost and dead, and the real `avb_net.py` making the table and the shaper. All pass, and all 71 deliberate faults planted by `mutate_avb.py` are caught. Three got past the tests at first and the tests were extended: joining the stream's address on the network chip (a virtual cable carries everything, so nothing showed), restarting a silent FPGA link, and a break of that link counted as a clock jump.

## 13. E3: the image and its bench

**The image:** `build/sd/e3-avbengine-20261221.wic.xz`, 109,422,428 bytes, MD5 `24a56cf57d64dbc32d6e37b6c69df981`, the same on both ends, `xz -t` OK. 15,126 tasks, all succeeded.

**What is in it:** `tc1`'s FPGA design, unchanged; the AVB engine, service and settings of §12; the shaper patch in the kernel; and the clock and `msrp.py` fixes of `avb_switch_status_2026-12-18.md`, which until now were a drop-in on the card or in the repo only.

**The mixer server is the released one** (`mixer_hw.py`, `mixer_inserts.py`, `mixer_meters.py`, `osc_mixer_server.py` as at `a1614d1`, the same as on the `tc1` card), not this branch's. The branch has the unfinished dynamics server, which needs `mixer_dyn.py`; the image recipe doesn't install that yet, so the server wouldn't start. Until dynamics step C is finished, every image has to be built this way. Hence the image's `VERSION`, `d99dedc-dirty`: that commit, the uncommitted E3 work, and those four files.

**Checked inside the `.wic`:** `boot.bin` carries `tc1`'s bitstream; the kernel is the patched one; the AVB and server files match their sources byte for byte; the engine starts at boot and the old bridge is installed but doesn't.

**The bench** (the user; about 20 minutes). Use a **second SD card** and keep the `tc1` card untouched: going back is swapping the card. A new card starts blank, so store the mix from the app first.

1. **Flash, boot, connect the Mac.** Full power-off after flashing, then forget the old card's SSH key:
   ```powershell
   ssh-keygen -R 10.0.0.2
   ```
2. **Audio both ways with the Mac**, by ear or by the app's meters.
3. **The state of everything AVB** (~15 s):
   ```powershell
   scp tools/avb_diag.py tools/avb_gap.py amd-edf@10.0.0.2:
   ```
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo python3 avb_diag.py'
   ```
   Expected: `sending; packets spaced by the network chip`, `offload 1`, 8000 packets each way.
4. **Disconnect and reconnect the board on the Mac**, play again. Audio has to come back by itself.
5. **How long a gap the Mac tolerates** (~70 s, the Mac playing; it may stop, and then needs the reconnect):
   ```powershell
   ssh -t amd-edf@10.0.0.2 'sudo python3 avb_gap.py'
   ```

| Result of step 5 | Then |
|---|---|
| Survives 30 s | a crash or an update of the engine does no harm |
| Stops after 5 or 30 s | the engine's one-second restart is fine; an update needs a reconnect |
| Stops after 1 s | even a crash needs a reconnect: look for the cause on the Mac's side |

## 14. E3 bench results (board, 2026-12-21, the user's run)

**Steps 1–3 pass.** The engine started at boot, sent nothing until gPTP was `SLAVE` (31 s after boot), then sent with the network chip spacing the packets (`offload 1`, idleslope 15902). When the Mac connected, it took the new stream and format without a restart: our stream went on. The Mac's stream arrived at 8005 packets/s, and the switch reports both reservations `ready`. Interrupt grouping is 250 µs as set.

**Step 5, the gaps:**

| Our stream paused | The Mac's packets per second, during the pause | after ours is back |
|---|---|---|
| 1 s | 8000 | 1800, 100, 2800, then 8000: it nearly stopped, then recovered |
| 5 s | 8000 throughout | 700, then 0: **stopped** |

**What this says:** the Mac's sending depends on **our** stream, and it breaks **when our stream comes back**, not while it is away; the longer the pause, the worse. This matches §11 (there, too, the Mac's stream was still there during the pause). The likeliest reason is the design itself: the board is the media clock master (U-decision), so the Mac's AVB device takes its audio clock from the stream we send. When that stream returns after a pause, the Mac's clock has to lock again, and its audio device restarts or gives up. Not yet confirmed on the Mac (its clock source setting).

**What follows for the engine:**
- A pause of about a second is survivable; 5 s isn't. A crash with systemd's 1 s restart is borderline; an update of the engine needs a reconnect on the Mac.
- So anything that stops the engine has to be rare, and a restart has to be as short as possible.

**Afterwards the Mac didn't send again,** also after being disabled and enabled in its Network Device Browser (the user; the board saw it reconnect at 355 s under the bridge and at 457 s under the engine). The board's side was right both times: the engine sending at 48,000 frames/s, the new stream in its table and joined, both reservations `ready` at the switch. But **no packets arrived at all**. So the Mac wasn't sending.

**What brought it back:** not the Mac's sound output (it was still set to the board). Unplugging a network cable and plugging it back in did (the user), after which everything worked. A cable renews the link's whole state: the switch's reservations and forwarding for that port, gPTP, and the Mac's network side. A reconnect in the Network Device Browser renews only the AVDECC connection. So whatever stays wedged after a gap lives below AVDECC. **It was the Mac's cable** (the user), so the switch's port to the board kept its state: the wedge is in the Mac's AVB network side (or the switch's port to the Mac). The board needed nothing.

**The cure, for now:** after the Mac stops sending, unplug the Mac's network cable for a moment. A reconnect in the Network Device Browser isn't enough.

**One fault of ours, fixed in the repo** (next image): going back from the bridge to the engine, the engine opened the link's sound card before the bridge had let go of it ("Device or resource busy") and started only on systemd's retry a second later. Its unit is now ordered after the bridge's, so the bridge stops first.
