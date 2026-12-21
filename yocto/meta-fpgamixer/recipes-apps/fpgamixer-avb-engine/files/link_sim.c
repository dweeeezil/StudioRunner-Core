// SPDX-License-Identifier: MIT
/*
 * link_sim.c: a made-up core for test_engine.py, in place of link_alsa.c. It
 * keeps time with the machine's clock. What comes from it says which frame it
 * is, so what arrives at another one can be checked sample by sample:
 * channel 0 holds the frame's number, the others follow from it.
 *
 * Environment: SIM_REPORT   a file: a line of counters every 100 ms
 *              SIM_PPM      this core's clock is off by so much
 *              SIM_FAULT    "to 1.5 lose", "from 1.5 lose", "to 1.5 die": what
 *                           happens to a direction after so many seconds
 */
#define _GNU_SOURCE
#include "link.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct link {
	int to_core;
	unsigned int channels, period;
	double start, block_s;
	int64_t k;                      /* blocks since the machine's start */
	double fault_at;
	int fault;                      /* 1 lose 40 ms, 2 die */
	struct link_counts n;
	/* to the core: what arrived */
	long good, silent, wrong, jumps, gaps;
	int64_t last;                   /* the last good frame's number, or -1 */
	int was_good;
	double reported;
	FILE *report;
};

static double mono(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static int32_t sample(int64_t f, unsigned int c)
{
	if (!c)
		return (int32_t)(f % 0x700000) + 1;
	return ((int32_t)(((uint32_t)f * 131 + c) * 2654435761u) >> 8) | 1;
}

struct link *link_open(const char *dev, int to_core, unsigned int channels,
		       unsigned int period, unsigned int periods, unsigned int queue)
{
	struct link *l = calloc(1, sizeof *l);
	const char *e = getenv("SIM_PPM"), *f = getenv("SIM_FAULT");
	char dir[8], kind[8];
	double at;

	(void)dev; (void)periods; (void)queue;
	*l = (struct link){ .to_core = to_core, .channels = channels, .period = period,
			    .last = -1, .start = mono() };
	l->block_s = period / 48000.0 / (1 + (e ? atof(e) : 0) * 1e-6);
	l->k = l->start / l->block_s;
	if (f && sscanf(f, "%7s %lf %7s", dir, &at, kind) == 3 &&
	    !strcmp(dir, to_core ? "to" : "from")) {
		l->fault = !strcmp(kind, "die") ? 2 : 1;
		l->fault_at = l->start + at;
	}
	if (to_core && getenv("SIM_REPORT"))
		l->report = fopen(getenv("SIM_REPORT"), "w");
	return l;
}

void link_close(struct link *l)
{
	if (l && l->report)
		fclose(l->report);
	free(l);
}

static void sleep_to(double t)
{
	struct timespec ts = { (time_t)t, (long)((t - (time_t)t) * 1e9) };
	while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR)
		;
}

int link_wait(struct link *l)
{
	if (l->fault && mono() >= l->fault_at) {
		if (l->fault == 2)
			return -1;
		l->fault = 0;
		sleep_to(mono() + 0.040);
		l->k = mono() / l->block_s;
		l->n.xruns++;
		return 0;
	}
	l->k++;
	sleep_to(l->k * l->block_s);
	return 1;
}

int link_read(struct link *l, int32_t *b)
{
	int r = link_wait(l);

	if (r <= 0)
		return r;
	for (unsigned int i = 0; i < l->period; i++)
		for (unsigned int c = 0; c < l->channels; c++)
			*b++ = sample((l->k - 1) * l->period + i, c);
	l->n.blocks++;
	return 1;
}

int link_write(struct link *l, const int32_t *b)
{
	double t = mono();

	for (unsigned int i = 0; i < l->period; i++, b += l->channels) {
		int zero = 1, ok = b[0] > 0;
		int64_t f = b[0] - 1;
		for (unsigned int c = 0; c < l->channels; c++)
			zero &= b[c] == 0;
		if (zero) {
			l->silent++;
			l->was_good = 0;
			continue;
		}
		/* channels other than 0 follow from the whole number, whose upper
		 * part is this machine's present */
		int64_t whole = (l->k * l->period / 0x700000) * 0x700000 + f;
		if (whole > l->k * l->period + 0x380000)
			whole -= 0x700000;
		for (unsigned int c = 1; c < l->channels; c++)
			ok &= b[c] == sample(whole, c);
		if (!ok) {
			l->wrong++;
			l->was_good = 0;
			continue;
		}
		if (l->was_good && whole != l->last + 1)
			l->jumps++;
		if (!l->was_good && l->last >= 0)
			l->gaps++;
		l->good++;
		l->was_good = 1;
		l->last = whole;
	}
	l->n.blocks++;
	if (l->report && t - l->reported >= 0.1) {
		l->reported = t;
		fprintf(l->report, "%.3f good %ld silent %ld wrong %ld jumps %ld gaps %ld "
			"delay %.2f\n", t, l->good, l->silent, l->wrong, l->jumps, l->gaps,
			l->last < 0 ? 0 : (l->k * l->period - l->last) / 48.0);
		fflush(l->report);
	}
	return 1;
}

const struct link_counts *link_counts(const struct link *l)
{
	return &l->n;
}
