// SPDX-License-Identifier: MIT
/*
 * bridge_rate_poly.c: see bridge_rate_poly.h. PROTOTYPE (D0).
 *
 * The filter: h(d) = fc sinc(fc d) w(d), d in input frames, a Kaiser window w
 * over the taps' half-width, fc the cutoff as a fraction of the input
 * Nyquist frequency. Row p of the table is h at the taps' offsets for an
 * output that lies p/phases of the way from input frame n to n + 1, each row
 * scaled to a DC gain of exactly 1. Output at position t (n = floor t):
 *
 *     y = sum over k of coef[k] x[n - taps/2 + 1 + k]
 *
 * so the output lags the input by taps/2 - 1 frames plus the fraction.
 */
#include "bridge_rate_poly.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static double bessel_i0(double x)
{
	double sum = 1.0, term = 1.0;
	for (int k = 1; k < 64; k++) {
		term *= (x / (2.0 * k)) * (x / (2.0 * k));
		sum += term;
		if (term < sum * 1e-17)
			break;
	}
	return sum;
}

int rate_poly_start(void *ctx, unsigned int channels)
{
	struct rate_poly *r = ctx;
	unsigned int N, P;

	r->taps = r->taps ? r->taps : RATE_POLY_TAPS;
	r->phases = r->phases ? r->phases : RATE_POLY_PHASES;
	r->cutoff = r->cutoff > 0 ? r->cutoff : RATE_POLY_CUTOFF;
	r->beta = r->beta > 0 ? r->beta : RATE_POLY_BETA;
	r->ratio = r->ratio > 0 ? r->ratio : 1.0;
	r->channels = channels;
	N = r->taps;
	P = r->phases;
	if (N < 4 || N % 2 || channels == 0) {
		bridge_log("%s: bad taps (%u) or channels (%u)", r->name, N, channels);
		return -1;
	}

	r->table = malloc((size_t)(P + 1) * N * sizeof(float));
	r->coef = malloc(N * sizeof(float));
	r->acc = malloc(channels * sizeof(float));
	r->cap = 4096 + N;
	r->buf = calloc((size_t)r->cap * channels, sizeof(float));
	if (!r->table || !r->coef || !r->acc || !r->buf) {
		bridge_log("%s: out of memory", r->name);
		return -1;
	}

	const double half = N / 2.0, i0b = bessel_i0(r->beta), fc = r->cutoff;
	for (unsigned int p = 0; p <= P; p++) {
		double f = (double)p / P, sum = 0.0;
		double row[N];
		for (unsigned int k = 0; k < N; k++) {
			double d = (double)k - half + 1.0 - f;      /* tap offset, frames */
			double x = d / half, s, w;
			s = fabs(d) < 1e-12 ? fc : sin(M_PI * fc * d) / (M_PI * d);
			w = fabs(x) >= 1.0 ? 0.0 : bessel_i0(r->beta * sqrt(1.0 - x * x)) / i0b;
			row[k] = s * w;
			sum += row[k];
		}
		for (unsigned int k = 0; k < N; k++)
			r->table[(size_t)p * N + k] = (float)(row[k] / sum);
	}

	/* taps/2 - 1 frames of silence before the first input frame */
	r->len = N / 2 - 1;
	r->t = (double)(N / 2 - 1);
	r->frames_in = r->frames_out = 0;
	bridge_log("%s: resampler poly %u taps x %u phases, %u ch", r->name, N, P, channels);
	return 0;
}

static int grow(struct rate_poly *r, long frames)
{
	if (frames <= r->cap)
		return 0;
	float *b = realloc(r->buf, (size_t)frames * r->channels * sizeof(float));
	if (!b)
		return -1;
	r->buf = b;
	r->cap = frames;
	return 0;
}

long rate_poly_process(void *ctx, const int32_t *in, long n_in, int32_t *out, long max_out)
{
	struct rate_poly *r = ctx;
	const unsigned int N = r->taps, P = r->phases, C = r->channels;
	const double step = 1.0 / r->ratio;
	long made = 0;

	if (grow(r, r->len + n_in) < 0)
		return -1;
	float *dst = r->buf + (size_t)r->len * C;
	for (long i = 0; i < n_in * (long)C; i++)
		dst[i] = (float)in[i] / RATE_POLY_SCALE;
	r->len += n_in;
	r->frames_in += n_in;

	float *restrict coef = r->coef, *restrict acc = r->acc;
	while (made < max_out) {
		long n = (long)r->t;
		if (n + (long)N / 2 > r->len - 1)
			break;                                  /* look-ahead not here yet */
		double pf = (r->t - n) * P;
		unsigned int p = (unsigned int)pf;
		if (p >= P)
			p = P - 1;
		const float a = (float)(pf - p);
		const float *restrict r0 = r->table + (size_t)p * N, *restrict r1 = r0 + N;
		for (unsigned int k = 0; k < N; k++)
			coef[k] = r0[k] + a * (r1[k] - r0[k]);

		const float *restrict x = r->buf + (size_t)(n - (long)N / 2 + 1) * C;
		for (unsigned int c = 0; c < C; c++)
			acc[c] = 0.0f;
		for (unsigned int k = 0; k < N; k++) {
			const float ck = coef[k];
			const float *restrict xr = x + (size_t)k * C;
			for (unsigned int c = 0; c < C; c++)
				acc[c] += ck * xr[c];
		}

		int32_t *o = out + (size_t)made * C;
		for (unsigned int c = 0; c < C; c++) {
			long s = lrintf(acc[c] * RATE_POLY_SCALE);
			if (s > 8388607) s = 8388607;
			if (s < -8388608) s = -8388608;
			o[c] = (int32_t)s;
		}
		made++;
		r->t += step;
	}

	/* drop the frames no future output needs */
	long drop = (long)r->t - (long)N / 2 + 1;
	if (drop > r->len)
		drop = r->len;
	if (drop > 0) {
		memmove(r->buf, r->buf + (size_t)drop * C, (size_t)(r->len - drop) * C * sizeof(float));
		r->len -= drop;
		r->t -= drop;
	}
	r->frames_out += made;
	return made;
}

void rate_poly_set_ratio(void *ctx, double ratio)
{
	struct rate_poly *r = ctx;
	if (ratio > 0.5 && ratio < 2.0)
		r->ratio = ratio;
}

void rate_poly_describe(void *ctx, char *buf, size_t n)
{
	struct rate_poly *r = ctx;
	snprintf(buf, n, "ratio %+.1f ppm", (r->ratio - 1.0) * 1e6);
}

void rate_poly_stop(void *ctx)
{
	struct rate_poly *r = ctx;
	free(r->table);
	free(r->coef);
	free(r->acc);
	free(r->buf);
	r->table = r->coef = r->acc = r->buf = NULL;
	r->len = r->cap = 0;
}
