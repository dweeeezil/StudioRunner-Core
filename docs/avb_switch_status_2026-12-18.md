# AVB through a switch: status, 2026-12-18

**Question:** AVB audio between the board and the Mac worked on a direct cable (2026-09-30, `phase10_status_2026-09-29.md` §13–14). Behind a managed AVB switch (Netgear M4250-9G1F-PoE+, "Audio Video AVB" template), discovery and control work but no audio flows in either direction. Why?

**Answer:** the board's AVB timestamps were **37 s ahead of gPTP time**. The switch is now the grandmaster and announces a UTC offset of 0, marked not valid; `phc2sys` used it anyway, and the AAF plugin assumes 37. gPTP sync, the reservations and the VLAN were all fine.

**State (2026-12-21): fixed.** After a full power-off start through the switch, audio plays **in both directions** (user, by ear). The fix (§4) is in the repo's `fpgamixer-phc2sys.service` and on the bench card as a drop-in; **no image has it yet**, so a reflash with an older image brings the fault back. Image on the board: `tc1-timecode-20261119`, as last recorded.

## 1. What was ruled out

| Suspect | Evidence | Verdict |
|---|---|---|
| gPTP | `portState SLAVE`, `asCapable 1`, peer delay 294 ns, the switch is grandmaster (priority1 248; ours is 250) | fine |
| Reservations (MSRP) | a 12 s capture decoded with `tools/msrp.py`: the switch declares the Mac's **Talker Advertise** (not Failed; latency 150,683 ns) and the Mac's **Listener Ready** for our stream; its `In` events show it has registered our Talker Advertise and our Listener Ready | fine |
| Class and VLAN | the switch's Domain: class A, priority 3, VID 2 | matches |
| The streams reach the other side | the Mac's AAF frames arrive on `end0` (VLAN 2, PCP 3), ours leave at 48,000 frames/s | Mac → board frames arrive; board → Mac was only seen leaving |

## 2. The cause, measured

`avtp_timestamp` is the low 32 bits of the presentation time in ns. From a capture (its times are the system clock, which was 5 ns from the PHC):

| Frames | timestamp − gPTP time | Expected |
|---|---|---|
| From the Mac (3) | +1.92 … +1.97 ms | about +2 ms |
| From the board (3) | **+37 s** + 1.44 … 1.51 ms (mod 2^32 ns) | a few ms |

- `pmc GET TIME_PROPERTIES_DATA_SET`: `currentUtcOffset 0`, `currentUtcOffsetValid 0`, `ptpTimescale 1`.
- `phc_ctl end0 cmp`: **−5 ns** between the PHC and `CLOCK_REALTIME`. It has to be 37 s: the AAF plugin hard-codes TAI − UTC = 37 s, and `avb_net` sets the kernel's TAI offset to 37, so `CLOCK_TAI` equals gPTP time only if `CLOCK_REALTIME` is 37 s behind it.
- linuxptp 4.4 `pmc_agent.c`, `pmc_agent_query_utc_offset()`: with `PTP_TIMESCALE` set, `sync_offset = currentUtcOffset`, **whether or not the valid flag is set**.
- Effect in the bridge: `A net->core` 0 frames/s with about 123 capture xruns/s (frames arrive, all mistimed); `B core->net` a clean 48,000 frames/s, all stamped 37 s late, so the Mac can't play them.

On the direct cable there was no switch to announce 0. Audio worked then, so the gap must have been 37 s (not measured at the time).

## 3. The bench fix (2026-12-18)

A temporary drop-in in `/run/systemd/system/fpgamixer-phc2sys.service.d/` (gone after a reboot), replacing `phc2sys -a -rr` with:

```
/usr/sbin/phc2sys -s end0 -c CLOCK_REALTIME -O -37 -w -f /etc/fpgamixer/gptp.cfg
```

Result: the gap is **−37,000,000,028 ns**, the bridge saw one clock step and its capture xruns stopped climbing, and **audio plays** (user, by ear). `A net->core` still read 0 frames/s in the last log taken, within about a minute of the restart; a 48,000 reading, and which directions were heard, aren't recorded yet.

## 4. The permanent form

**A plain −37 isn't enough.** The kernel refuses to set `CLOCK_REALTIME` earlier than `CLOCK_MONOTONIC` (the uptime): `kernel/time/timekeeping.c`, `do_settimeofday64()` and `__timekeeping_inject_offset()`, `-EINVAL`. The switch's gPTP time looks like seconds since its own boot (1,753 s in the capture, at a board uptime of about 820 s). So if the switch restarts while the board runs, or both are powered on together, gPTP time − 37 s is less than the uptime, `phc2sys` can't step the clock, and AVB is silent until the board reboots. (Derived from the source; not seen yet. The old `-a -rr` has the same problem.)

**Use an offset the timestamps can't see.** They hold 32 bits of ns, so adding a whole number of 2^32 ns to the board's AVB clock changes nothing on the wire. 2^25 s (33,554,432 s, about 388 days) is exactly 7,812,500 × 2^32 ns. So:

```
-O 33554395        # 2^25 s − 37 s
```

- `CLOCK_TAI` = gPTP time + 2^25 s: the same timestamps, and the system clock stays ahead of the uptime for the first 388 days.
- It holds whatever any grandmaster announces, so no linuxptp patch is needed: one line in `fpgamixer-phc2sys.service`.
- With `-s end0` the system clock always follows the PHC. If the board is grandmaster, the PHC runs free and the system clock follows it, so the AAF timer and `mclk` stay locked to each other (the reason for `-rr`, decision A8 in `phase9_status_2026-09-26.md`).
- **Cost:** the board's date is about 388 days ahead of the grandmaster's. With this switch it is wrong either way (January 1970).

**To bench:** audio both ways with the new offset; then **restart the switch** with the board left running, and see audio come back; then a clean start of everything together.

## 5. Found on the way: three faults in `tools/msrp.py` (fixed 2026-12-21, not on the board yet)

None of these blocked audio. Fixed in the repo with unit tests; they reach the board with the next image.

| Fault | Fix |
|---|---|
| **A format change sent Join (new value) and Leave (old value) for the same stream ID in one PDU.** A bridge may withdraw or fail the stream; on the bench it recovered at the next Join. Unbinding and rebinding the listener to the same stream before the next PDU did the same | The Leave goes out alone; the changed Talker Advertise joins **2 s later** (`TALKER_GAP_S`; MRP's LeaveTime is up to 1 s, *from memory of 802.1Q*). A value never sent, or changed back before a PDU, sends no Leave; a listener rebound to the same stream just stays joined |
| **A Talker Failed that followed a Talker Advertise wasn't logged**, so a refused reservation could be invisible in the journal | Every change between accepted and refused, or of the failure code, is logged once, with the code and the bridge that refused: `msrp: talker … FAILED code N at bridge …`. A Leave of the one kind no longer removes a registration of the other (a bridge swaps them in one PDU) |
| **`In` and `Mt` were read as a declaration and a withdrawal.** They tell what the sender has registered, so our own stream was listed as the switch's | Only New, JoinIn and JoinMt register; only Lv withdraws |

**Effect to expect:** when a controller changes our output stream's format, the switch has no reservation for it for 2–3 s, so board → Mac audio starts that much later. It happens when the Mac first connects after a board restart (24-bit → 32-bit), not on every connect.

**Checks:** `test_msrp` 19 tests (10 new; 8 of them failed on the old code), one of them on the switch's real PDU from §1; the AVB test files together 81/81; 13 mutants (`scripts/mutants/msrp.json`), all caught. **Not run on the board or against the switch.**

**Still open:** if `avb_entityd` alone restarts, it declares the default format again without a Leave for the format it declared before. Our listener declares Ready even when the talker it wants is Failed (a bridge handles that case itself). `decode()` counts up a Domain's later values wrongly (nothing uses them).

## 6. Bench log

- **2026-12-18, switch restart with the §4 offset set on the board: FAIL, cause open.** The controller reconnects (OSC), but the board isn't in the Mac's Network Device Browser. From the bridge and `phc2sys` journal a few minutes after:
  - The board's date reads Jan 24 (1971), so the new offset is in force. Its PHC reads 2,715 s: it ran on from before the restart (1,753 s in the earlier capture) and **wasn't reset to a freshly booted switch's time**. The bridge counted no second clock step. So the board is probably not following the switch any more; `ptp4l`'s own log isn't read yet. First to check: whether the switch's AVB settings survived its restart.
  - `A net->core` is at 0 frames/s with its xruns frozen at 52, with one clock step counted (the change of offset). The §3 log shows the same pattern after a step. Whether the Mac was sending at the time isn't known. To check: whether direction A recovers from a clock step without a re-tick.
- **2026-12-18, after that restart: the switch no longer answers at its configured management address** (no ARP reply, and no web port open, from the PC), while the PC, Mac and board still reach each other through it. The user may not have saved its configuration before the restart, so it has probably come back with its old settings, **AVB off included**. That would explain the missing AVB device, and it means the restart test **hasn't tested the offset yet**: repeat it once the settings are restored and saved.
- **2026-12-18, switch settings restored and saved, power pulled: AVB comes back** (user). So the two entries above were the lost switch configuration, not the clock. Not recorded: whether the board lost power too (its `/run` drop-in would then be gone, leaving the old `-a -rr`), and audio in each direction afterwards.
- **2026-12-18, the §4 line went into `fpgamixer-phc2sys.service`** (repo only), with the notes in `avb_net.py` corrected; 40 unit tests pass (`test_avb_net`, `test_msrp`, `test_aaf_check`; none covers the unit file). Until the next image, the card needs it as a drop-in in `/etc/systemd/system/fpgamixer-phc2sys.service.d/`.
- **2026-12-21: PASS, a full power-off start: audio in both directions** (user, by ear). The steps given were: the §4 line as a drop-in on the card, switch and board powered on together, no re-tick. With the old `-a -rr` this switch gives silence (§2), so the new offset was in force. **Not recorded:** the measured clock gap, the bridge's frame counters (`A net->core` has not yet been seen at 48,000 frames/s in a log), and a restart of the switch alone while the board streams.
- **2026-12-21: the three `msrp.py` faults fixed** (§5), repo only; to check on the next image: the Mac connects after a board restart, audio both ways, and the entity's journal shows the Leave's gap as a short delay, not a `FAILED`.
