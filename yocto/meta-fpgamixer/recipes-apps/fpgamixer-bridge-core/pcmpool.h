// SPDX-License-Identifier: MIT
/*
 * pcmpool: the Linux half of the port pool (D3, discovery proposal sec.
 * 15.4; the rings' rules are docs/architecture_modules.md sec. 2.3).
 *
 * The PL's pcm_pool_link moves P ports each way between the core and two
 * rings in DDR, R frames each. A ring frame is 256 slots of int32 (1 KB);
 * slot p is port p, a little-endian int32 holding the 24-bit sample
 * sign-extended. The PL counts frames (strobes, 32 bits) and says, in its
 * status window `poolstat`:
 *   RX_NEXT  the next frame it will fetch from the ring INTO the core. It
 *            zeroes each frame after fetching it, so a frame nobody wrote
 *            is silence;
 *   TX_LAST  the last frame it finished writing to the ring OUT of the core.
 * A bridge writes frame g only while RX_NEXT < g - 1 and g < RX_NEXT + R,
 * and reads frame g once TX_LAST >= g (and before the PL comes round again).
 * Each bridge writes and reads only its own ports' slots, so nothing has to
 * coordinate the bridges, and every device is aligned to the sample.
 *
 * Who provides it:
 *   /dev/fpgamixer-pool   the driver (fpgamixer-pool, recipes-kernel): mmap
 *                         of the status window and both rings, read()/poll()
 *                         for the PL's interrupt (every K frames);
 *   sim:PATH              the simulated pool (pcmpool_sim.c), a process that
 *                         plays the PL over a file with the same layout, for
 *                         the tests on a PC.
 * A pool is opened per thread (one per direction): the frame counters are
 * unwrapped to 64 bits per handle, without locks.
 */
#ifndef PCMPOOL_H
#define PCMPOOL_H

#include <stdint.h>

#define POOL_DEV        "/dev/fpgamixer-pool"
#define POOL_ENV        "FPGAMIXER_POOL"   /* overrides POOL_DEV (the tests: sim:PATH) */
#define POOL_SLOTS      256                /* int32 slots per ring frame (1 KB) */
#define POOL_RATE       48000
#define POOL_LEAD       2                  /* the PL fetches frame f + 2 on strobe f */

/* mmap offsets: the driver's, and the simulated pool's file layout */
#define POOL_MAP_STATUS 0x0000000ul        /* poolstat, 4 KB, read-only */
#define POOL_MAP_RX     0x1000000ul        /* the ring into the core, R KB, read/write */
#define POOL_MAP_TX     0x2000000ul        /* the ring out of the core, R KB, read-only */
#define POOL_STATUS_LEN 0x1000ul

/* poolstat (src/rtl/pcm_pool_regs_axil.sv), byte offsets */
#define POOL_ID          0x000
#define POOL_CONFIG      0x004             /* [31:24] LEAD, [23:16] log2 frame bytes, [15:0] P */
#define POOL_FRAMES      0x104
#define POOL_RX_NEXT     0x108
#define POOL_TX_LAST     0x10C
#define POOL_IRQS        0x110
#define POOL_RX_FETCHED  0x114
#define POOL_RX_SKIPPED  0x118
#define POOL_RX_LATE     0x11C
#define POOL_RX_STALE    0x120
#define POOL_RX_ERRORS   0x124
#define POOL_TX_WRITTEN  0x128
#define POOL_TX_DROPPED  0x12C
#define POOL_TX_OVERRUNS 0x130
#define POOL_TX_ERRORS   0x134
#define POOL_RD_ERRORS   0x138
#define POOL_WR_ERRORS   0x13C
#define POOL_STATE       0x140             /* bit 0 enabled, bit 1 busy */
#define POOL_RING_LOG2   0x144
#define POOL_STAT_ID     0x50535001u

struct pool;

/* dev: NULL = $FPGAMIXER_POOL or POOL_DEV; "sim:PATH" = the simulated pool.
 * NULL on failure, with errno set and the reason on stderr. */
struct pool *pool_open(const char *dev);
void pool_close(struct pool *p);

unsigned int pool_ports(const struct pool *p);   /* P */
unsigned int pool_ring(const struct pool *p);    /* R, frames */

/* Readable after each interrupt (the driver) or every millisecond (the
 * simulated pool). pool_wait waits for it: 1 woken, 0 timed out, -1 error;
 * *missed (if not NULL) = the wake-ups beyond the first since the last one. */
int pool_fd(const struct pool *p);
int pool_wait(struct pool *p, int timeout_ms, unsigned int *missed);

uint32_t pool_stat(const struct pool *p, unsigned int offset);   /* one status word */

/* The PL's counters, unwrapped to 64 bits (per handle). */
int64_t pool_now(struct pool *p);      /* FRAMES */
int64_t pool_rx_next(struct pool *p);
int64_t pool_tx_last(struct pool *p);

/*
 * One direction's run of ports, first .. first + count - 1 (slots, from 0).
 * pos is the next frame it writes (to the core) or reads (from the core).
 * Samples are interleaved int32, count per frame, 24-bit audio.
 */
struct pool_block {
	struct pool *p;
	unsigned int first, count;
	int to_core;
	int64_t pos;
	long late, lost;               /* restarts: written too late / read too late */
};

/* 0, or -EINVAL if the ports don't fit. Starts like pool_restart(b, 0). */
int pool_block_init(struct pool_block *b, struct pool *p, int to_core,
		    unsigned int first, unsigned int count);

/* To the core: queue frames ahead of the PL, as pos - RX_NEXT. From the
 * core: start reading at TX_LAST + 1 (queue ignored). */
void pool_restart(struct pool_block *b, long queue);

/* To the core */
long pool_queued(struct pool_block *b);   /* pos - RX_NEXT */
/* Writes up to n frames at pos: the frames written (>= 0), -EAGAIN when the
 * ring has no room (n > 0, R ahead already), -EPIPE when pos is already too
 * late (RX_NEXT >= pos - 1: those frames would never play). */
long pool_write(struct pool_block *b, const int32_t *in, long n);
/* Skips n frames (they stay silence): for a coarse fix. */
void pool_skip(struct pool_block *b, long n);

/* From the core */
/* Frames ready to read (TX_LAST + 1 - pos), or -EPIPE if pos fell more than
 * a ring behind (the PL has written over them). */
long pool_avail(struct pool_block *b);
long pool_read(struct pool_block *b, int32_t *out, long n);   /* as pool_avail */

#endif
