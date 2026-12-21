// SPDX-License-Identifier: MIT
/*
 * bridge_rate_poly: a bridge_rate (bridge_core.h) of our own, a polyphase
 * windowed-sinc resampler for ratios close to 1 (the USB host front door's
 * clocks differ by a few hundred ppm). PROTOTYPE for the D0 benchmark
 * (docs/discovery_proposal_2026-12-15.md sec. 12.2): not used by any bridge.
 *
 * Why it can be cheap with many channels: the filter for an output frame
 * depends only on that frame's position between input frames, not on the
 * channel. It is computed once per output frame (taps multiply-adds, from a
 * table of `phases` + 1 rows, interpolated linearly between the two nearest
 * rows), then applied to every channel: per channel the cost is `taps`
 * multiply-adds over contiguous interleaved samples, which the compiler turns
 * into NEON.
 *
 * Ratio convention as libsamplerate's: out frames = in frames x ratio.
 * A ratio change applies from the next block; the position between input
 * frames stays continuous, so a change is a tiny change of pitch, never a step.
 *
 *   struct rate_poly rp = { .name = "A" };          (defaults: 64 taps, 256 phases)
 *   struct bridge_rate r = RATE_POLY_OPS(&rp);
 */
#ifndef BRIDGE_RATE_POLY_H
#define BRIDGE_RATE_POLY_H

#include "bridge_core.h"

#define RATE_POLY_TAPS   64     /* even */
#define RATE_POLY_PHASES 256
#define RATE_POLY_CUTOFF 0.90   /* of the input Nyquist frequency */
#define RATE_POLY_BETA   9.0    /* Kaiser window */

struct rate_poly {
	const char *name;           /* for the log */
	unsigned int taps;          /* 0: RATE_POLY_TAPS */
	unsigned int phases;        /* 0: RATE_POLY_PHASES */
	double cutoff;              /* 0: RATE_POLY_CUTOFF */
	double beta;                /* 0: RATE_POLY_BETA */
	/* internal */
	unsigned int channels;
	double ratio;
	double t;                   /* next output's position in buf, in input frames */
	float *table;               /* (phases + 1) rows of taps */
	float *buf;                 /* input frames, interleaved */
	long len, cap;              /* frames in buf, frames it holds */
	float *coef, *acc;
	long frames_in, frames_out;
};

int  rate_poly_start(void *ctx, unsigned int channels);
long rate_poly_process(void *ctx, const int32_t *in, long n_in, int32_t *out, long max_out);
void rate_poly_set_ratio(void *ctx, double ratio);
void rate_poly_describe(void *ctx, char *buf, size_t n);
void rate_poly_stop(void *ctx);

#define RATE_POLY_OPS(rp) { (rp), rate_poly_start, rate_poly_process, rate_poly_set_ratio, \
			    rate_poly_describe, rate_poly_stop }

#define RATE_POLY_SCALE 8388608.0f  /* 24-bit int <-> float in [-1, 1) */

#endif
