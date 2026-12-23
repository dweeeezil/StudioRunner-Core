// SPDX-License-Identifier: MIT
/*
 * pcmpool_sim: the simulated port pool (D3, discovery proposal sec. 15.4),
 * for the tests on a PC. It plays the PL's pcm_pool_link over a file laid
 * out like the driver's mmap (pcmpool.h: the status window at 0, the rings
 * at POOL_MAP_RX / POOL_MAP_TX), so the bridges open it as "sim:PATH" and
 * run unchanged.
 *
 * Time is the machine's clock (CLOCK_MONOTONIC), 48 kHz, optionally off by
 * ppm. On each frame f, in order, as the PL does:
 *   - fetch ring frame f + 2 into the "core", then zero it in the ring;
 *     RX_NEXT = f + 3;
 *   - the core's output for frame f (frame f's input, through the loops and
 *     generators below) is written to ring frame f; TX_LAST = f;
 *   - FRAMES = f.
 * It works in batches (every 50 us), so the counters move a frame or two at
 * a time; the bridges keep milliseconds of margin.
 *
 * The "core" (what tests need from it):
 *   loop from,to,n    ports to .. to+n-1 out = ports from .. from+n-1 in, of
 *                     the same frame
 *   gen  first,n      ports first .. out carry a pattern that says which
 *                     frame they are (pool_sim_sample)
 *   check first,n     ports first .. in are checked against that pattern:
 *                     counts of good / silent / wrong frames, jumps, gaps
 *                     (written to the report file every 100 ms)
 *
 * As a program (-DPOOL_SIM_MAIN):
 *   pcmpool-sim PATH [-p PORTS] [-r RING_LOG2] [-m PPM] [-s START]
 *               [-l FROM,TO,N]... [-g FIRST,N]... [-c FIRST,N] [-o REPORT]
 * Ports are slots, from 0. START "mono": the frame the machine's clock is at
 * (seconds since boot x 48 kHz), so that two simulated pools agree on frame
 * numbers, as link_sim.c's cores do. Runs until SIGTERM / SIGINT.
 */
#define _GNU_SOURCE
#include "pcmpool_sim.h"
#include "pcmpool.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define BATCH_NS 50000L

int32_t pool_sim_sample(int64_t f, unsigned int c)
{
	if (!c)
		return (int32_t)(f % 0x700000) + 1;
	return ((int32_t)(((uint32_t)f * 131 + c) * 2654435761u) >> 8) | 1;
}

static double mono(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static void put(volatile uint32_t *st, unsigned int off, uint32_t v)
{
	__atomic_store_n(&st[off / 4], v, __ATOMIC_RELEASE);
}

static uint32_t get(volatile uint32_t *st, unsigned int off)
{
	return __atomic_load_n(&st[off / 4], __ATOMIC_ACQUIRE);
}

struct checker {
	long good, silent, wrong, jumps, gaps;
	int64_t last;                  /* the last good frame's number, or -1 */
	int was_good;
};

/* One input frame of ports first .. first+n-1 against the pattern. The
 * frame number comes from channel 0 (mod 0x700000), placed near `near`. */
static void check(struct checker *k, const int32_t *in, unsigned int n, int64_t near)
{
	int zero = 1, ok = in[0] > 0;
	int64_t whole;

	for (unsigned int c = 0; c < n; c++)
		zero &= in[c] == 0;
	if (zero) {
		k->silent++;
		k->was_good = 0;
		return;
	}
	whole = (near / 0x700000) * 0x700000 + (in[0] - 1);
	if (whole > near + 0x380000)
		whole -= 0x700000;
	else if (whole < near - 0x380000)
		whole += 0x700000;
	for (unsigned int c = 1; c < n; c++)
		ok &= in[c] == pool_sim_sample(whole, c);
	if (!ok) {
		k->wrong++;
		k->was_good = 0;
		return;
	}
	if (k->was_good && whole != k->last + 1)
		k->jumps++;
	if (!k->was_good && k->last >= 0)
		k->gaps++;
	k->good++;
	k->was_good = 1;
	k->last = whole;
}

int pool_sim_run(const char *path, const struct pool_sim_opts *o, volatile int *stop)
{
	const unsigned int ports = o->ports ? o->ports : 192;
	const unsigned int log2 = o->ring_log2 ? o->ring_log2 : 10;
	const unsigned int ring = 1u << log2;
	const size_t ring_bytes = (size_t)ring * POOL_SLOTS * 4;
	const size_t len = POOL_MAP_TX + ring_bytes;
	const double fs = POOL_RATE * (1 + o->ppm * 1e-6);
	struct checker k = { .last = -1 };
	volatile uint32_t *st;
	int32_t *rx, *tx, core[POOL_SLOTS], out[POOL_SLOTS];
	int32_t (*fetched)[POOL_SLOTS];           /* frames fetched, by frame mod 4 */
	FILE *report = NULL;
	double t0, reported = 0;
	int64_t f, done, start;
	int fd;

	if (ports > POOL_SLOTS || ports % 4 || log2 < 2 || log2 > 16) {
		fprintf(stderr, "pool sim: bad geometry\n");
		return -1;
	}
	fd = open(path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
	if (fd < 0 || ftruncate(fd, (off_t)len) < 0) {
		fprintf(stderr, "pool sim %s: %s\n", path, strerror(errno));
		if (fd >= 0)
			close(fd);
		return -1;
	}
	st = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	close(fd);
	fetched = calloc(4, sizeof *fetched);
	if (st == MAP_FAILED || !fetched) {
		fprintf(stderr, "pool sim: mmap: %s\n", strerror(errno));
		free(fetched);
		return -1;
	}
	rx = (int32_t *)((char *)st + POOL_MAP_RX);
	tx = (int32_t *)((char *)st + POOL_MAP_TX);
	if (o->report)
		report = fopen(o->report, "w");

	/* As the PL after the driver's enable: the counters where they stand
	 * (START), the first LEAD frames already "fetched" (zeros). */
	start = o->start_mono ? (int64_t)(mono() * POOL_RATE) : o->start;
	done = start - 1;
	put(st, POOL_CONFIG, (POOL_LEAD << 24) | (10u << 16) | ports);
	put(st, POOL_RING_LOG2, log2);
	put(st, POOL_FRAMES, (uint32_t)done);
	put(st, POOL_RX_NEXT, (uint32_t)(done + 1 + POOL_LEAD));
	put(st, POOL_TX_LAST, (uint32_t)done);
	put(st, POOL_STATE, 1);
	put(st, POOL_ID, POOL_STAT_ID);           /* last: the pool is ready */
	t0 = mono();

	while (!*stop) {
		struct timespec ts = { 0, BATCH_NS };
		double t = mono();
		int64_t due = start + (int64_t)((t - t0) * fs) - 1;

		for (f = done + 1; f <= due; f++) {
			int32_t *slot = rx + (size_t)((f + POOL_LEAD) & (ring - 1)) * POOL_SLOTS;
			int32_t *in;

			/* fetch frame f + LEAD, zero it, pass it */
			memcpy(fetched[(f + POOL_LEAD) & 3], slot, sizeof *fetched);
			memset(slot, 0, POOL_SLOTS * 4);
			put(st, POOL_RX_FETCHED, get(st, POOL_RX_FETCHED) + 1);
			put(st, POOL_RX_NEXT, (uint32_t)(f + POOL_LEAD + 1));

			/* the core: frame f's input, as fetched two frames ago */
			in = fetched[f & 3];
			memcpy(core, in, sizeof core);
			memset(out, 0, sizeof out);
			for (unsigned int i = 0; i < o->n_loops; i++)
				for (unsigned int c = 0; c < o->loops[i].n; c++)
					out[o->loops[i].to + c] = core[o->loops[i].from + c];
			for (unsigned int i = 0; i < o->n_gens; i++)
				for (unsigned int c = 0; c < o->gens[i].n; c++)
					out[o->gens[i].first + c] = pool_sim_sample(f, c);
			if (o->check.n)
				check(&k, core + o->check.first, o->check.n, f);

			/* the output frame f */
			memcpy(tx + (size_t)(f & (ring - 1)) * POOL_SLOTS, out, ports * 4);
			put(st, POOL_TX_WRITTEN, get(st, POOL_TX_WRITTEN) + 1);
			put(st, POOL_TX_LAST, (uint32_t)f);
			put(st, POOL_FRAMES, (uint32_t)f);
			done = f;
		}
		if (report && t - reported >= 0.1) {
			reported = t;
			fprintf(report, "%.3f good %ld silent %ld wrong %ld jumps %ld gaps %ld "
				"delay %.2f\n", t, k.good, k.silent, k.wrong, k.jumps, k.gaps,
				k.last < 0 ? 0 : (done - k.last) / 48.0);
			fflush(report);
		}
		nanosleep(&ts, NULL);
	}
	put(st, POOL_STATE, 0);
	if (report)
		fclose(report);
	if (o->counts)
		*o->counts = (struct pool_sim_counts){ k.good, k.silent, k.wrong, k.jumps, k.gaps };
	munmap((void *)st, len);
	free(fetched);
	return 0;
}

#ifdef POOL_SIM_MAIN
static volatile int stopping;

static void on_signal(int s)
{
	(void)s;
	stopping = 1;
}

static int pair(const char *s, unsigned int *a, unsigned int *b)
{
	return sscanf(s, "%u,%u", a, b) == 2 ? 0 : -1;
}

int main(int argc, char **argv)
{
	static struct pool_sim_loop loops[16];
	static struct pool_sim_gen gens[16];
	struct pool_sim_opts o = { .loops = loops, .gens = gens };
	struct sigaction sa = { .sa_handler = on_signal };
	int c;

	while ((c = getopt(argc, argv, "p:r:m:s:l:g:c:o:")) != -1) {
		switch (c) {
		case 'p': o.ports = (unsigned int)atoi(optarg); break;
		case 'r': o.ring_log2 = (unsigned int)atoi(optarg); break;
		case 'm': o.ppm = atof(optarg); break;
		case 's':
			o.start_mono = !strcmp(optarg, "mono");
			o.start = o.start_mono ? 0 : strtoll(optarg, NULL, 0);
			break;
		case 'l':
			if (o.n_loops == 16 ||
			    sscanf(optarg, "%u,%u,%u", &loops[o.n_loops].from,
				   &loops[o.n_loops].to, &loops[o.n_loops].n) != 3)
				goto usage;
			o.n_loops++;
			break;
		case 'g':
			if (o.n_gens == 16 || pair(optarg, &gens[o.n_gens].first, &gens[o.n_gens].n))
				goto usage;
			o.n_gens++;
			break;
		case 'c':
			if (pair(optarg, &o.check.first, &o.check.n))
				goto usage;
			break;
		case 'o': o.report = optarg; break;
		default: goto usage;
		}
	}
	if (optind != argc - 1)
		goto usage;
	if (pool_sim_bad(&o)) {
		fprintf(stderr, "pcmpool-sim: a port range is outside the pool\n");
		return 2;
	}
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	return pool_sim_run(argv[optind], &o, &stopping) ? 1 : 0;
usage:
	fprintf(stderr, "usage: %s PATH [-p PORTS] [-r RING_LOG2] [-m PPM] [-s START] "
		"[-l FROM,TO,N]... [-g FIRST,N]... [-c FIRST,N] [-o REPORT]\n", argv[0]);
	return 2;
}
#endif

int pool_sim_bad(const struct pool_sim_opts *o)
{
	const unsigned int p = o->ports ? o->ports : 192;
	for (unsigned int i = 0; i < o->n_loops; i++)
		if (o->loops[i].from + o->loops[i].n > p || o->loops[i].to + o->loops[i].n > p)
			return 1;
	for (unsigned int i = 0; i < o->n_gens; i++)
		if (o->gens[i].first + o->gens[i].n > p)
			return 1;
	return o->check.first + o->check.n > p;
}
