// SPDX-License-Identifier: MIT
/*
 * test_pcmpool: libpcmpool against the simulated pool (D3 stage 3). Linux,
 * gcc, no root, about 10 s:
 *     gcc -O2 -Wall -Wextra -o t test_pcmpool.c pcmpool.c pcmpool_sim.c -lpthread && ./t
 * Each case runs its own simulated pool in a thread, on a file in /tmp.
 *   - open: the geometry, the counters moving at 48 kHz, the wake-ups;
 *   - a loop through the "core": what a block writes comes back on another
 *     block, every frame, in order, at the queue's latency;
 *   - two blocks in one ring, each its own ports;
 *   - late: a writer that stops gets -EPIPE, and the frames it missed play
 *     as silence, never as the last lap's audio (the PL's zeroing);
 *   - room: never more than a ring ahead (-EAGAIN);
 *   - lost: a reader more than a ring behind gets -EPIPE;
 *   - the 32-bit counter wraps under it (unwrapped to 64 bits);
 *   - bounds: a block outside the pool is refused;
 *   - edges: 256 ports; not a pool (its ID); the wake-ups (a timeout is
 *     none, one tick misses none); where a restart puts a block; a write
 *     inside LEAD; a reader at the oldest frame that is gone.
 */
#define _GNU_SOURCE
#include "pcmpool.h"
#include "pcmpool_sim.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static int fails;
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("  FAIL %s:%d: ", __FILE__, __LINE__); \
	printf(__VA_ARGS__); printf("\n"); } } while (0)

struct sim {
	pthread_t t;
	volatile int stop;
	char path[64];
	struct pool_sim_opts o;
	struct pool_sim_loop loops[4];
	struct pool_sim_counts counts;
};

static void *sim_thread(void *arg)
{
	struct sim *s = arg;
	pool_sim_run(s->path, &s->o, &s->stop);
	return NULL;
}

static double mono(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static void nap_ms(double ms)
{
	struct timespec ts = { (time_t)(ms / 1000), (long)((ms - (time_t)(ms / 1000) * 1000) * 1e6) };
	nanosleep(&ts, NULL);
}

static struct pool *sim_start(struct sim *s, const char *name)
{
	char dev[80];
	struct pool *p = NULL;

	snprintf(s->path, sizeof s->path, "/tmp/test_pcmpool_%d_%s", (int)getpid(), name);
	s->o.loops = s->loops;
	s->o.counts = &s->counts;
	pthread_create(&s->t, NULL, sim_thread, s);
	snprintf(dev, sizeof dev, "sim:%s", s->path);
	for (int i = 0; i < 200 && !p; i++) {      /* until the sim says it is ready */
		nap_ms(5);
		p = pool_open(dev);
	}
	return p;
}

static void sim_stop(struct sim *s, struct pool *p)
{
	pool_close(p);
	s->stop = 1;
	pthread_join(s->t, NULL);
	unlink(s->path);
}

/* the value a writer puts in channel c of its frame number n */
static int32_t val(int64_t n, unsigned int c)
{
	return (int32_t)(((n * 8 + c) % 0x7FFFFF) + 1);
}

/* ----- the cases ----- */

static void t_open(void)
{
	struct sim s = { .o = { .ports = 192, .ring_log2 = 10 } };
	struct pool *p = sim_start(&s, "open");
	unsigned int missed;
	int64_t a, b;
	double t0;
	int wakes = 0;

	printf("open\n");
	CHECK(p, "the simulated pool opens");
	if (!p)
		return;
	CHECK(pool_ports(p) == 192, "ports %u", pool_ports(p));
	CHECK(pool_ring(p) == 1024, "ring %u", pool_ring(p));
	a = pool_now(p);
	t0 = mono();
	while (mono() - t0 < 0.2)
		wakes += pool_wait(p, 100, &missed) == 1;
	b = pool_now(p);
	CHECK(b - a > 0.2 * 48000 * 0.9 && b - a < 0.2 * 48000 * 1.1, "%ld frames in 0.2 s", (long)(b - a));
	CHECK(wakes >= 150 && wakes <= 210, "%d wake-ups in 0.2 s (1 ms each)", wakes);
	CHECK(pool_rx_next(p) - pool_now(p) == POOL_LEAD + 1 || pool_rx_next(p) - pool_now(p) == POOL_LEAD + 2,
	      "RX_NEXT %ld ahead of FRAMES", (long)(pool_rx_next(p) - pool_now(p)));
	CHECK(pool_stat(p, POOL_STATE) == 1, "STATE enabled");
	sim_stop(&s, p);
}

/*
 * A writer on ports W.. and a reader on ports R.., the sim's core looping
 * W -> R. The writer keeps `queue` frames ahead; its frame numbers are the
 * values. The reader must see, after the first non-zero frame, every frame
 * in order with no gaps, and the latency (frames between writing and
 * reading) must be the queue, give or take the batching.
 */
static void t_loop(void)
{
	struct sim s = { .o = { .n_loops = 2 } };
	struct pool_block w, w2, r, r2;
	struct pool *pw, *pr, *pw2, *pr2;
	int32_t buf[256 * 16], got[256 * 16];
	int64_t wn = 0, expect = -1, expect2 = -1, first_t = -1;
	long jumps = 0, wrong = 0, frames = 0, jumps2 = 0, frames2 = 0;
	const long queue = 240;
	double t0;
	char dev[80];

	printf("loop\n");
	s.loops[0] = (struct pool_sim_loop){ 10, 150, 8 };
	s.loops[1] = (struct pool_sim_loop){ 18, 158, 2 };    /* the second writer */
	pw = sim_start(&s, "loop");
	CHECK(pw, "open");
	if (!pw)
		return;
	snprintf(dev, sizeof dev, "sim:%s", s.path);
	pr = pool_open(dev);
	pw2 = pool_open(dev);
	pr2 = pool_open(dev);
	CHECK(pool_block_init(&w, pw, 1, 10, 8) == 0, "writer block");
	CHECK(pool_block_init(&w2, pw2, 1, 18, 2) == 0, "second writer block");
	CHECK(pool_block_init(&r, pr, 0, 150, 8) == 0, "reader block");
	CHECK(pool_block_init(&r2, pr2, 0, 158, 2) == 0, "second reader block");
	pool_restart(&w, queue);
	pool_restart(&w2, queue);
	CHECK(pool_queued(&w) >= queue - 3 && pool_queued(&w) <= queue, "queued %ld", pool_queued(&w));
	t0 = mono();
	while (mono() - t0 < 1.0) {
		long n;
		pool_wait(pw, 50, NULL);
		/* write up to the queue; second writer: other values, the same pace */
		while ((n = queue - pool_queued(&w)) > 0) {
			if (n > 16)
				n = 16;
			for (long f = 0; f < n; f++)
				for (unsigned int c = 0; c < 8; c++)
					buf[f * 8 + c] = val(wn + f, c);
			long k = pool_write(&w, buf, n);
			CHECK(k == n, "write %ld of %ld", k, n);
			if (k <= 0)
				break;
			for (long f = 0; f < k; f++) {
				buf[f * 2] = -val(wn + f, 0);
				buf[f * 2 + 1] = -val(wn + f, 1);
			}
			if (pool_write(&w2, buf, k) != k)
				CHECK(0, "second writer");
			if (first_t < 0)
				first_t = w.pos - k;
			wn += k;
		}
		/* read what came back */
		while ((n = pool_read(&r, got, 16)) > 0) {
			for (long f = 0; f < n; f++) {
				int32_t *g = got + f * 8;
				if (g[0] == 0 && expect < 0)
					continue;                 /* before the first frame */
				if (expect < 0) {
					expect = (g[0] - 1) / 8;
					/* latency: read frame number vs written number */
				}
				for (unsigned int c = 0; c < 8; c++)
					if (g[c] != val(expect, c))
						wrong++;
				if (g[0] != val(expect, 0))
					jumps++;
				expect++;
				frames++;
			}
		}
		CHECK(n == 0, "read: %ld", n);
		while ((n = pool_read(&r2, got, 16)) > 0)
			for (long f = 0; f < n; f++) {
				if (got[f * 2] == 0 && expect2 < 0)
					continue;
				if (expect2 < 0)
					expect2 = (-got[f * 2] - 1) / 8;
				if (got[f * 2] != -val(expect2, 0) || got[f * 2 + 1] != -val(expect2, 1))
					jumps2++;
				expect2++;
				frames2++;
			}
	}
	CHECK(frames > 40000, "frames back %ld", frames);
	CHECK(wrong == 0, "wrong samples %ld", wrong);
	CHECK(jumps == 0, "jumps %ld", jumps);
	CHECK(frames2 > 40000 && jumps2 == 0, "second writer: %ld frames, %ld jumps", frames2, jumps2);
	CHECK(w.late == 0 && r.lost == 0, "late %ld lost %ld", w.late, r.lost);
	/* the latency: the reader is at TX_LAST + 1; the writer's frame wn - 1
	 * plays queue frames after it was written */
	long lat = (long)(w.pos - r.pos);
	CHECK(lat >= queue - 40 && lat <= queue + 40, "writer %ld frames ahead of the reader", lat);
	pool_close(pr);
	pool_close(pw2);
	pool_close(pr2);
	sim_stop(&s, pw);
}

/* A writer that stops: -EPIPE, counted; what it missed is silence, and
 * after a restart its frames come back, never the last lap's. */
static void t_late(void)
{
	struct sim s = { .o = { .n_loops = 1, .ring_log2 = 6 } };  /* 64 frames: laps come quickly */
	struct pool_block w, r;
	struct pool *pw, *pr;
	int32_t buf[8 * 64], got[8 * 64];
	long stale = 0, silent = 0, good = 0;
	char dev[80];
	double t0;

	printf("late\n");
	s.loops[0] = (struct pool_sim_loop){ 0, 100, 4 };
	pw = sim_start(&s, "late");
	CHECK(pw, "open");
	if (!pw)
		return;
	snprintf(dev, sizeof dev, "sim:%s", s.path);
	pr = pool_open(dev);
	pool_block_init(&w, pw, 1, 0, 4);
	pool_block_init(&r, pr, 0, 100, 4);
	/* fill the whole ring ahead with 7s, then stop writing */
	pool_restart(&w, 2);
	for (unsigned int i = 0; i < 4 * 64; i++)
		buf[i] = 7;
	long k = pool_write(&w, buf, 64);
	CHECK(k >= 55 && k <= 62, "a ring's worth written (%ld)", k);
	/* the sim may open room meanwhile: what holds is never more than a
	 * ring ahead of RX_NEXT, and no room is -EAGAIN */
	k = pool_write(&w, buf, 8);
	CHECK(k == -EAGAIN || k > 0, "past a ring: %ld", k);
	CHECK(w.pos - pool_rx_next(pw) <= 64, "%ld ahead of a ring of 64", (long)(w.pos - pool_rx_next(pw)));
	nap_ms(20);                                  /* ~15 laps of 64 frames */
	CHECK(pool_write(&w, buf, 1) == -EPIPE, "late");
	CHECK(w.late == 1, "late counted (%ld)", w.late);
	/* the reader sees the 7s once, then silence: no stale laps */
	pool_restart(&r, 0);
	t0 = mono();
	while (mono() - t0 < 0.05) {
		long n = pool_read(&r, got, 64);
		for (long f = 0; f < n; f++) {
			if (got[f * 4] == 7) stale++;
			else if (got[f * 4] == 0) silent++;
		}
		nap_ms(0.3);
	}
	CHECK(stale == 0 && silent > 2000, "after the writer stopped: %ld stale, %ld silent", stale, silent);
	/* restart: its new frames play */
	pool_restart(&w, 30);
	t0 = mono();
	stale = silent = 0;
	while (mono() - t0 < 0.1) {
		long n = 30 - pool_queued(&w);
		if (n > 0) {
			for (long i = 0; i < n * 4; i++)
				buf[i] = 9;
			pool_write(&w, buf, n);
		}
		n = pool_read(&r, got, 64);
		for (long f = 0; f < n; f++) {
			if (got[f * 4] == 9) good++;
			else if (got[f * 4] == 7) stale++;
		}
		nap_ms(0.2);
	}
	CHECK(good > 3000 && stale == 0, "after the restart: %ld frames, %ld stale", good, stale);
	pool_close(pr);
	sim_stop(&s, pw);
}

/* A reader more than a ring behind: -EPIPE, counted, and it restarts. */
static void t_lost(void)
{
	struct sim s = { .o = { .ring_log2 = 6, .n_gens = 0 } };
	struct pool_block r;
	struct pool *p;
	int32_t got[4 * 64];

	printf("lost\n");
	p = sim_start(&s, "lost");
	CHECK(p, "open");
	if (!p)
		return;
	pool_block_init(&r, p, 0, 0, 4);
	nap_ms(1);
	CHECK(pool_avail(&r) >= 0, "fresh: avail %ld", pool_avail(&r));
	nap_ms(5);                                   /* 240 frames: past the 64-frame ring */
	CHECK(pool_avail(&r) == -EPIPE, "lost");
	CHECK(pool_read(&r, got, 4) == -EPIPE, "read lost");
	CHECK(r.lost == 2, "lost counted (%ld)", r.lost);
	pool_restart(&r, 0);
	nap_ms(0.5);
	CHECK(pool_avail(&r) >= 0 && pool_avail(&r) < 64, "after a restart: avail %ld", pool_avail(&r));
	sim_stop(&s, p);
}

/* The 32-bit counter wraps: the unwrapped values keep counting up. */
static void t_wrap(void)
{
	struct sim s = { .o = { .start = 0xFFFFFFFFll - 4800 } };   /* wraps after 0.1 s */
	struct pool_block w;
	struct pool *p;
	int32_t buf[2 * 64] = { 0 };
	int64_t last = 0, first;
	long backs = 0, epipe = 0;
	double t0;

	printf("wrap\n");
	p = sim_start(&s, "wrap");
	CHECK(p, "open");
	if (!p)
		return;
	pool_block_init(&w, p, 1, 0, 2);
	pool_restart(&w, 100);
	first = last = pool_now(p);
	t0 = mono();
	while (mono() - t0 < 0.3) {
		int64_t n = pool_now(p);
		if (n < last)
			backs++;
		last = n;
		long q = 100 - pool_queued(&w);
		if (q > 0 && pool_write(&w, buf, q > 64 ? 64 : q) == -EPIPE)
			epipe++;
		nap_ms(0.5);
	}
	CHECK(backs == 0, "the counter went back %ld times", backs);
	CHECK(last > 0xFFFFFFFFll && first < 0xFFFFFFFFll, "it wrapped: %lld .. %lld",
	      (long long)first, (long long)last);
	CHECK(epipe == 0, "writes across the wrap: %ld late", epipe);
	sim_stop(&s, p);
}

static void t_bounds(void)
{
	struct sim s = { 0 };
	struct pool_block b;
	struct pool *p;

	printf("bounds\n");
	p = sim_start(&s, "bounds");
	CHECK(p, "open");
	if (!p)
		return;
	CHECK(pool_block_init(&b, p, 1, 0, 192) == 0, "all 192");
	CHECK(pool_block_init(&b, p, 1, 191, 1) == 0, "the last port");
	CHECK(pool_block_init(&b, p, 1, 191, 2) == -EINVAL, "one past the end");
	CHECK(pool_block_init(&b, p, 1, 192, 1) == -EINVAL, "start past the end");
	CHECK(pool_block_init(&b, p, 0, 0, 0) == -EINVAL, "no ports");
	CHECK(!pool_open("sim:/nonexistent/x"), "a missing pool");
	sim_stop(&s, p);
}

static void t_edges(void)
{
	struct sim s = { .o = { .ports = 256 } };
	struct pool_block b;
	struct pool *p;
	unsigned int missed;
	int none = 0, zero = 0, bad = 0;

	printf("edges\n");
	p = sim_start(&s, "edges");
	CHECK(p, "open");
	if (!p)
		return;
	CHECK(pool_ports(p) == 256, "ports %u of 256", pool_ports(p));

	/* wake-ups: right after one, nothing within 0 ms; the next tick is one */
	for (int i = 0; i < 10; i++) {
		pool_wait(p, 100, NULL);
		none += pool_wait(p, 0, NULL) == 0;
		pool_wait(p, 100, &missed);
		zero += missed == 0;
	}
	CHECK(none >= 7, "a 0 ms wait right after a tick returned 1 in %d of 10", 10 - none);
	CHECK(zero >= 7, "one tick counted as missed ones in %d of 10", 10 - zero);
	/* 5.5 ms asleep right after a tick: 5 ticks (6 if late), 4 missed */
	none = 0;
	for (int i = 0; i < 10; i++) {
		pool_wait(p, 100, NULL);
		nap_ms(5.5);
		pool_wait(p, 100, &missed);
		none += missed == 4;
		bad += missed < 4 || missed > 6;
	}
	CHECK(none >= 3 && bad == 0, "4 missed in %d of 10, out of 4-6 in %d", none, bad);
	bad = 0;

	/* to the core: a restart with no queue still keeps LEAD ahead */
	/* (each bound below holds whatever the sim does meanwhile) */
	pool_block_init(&b, p, 1, 0, 1);
	for (int i = 0; i < 20; i++) {
		int64_t before = pool_rx_next(p);
		pool_restart(&b, 0);
		bad += b.pos < before + POOL_LEAD;
	}
	CHECK(bad == 0, "restart(0) less than LEAD ahead in %d of 20", bad);
	bad = 0;
	pool_restart(&b, (long)pool_ring(p) + 4);
	CHECK(b.pos - pool_rx_next(p) <= (long)pool_ring(p) - 1, "a queue past the ring: %ld ahead",
	      (long)(b.pos - pool_rx_next(p)));
	{
		int32_t one[4] = { 1, 2, 3, 4 };
		b.pos = pool_rx_next(p) + 1;          /* inside LEAD: being fetched */
		CHECK(pool_write(&b, one, 4) == -EPIPE, "a write inside LEAD is late");
	}

	/* from the core: a restart starts at the frame after TX_LAST */
	pool_block_init(&b, p, 0, 0, 1);
	for (int i = 0; i < 20; i++) {
		int64_t before = pool_tx_last(p), after;
		pool_restart(&b, 0);
		after = pool_tx_last(p);
		bad += b.pos < before + 1 || b.pos > after + 1;
	}
	CHECK(bad == 0, "a restart away from TX_LAST + 1 in %d of 20", bad);

	/* the oldest frame the PL may be writing over is gone */
	b.pos = pool_tx_last(p) + 1 - pool_ring(p);
	CHECK(pool_avail(&b) == -EPIPE, "frame TX_LAST + 1 - R still taken as whole");

	/* not a pool: the ID is checked */
	pool_close(p);
	s.stop = 1;
	pthread_join(s.t, NULL);
	{
		int fd = open(s.path, O_RDWR);
		uint32_t junk = 0x12345678;
		CHECK(fd >= 0 && pwrite(fd, &junk, 4, POOL_ID) == 4, "the ID overwritten");
		if (fd >= 0)
			close(fd);
		char dev[80];
		snprintf(dev, sizeof dev, "sim:%s", s.path);
		p = pool_open(dev);
		CHECK(!p && errno == ENODEV, "a file with another ID refused");
		pool_close(p);
	}
	unlink(s.path);
}

int main(void)
{
	t_open();
	t_loop();
	t_late();
	t_lost();
	t_wrap();
	t_bounds();
	t_edges();
	printf(fails ? "FAIL test_pcmpool: %d\n" : "PASS test_pcmpool\n", fails);
	return fails != 0;
}
