// SPDX-License-Identifier: MIT
/* aaf.c: see aaf.h. */
#include "aaf.h"

#ifdef __ARM_NEON
#include <arm_neon.h>
#endif

#define SUBTYPE_AAF 0x02
#define NSR_48K     5

void aaf_header(uint8_t h[AAF_HDR], uint64_t stream_id, enum aaf_format f,
		unsigned int channels)
{
	unsigned int len = aaf_pdu_bytes(f, channels) - AAF_HDR;
	uint64_t be = __builtin_bswap64(stream_id);

	memset(h, 0, AAF_HDR);
	h[0] = SUBTYPE_AAF;
	h[1] = 0x81;                            /* stream ID valid, timestamp valid */
	memcpy(h + 4, &be, 8);
	h[16] = f;
	h[17] = NSR_48K << 4 | (channels >> 8 & 3);
	h[18] = channels;
	h[19] = 24;                             /* significant bits, either format */
	h[20] = len >> 8;
	h[21] = len;
	/* h[22]: sp 0 (every packet has a timestamp), evt 0 */
}

int aaf_matches(const uint8_t *h, size_t len, const uint8_t want[AAF_HDR])
{
	/* subtype; sv and version | format; rate; channels; (bit depth); length; sp */
	static const uint8_t mask[8] = { 0xFF, 0xF3, 0xFF, 0x00, 0xFF, 0xFF, 0x10, 0x00 };
	uint64_t a, b, m;

	if (len < AAF_HDR || h[0] != want[0] || (h[1] & 0xF0) != (want[1] & 0xF0))
		return 0;
	memcpy(&a, h + 16, 8);
	memcpy(&b, want + 16, 8);
	memcpy(&m, mask, 8);
	if ((a ^ b) & m)
		return 0;
	return len >= AAF_HDR + ((size_t)want[20] << 8 | want[21]);
}

static inline void pack32(uint8_t *out, const int32_t *in, unsigned int n)
{
	for (unsigned int i = 0; i < n; i++) {
		uint32_t v = __builtin_bswap32((uint32_t)in[i] << 8);
		memcpy(out + 4 * i, &v, 4);
	}
}

static inline void unpack32(int32_t *out, const uint8_t *in, unsigned int n)
{
	for (unsigned int i = 0; i < n; i++) {
		uint32_t v;
		memcpy(&v, in + 4 * i, 4);
		out[i] = (int32_t)__builtin_bswap32(v) >> 8;
	}
}

static inline void pack24(uint8_t *out, const int32_t *in, unsigned int n)
{
	unsigned int i = 0;
#ifdef __ARM_NEON
	static const uint8_t t[16] = { 2, 1, 0, 6, 5, 4, 10, 9, 8, 14, 13, 12,
				       255, 255, 255, 255 };
	const uint8x16_t tbl = vld1q_u8(t);
	for (; i + 4 <= n; i += 4, out += 12) {
		uint8x16_t v = vqtbl1q_u8(vreinterpretq_u8_s32(vld1q_s32(in + i)), tbl);
		uint32_t hi = vgetq_lane_u32(vreinterpretq_u32_u8(v), 2);
		vst1_u8(out, vget_low_u8(v));
		memcpy(out + 8, &hi, 4);
	}
#endif
	for (; i < n; i++, out += 3) {
		out[0] = (uint8_t)(in[i] >> 16);
		out[1] = (uint8_t)(in[i] >> 8);
		out[2] = (uint8_t)in[i];
	}
}

static inline void unpack24(int32_t *out, const uint8_t *in, unsigned int n)
{
	unsigned int i = 0;
#ifdef __ARM_NEON
	/* to the top of each word, then an arithmetic shift down */
	static const uint8_t t[16] = { 255, 2, 1, 0, 255, 5, 4, 3, 255, 8, 7, 6,
				       255, 11, 10, 9 };
	const uint8x16_t tbl = vld1q_u8(t);
	for (; i + 4 <= n; i += 4, in += 12) {
		uint32_t hi;
		memcpy(&hi, in + 8, 4);         /* 12 bytes: never past the payload */
		uint8x16_t v = vreinterpretq_u8_u32(vsetq_lane_u32(hi,
			vreinterpretq_u32_u8(vcombine_u8(vld1_u8(in), vdup_n_u8(0))), 2));
		vst1q_s32(out + i, vshrq_n_s32(vreinterpretq_s32_u8(vqtbl1q_u8(v, tbl)), 8));
	}
#endif
	for (; i < n; i++, in += 3) {
		uint32_t v = (uint32_t)in[0] << 16 | (uint32_t)in[1] << 8 | in[2];
		out[i] = (int32_t)(v << 8) >> 8;
	}
}

void aaf_pack(uint8_t *out, const int32_t *in, unsigned int stride,
	      unsigned int channels, unsigned int frames, enum aaf_format f)
{
	const unsigned int bytes = channels * aaf_sample_bytes(f);

	for (; frames--; in += stride, out += bytes) {
		if (f == AAF_INT24)
			pack24(out, in, channels);
		else
			pack32(out, in, channels);
	}
}

void aaf_unpack(int32_t *out, const uint8_t *in, unsigned int channels,
		unsigned int frames, enum aaf_format f)
{
	if (f == AAF_INT24)
		unpack24(out, in, channels * frames);
	else
		unpack32(out, in, channels * frames);
}
