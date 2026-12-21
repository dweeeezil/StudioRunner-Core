// SPDX-License-Identifier: MIT
/*
 * aaf.h: IEEE 1722 AAF PCM packets, as the AVB engine sends and receives
 * them (docs/avb_engine_proposal_2026-12-21.md). Packet layout and sample
 * conversion only: no sockets, no clock, no ALSA. Unit tests: test_avb.c.
 *
 * One packet is a 24-byte header and AAF_FRAMES frames of big-endian audio
 * (class A at 48 kHz: 6 frames, 8,000 packets a second). Two formats:
 * INT_24BIT, and INT_32BIT with the 24 bits on top (Milan's base format).
 * On our side a sample is an int32_t holding 24-bit audio (the S24_LE layout
 * of the link cards); on the way out the top byte is not looked at.
 */
#ifndef AAF_H
#define AAF_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define AAF_HDR      24
#define AAF_FRAMES   6
#define AAF_PDU_NS   125000             /* 6 frames at 48 kHz, exact */
#define AAF_MAX_CH   8
#define AAF_MAX_PDU  (AAF_HDR + AAF_FRAMES * AAF_MAX_CH * 4)

/* the values of the header's format field */
enum aaf_format { AAF_INT32 = 2, AAF_INT24 = 3 };

static inline unsigned int aaf_sample_bytes(enum aaf_format f)
{
	return f == AAF_INT24 ? 3 : 4;
}

static inline size_t aaf_pdu_bytes(enum aaf_format f, unsigned int channels)
{
	return AAF_HDR + (size_t)AAF_FRAMES * channels * aaf_sample_bytes(f);
}

/* A stream's header with sequence number and timestamp 0. */
void aaf_header(uint8_t h[AAF_HDR], uint64_t stream_id, enum aaf_format f,
		unsigned int channels);

static inline void aaf_stamp(uint8_t *h, uint8_t seq, uint32_t ptime)
{
	uint32_t be = __builtin_bswap32(ptime);
	h[2] = seq;
	memcpy(h + 12, &be, 4);
}

static inline uint64_t aaf_stream_id(const uint8_t *h)
{
	uint64_t be;
	memcpy(&be, h + 4, 8);
	return __builtin_bswap64(be);
}

static inline uint32_t aaf_ptime(const uint8_t *h)
{
	uint32_t be;
	memcpy(&be, h + 12, 4);
	return __builtin_bswap32(be);
}

static inline uint8_t aaf_seq(const uint8_t *h) { return h[2]; }

/* The timestamp field is valid (tv) and the talker's clock isn't in doubt (tu). */
static inline int aaf_ptime_ok(const uint8_t *h) { return (h[1] & 1) && !(h[3] & 1); }

/*
 * A packet of the stream `want` (made by aaf_header) describes? Everything
 * that changes how the audio is read is compared; the bit depth is not: the
 * top 24 bits are the right ones to take whatever it says.
 */
int aaf_matches(const uint8_t *h, size_t len, const uint8_t want[AAF_HDR]);

/* `frames` frames of `channels` samples. pack reads from an interleaved
 * buffer whose frames are `stride` samples apart; unpack writes them
 * contiguous. */
void aaf_pack(uint8_t *out, const int32_t *in, unsigned int stride,
	      unsigned int channels, unsigned int frames, enum aaf_format f);
void aaf_unpack(int32_t *out, const uint8_t *in, unsigned int channels,
		unsigned int frames, enum aaf_format f);

#endif
