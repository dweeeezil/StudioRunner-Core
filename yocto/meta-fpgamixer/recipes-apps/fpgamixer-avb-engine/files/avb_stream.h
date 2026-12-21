// SPDX-License-Identifier: MIT
/*
 * avb_stream.h: the AVB engine's timing and per-stream state
 * (docs/avb_engine_proposal_2026-12-21.md sec. 2). No sockets and no clock:
 * the time comes in as a number, so every fault can be tested exactly
 * (test_avb.c).
 *
 * Time is gPTP time in ns (the network clock, /dev/ptp0). The engine runs in
 * blocks of `period` frames, one per interrupt of the audio side, whose clock
 * (mclk) is locked to gPTP. Frames are numbered from the engine's start; the
 * timeline says when each one is.
 *
 * Received audio is placed by its presentation time, so streams from
 * different talkers line up (AE2).
 */
#ifndef AVB_STREAM_H
#define AVB_STREAM_H

#include "aaf.h"

/* ----- the timeline: block numbers <-> gPTP time ----- */

struct avb_timeline {
	unsigned int period;            /* frames per block, a multiple of 6 */
	int64_t period_ns;
	int64_t frame;                  /* the current block's first frame */
	int64_t t_ns;                   /* the current block's wake time, smoothed */
	long steps;                     /* re-anchored: the network's time jumped */
	/* internal */
	int started, ticked, settle, seen, late;
	int64_t min_phase, trim;
};

void avb_timeline_init(struct avb_timeline *tl, unsigned int period);

/*
 * Once per block, with the gPTP time just read. A wake-up can be late but not
 * early, so t_ns follows the earliest ones: slowly for drift, at once when
 * the time jumps back (or stays ahead by 1 ms for 8 blocks: jumped forward).
 * Returns 1 when it re-anchored.
 */
int avb_timeline_tick(struct avb_timeline *tl, int64_t now_ns);

/* In the first blocks after a start, a restart or a jump, t_ns goes straight to
 * every earlier wake-up. What is sent waits for the first time this ends, so
 * its timestamps are steady from the first one. */
#define AVB_SETTLE_BLOCKS 64
static inline int avb_timeline_settling(const struct avb_timeline *tl)
{
	return tl->frame < (int64_t)(AVB_SETTLE_BLOCKS - 1) * tl->period;
}

/* The audio side was restarted: the next tick starts from its own time. */
void avb_timeline_restart(struct avb_timeline *tl);

/* ----- a received stream ----- */

#define AVB_RING_FRAMES 1024            /* 21 ms, a power of two */
#define AVB_SLIP_FRAMES 4               /* re-centred when it has drifted this far */
#define AVB_SPARE_NONE  AVB_RING_FRAMES

struct avb_rx_stream {
	uint64_t id;
	uint8_t want[AAF_HDR];          /* what its packets must look like */
	enum aaf_format format;
	unsigned int channels;
	unsigned int first;             /* its first channel in the output block */

	/* counters */
	long packets, lost, late, early, bad_format, resyncs, stops;
	long slips;                     /* the resyncs that were drift: its clock is off */
	int spare;                      /* fewest frames a packet had left before its
					 * turn, since the reader reset it to AVB_SPARE_NONE */

	/* internal */
	int locked;                     /* receiving */
	uint8_t seq;                    /* the last packet's */
	int64_t frame;                  /* and its first frame's number */
	int64_t phase;                  /* the talker's offset from our frames, ns * 256 */
	int misfits, fresh, quiet;
	int32_t ring[AVB_RING_FRAMES * AAF_MAX_CH];
};

void avb_rx_init(struct avb_rx_stream *s, uint64_t id, enum aaf_format f,
		 unsigned int channels, unsigned int first);

/* One packet of this stream. `frame`, `t_ns`: the first frame of the block
 * that avb_rx_read will take next, and its time. */
void avb_rx_packet(struct avb_rx_stream *s, const uint8_t *pdu, size_t len,
		   int64_t frame, int64_t t_ns);

/* The block starting at `frame` into `out` (interleaved, `stride` channels):
 * this stream's channels only; what didn't arrive is silence. */
void avb_rx_read(struct avb_rx_stream *s, int64_t frame, unsigned int frames,
		 int32_t *out, unsigned int stride);

/* ----- a sent stream ----- */

struct avb_tx_stream {
	uint64_t id;
	uint8_t dst[6];
	uint8_t hdr[AAF_HDR];
	enum aaf_format format;
	unsigned int channels;
	unsigned int first;             /* its first channel in the input block */
	size_t bytes;                   /* of one packet */
	int64_t transit_ns;             /* presented this long after its turn */
	uint8_t seq;
};

void avb_tx_init(struct avb_tx_stream *s, uint64_t id, const uint8_t dst[6],
		 enum aaf_format f, unsigned int channels, unsigned int first);

/* The next packet, from 6 frames at `in` (the block's channel 0). */
void avb_tx_packet(struct avb_tx_stream *s, uint8_t *pdu, const int32_t *in,
		   unsigned int stride, int64_t ptime_ns);

#endif
