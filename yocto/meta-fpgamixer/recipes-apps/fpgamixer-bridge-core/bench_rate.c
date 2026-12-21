// SPDX-License-Identifier: MIT
/*
 * bench_rate: the D0 resampler benchmark (docs/discovery_proposal_2026-12-15.md
 * sec. 12.2). Compares rate stages on cost and quality:
 *
 *   lsr-fastest   libsamplerate SRC_SINC_FASTEST, today's stage (bridge_rate_src.c)
 *   lsr-medium    libsamplerate SRC_SINC_MEDIUM_QUALITY, for reference
 *   spx-5, spx-8  speexdsp's resampler at quality 5 and 8 (only with -DHAVE_SPEEX)
 *   poly-64       our prototype (bridge_rate_poly.c), 64 taps
 *   poly-32       the same with 32 taps
 *
 *   fpgamixer-rate-bench                 both tables below
 *   fpgamixer-rate-bench quality         quality only (the same on any machine)
 *   fpgamixer-rate-bench cost [seconds]  cost only (meaningful on the board)
 *
 * Quality: a -6 dBFS sine on channel 0 (channel 1 silent) through the stage at
 * +100 ppm for 3 s; over the last 2 s the output is fitted with the ideal
 * sine at the converted frequency (least squares: amplitude, phase, offset).
 * SNR = the fitted sine against what's left; gain = fitted amplitude against
 * the input's. Channel 1 must stay exactly silent.
 *
 * Cost: `seconds` of audio (default 10) at 2, 8, 20 and 38 channels, in
 * blocks of 256 frames at +100 ppm, timed with CLOCK_MONOTONIC on an
 * otherwise idle core: % of one core per channel, and for all the channels.
 */
#include "bridge_rate_src.h"
#include "bridge_rate_poly.h"

#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef HAVE_SPEEX
#include "speex/speex_resampler.h"
#endif

#define FS     48000
#define BLOCK  256
#define FULL   8388607
#define RATIO  (1.0 + 100e-6)
#define MAXCH  38

void bridge_log(const char *fmt, ...)
{
	(void)fmt;              /* quiet: the stages log their start */
}

/* ---- speexdsp as a bridge_rate ------------------------------------------ */
#ifdef HAVE_SPEEX
struct rate_spx {
	int quality;
	SpeexResamplerState *st;
	unsigned int channels;
	double ratio;
	float *fin, *fout;
	long cap;
};

/* speex steps the input by num/den per output frame: num/den = 1/ratio */
#define SPX_NUM 1000000000u
static spx_uint32_t spx_den(double ratio) { return (spx_uint32_t)llround(SPX_NUM * ratio); }

static int spx_start(void *ctx, unsigned int channels)
{
	struct rate_spx *r = ctx;
	int err;
	r->channels = channels;
	r->ratio = r->ratio > 0 ? r->ratio : 1.0;
	r->st = speex_resampler_init_frac(channels, SPX_NUM, spx_den(r->ratio), FS, FS, r->quality, &err);
	if (!r->st)
		return -1;
	speex_resampler_skip_zeros(r->st);
	r->cap = 0;
	r->fin = r->fout = NULL;
	return 0;
}

static long spx_process(void *ctx, const int32_t *in, long n_in, int32_t *out, long max_out)
{
	struct rate_spx *r = ctx;
	long need = n_in > max_out ? n_in : max_out;
	if (need > r->cap) {
		r->fin = realloc(r->fin, need * r->channels * sizeof(float));
		r->fout = realloc(r->fout, need * r->channels * sizeof(float));
		r->cap = need;
	}
	for (long i = 0; i < n_in * (long)r->channels; i++)
		r->fin[i] = (float)in[i] / RATE_SRC_SCALE;
	spx_uint32_t il = n_in, ol = max_out;
	speex_resampler_process_interleaved_float(r->st, r->fin, &il, r->fout, &ol);
	for (long i = 0; i < (long)ol * (long)r->channels; i++) {
		long s = lrintf(r->fout[i] * RATE_SRC_SCALE);
		if (s > 8388607) s = 8388607;
		if (s < -8388608) s = -8388608;
		out[i] = (int32_t)s;
	}
	return ol;
}

static void spx_set_ratio(void *ctx, double ratio)
{
	struct rate_spx *r = ctx;
	r->ratio = ratio;
	if (r->st)
		speex_resampler_set_rate_frac(r->st, SPX_NUM, spx_den(ratio), FS, FS);
}

static void spx_describe(void *ctx, char *buf, size_t n) { (void)ctx; snprintf(buf, n, "speex"); }

static void spx_stop(void *ctx)
{
	struct rate_spx *r = ctx;
	if (r->st)
		speex_resampler_destroy(r->st);
	free(r->fin);
	free(r->fout);
	r->st = NULL;
	r->fin = r->fout = NULL;
}
#endif

/* ---- the stages under test ---------------------------------------------- */
enum { LSR_FAST, LSR_MED, SPX5, SPX8, POLY64, POLY32, N_KIND };
static const char *kind_name[N_KIND] = { "lsr-fastest", "lsr-medium", "spx-5", "spx-8", "poly-64", "poly-32" };

struct stage {
	struct bridge_rate ops;
	union {
		struct rate_src src;
		struct rate_poly poly;
#ifdef HAVE_SPEEX
		struct rate_spx spx;
#endif
	} u;
};

/* Fills s for `kind`; returns 0 if this build doesn't have it. */
static int make(struct stage *s, int kind)
{
	memset(s, 0, sizeof *s);
	switch (kind) {
	case LSR_FAST:
	case LSR_MED:
		s->u.src.converter = kind == LSR_FAST ? SRC_SINC_FASTEST : SRC_SINC_MEDIUM_QUALITY;
		s->u.src.name = kind_name[kind];
		s->ops = (struct bridge_rate)RATE_SRC_OPS(&s->u.src);
		return 1;
	case POLY64:
	case POLY32:
		s->u.poly.name = kind_name[kind];
		s->u.poly.taps = kind == POLY64 ? 64 : 32;
		s->ops = (struct bridge_rate)RATE_POLY_OPS(&s->u.poly);
		return 1;
	case SPX5:
	case SPX8:
#ifdef HAVE_SPEEX
		s->u.spx.quality = kind == SPX5 ? 5 : 8;
		s->ops = (struct bridge_rate){ &s->u.spx, spx_start, spx_process, spx_set_ratio,
					       spx_describe, spx_stop };
		return 1;
#else
		return 0;
#endif
	}
	return 0;
}

static double now(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec * 1e-9;
}

/* ---- quality ------------------------------------------------------------ */
/* Least-squares fit of y[k] = a sin(wk) + b cos(wk) + c over k in [k0, n);
 * returns the fitted amplitude, the residual's RMS in *res. */
static double fit(const int32_t *y, long k0, long n, int stride, double w, double *res)
{
	double S[3][3] = { { 0 } }, R[3] = { 0 };
	for (long k = k0; k < n; k++) {
		double v[3] = { sin(w * k), cos(w * k), 1.0 }, yk = y[k * stride];
		for (int i = 0; i < 3; i++) {
			R[i] += v[i] * yk;
			for (int j = 0; j < 3; j++)
				S[i][j] += v[i] * v[j];
		}
	}
	/* solve S x = R (Gauss, 3 x 3) */
	for (int i = 0; i < 3; i++)
		for (int j = i + 1; j < 3; j++) {
			double m = S[j][i] / S[i][i];
			for (int l = i; l < 3; l++)
				S[j][l] -= m * S[i][l];
			R[j] -= m * R[i];
		}
	double x[3];
	for (int i = 2; i >= 0; i--) {
		double s = R[i];
		for (int l = i + 1; l < 3; l++)
			s -= S[i][l] * x[l];
		x[i] = s / S[i][i];
	}
	double e2 = 0;
	for (long k = k0; k < n; k++) {
		double e = y[k * stride] - (x[0] * sin(w * k) + x[1] * cos(w * k) + x[2]);
		e2 += e * e;
	}
	*res = sqrt(e2 / (n - k0));
	return hypot(x[0], x[1]);
}

static void quality(void)
{
	const double freq[] = { 1000, 10000, 18000, 20000 };
	const double amp = 0.5 * FULL;
	const long total = 3 * FS;

	printf("Quality: -6 dBFS sine at +100 ppm, SNR in dB (gain in dB)\n");
	printf("%-12s", "stage");
	for (size_t f = 0; f < sizeof freq / sizeof freq[0]; f++)
		printf("  %13.0f Hz", freq[f]);
	printf("   ch1\n");

	for (int kind = 0; kind < N_KIND; kind++) {
		struct stage s;
		if (!make(&s, kind))
			continue;
		printf("%-12s", kind_name[kind]);
		long leak = 0;
		for (size_t f = 0; f < sizeof freq / sizeof freq[0]; f++) {
			int32_t in[BLOCK * 2];
			int32_t *y = malloc((total * 2 + 8192) * 2 * sizeof(int32_t));
			long n = 0;
			s.ops.set_ratio(s.ops.ctx, RATIO);
			if (s.ops.start(s.ops.ctx, 2) < 0) {
				printf("  start failed\n");
				exit(2);
			}
			for (long f0 = 0; f0 < total; f0 += BLOCK) {
				for (int i = 0; i < BLOCK; i++) {
					in[2 * i] = (int32_t)lrint(amp * sin(2 * M_PI * freq[f] * (f0 + i) / FS));
					in[2 * i + 1] = 0;
				}
				long m = s.ops.process(s.ops.ctx, in, BLOCK, y + 2 * n, BRIDGE_RATE_MAX_OUT(BLOCK));
				if (m < 0) {
					printf("  process failed\n");
					exit(3);
				}
				n += m;
			}
			s.ops.stop(s.ops.ctx);
			for (long k = 0; k < n; k++)
				leak += y[2 * k + 1] != 0;
			double res, a = fit(y, n - 2 * FS, n, 2, 2 * M_PI * freq[f] / (FS * RATIO), &res);
			double snr = 20 * log10((a / sqrt(2)) / (res > 0 ? res : 1e-9));
			printf("  %6.1f (%+5.2f)", snr, 20 * log10(a / amp));
			free(y);
			make(&s, kind);
		}
		printf("   %s\n", leak ? "LEAK" : "ok");
	}
}

/* ---- cost --------------------------------------------------------------- */
static void cost(double seconds)
{
	const unsigned int chans[] = { 2, 8, 20, 38 };
	static int32_t in[BLOCK * MAXCH], out[BRIDGE_RATE_MAX_OUT(BLOCK) * MAXCH];
	const long total = (long)(seconds * FS);

	for (int i = 0; i < BLOCK; i++)
		for (int c = 0; c < MAXCH; c++)
			in[i * MAXCH + c] = (int32_t)lrint(0.5 * FULL * sin(2 * M_PI * (500.0 + 300.0 * c) * i / FS));

	printf("Cost: %.0f s of audio per run, %% of one core per channel (all channels)\n", seconds);
	printf("%-12s", "stage");
	for (size_t c = 0; c < sizeof chans / sizeof chans[0]; c++)
		printf("  %15u ch", chans[c]);
	printf("\n");

	for (int kind = 0; kind < N_KIND; kind++) {
		struct stage s;
		if (!make(&s, kind))
			continue;
		printf("%-12s", kind_name[kind]);
		fflush(stdout);
		for (size_t c = 0; c < sizeof chans / sizeof chans[0]; c++) {
			s.ops.set_ratio(s.ops.ctx, RATIO);
			if (s.ops.start(s.ops.ctx, chans[c]) < 0)
				exit(2);
			double a = now();
			for (long f = 0; f < total; f += BLOCK)
				s.ops.process(s.ops.ctx, in, BLOCK, out, BRIDGE_RATE_MAX_OUT(BLOCK));
			double used = now() - a;
			s.ops.stop(s.ops.ctx);
			make(&s, kind);
			double all = 100.0 * used / seconds;
			printf("  %6.2f (%6.1f %%)", all / chans[c], all);
			fflush(stdout);
		}
		printf("\n");
	}
}

int main(int argc, char **argv)
{
	const char *what = argc > 1 ? argv[1] : "all";
	double seconds = argc > 2 ? atof(argv[2]) : 10.0;

	if (!strcmp(what, "quality") || !strcmp(what, "all"))
		quality();
	if (!strcmp(what, "all"))
		printf("\n");
	if (!strcmp(what, "cost") || !strcmp(what, "all"))
		cost(seconds > 0 ? seconds : 10.0);
	if (strcmp(what, "quality") && strcmp(what, "cost") && strcmp(what, "all")) {
		fprintf(stderr, "usage: %s [quality | cost [seconds] | all]\n", argv[0]);
		return 1;
	}
	return 0;
}
