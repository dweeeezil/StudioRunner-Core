// SPDX-License-Identifier: MIT
/*
 * test_bridge_pool: bridge_core's pool sides (D3 stage 3), on a PC against
 * the simulated pool. One direction runs from the pool to the pool: the
 * simulated core sends a pattern on ports 151-158 (out of the core), the
 * bridge reads them as its capture ("pool:151") and writes them as its
 * playback ("pool:11"), and the simulated core checks ports 11-18 (into the
 * core) frame by frame: every frame good, in order, no gaps after the
 * start. And a pool side that doesn't fit the pool, or isn't S24_LE, is
 * refused at the start (the restarts themselves are libpcmpool's, tested in
 * test_pcmpool.c).
 *
 *   gcc -O2 -Wall -Wextra -I<alsa headers> -o t test_bridge_pool.c bridge_core.c \
 *       pcmpool.c pcmpool_sim.c -L<alsa lib> -lasound -lpthread && ./t
 * (bridge_core needs alsa-lib to link; no ALSA device is opened.)
 */
#define _GNU_SOURCE
#include "bridge_core.h"
#include "pcmpool.h"
#include "pcmpool_sim.h"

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
	struct pool_sim_gen gen;
	struct pool_sim_counts counts;
};

static void *sim_thread(void *arg)
{
	struct sim *s = arg;
	pool_sim_run(s->path, &s->o, &s->stop);
	return NULL;
}

static void nap(double s)
{
	struct timespec ts = { (time_t)s, (long)((s - (time_t)s) * 1e9) };
	nanosleep(&ts, NULL);
}

static void run(const char *name, double seconds, int ring_log2, long *good, long *gaps,
		long *wrong, long *jumps)
{
	struct sim s = { .o = { .ring_log2 = ring_log2 } };
	char env[96];
	pthread_t tb;

	snprintf(s.path, sizeof s.path, "/tmp/test_bridge_pool_%d_%s", (int)getpid(), name);
	s.gen = (struct pool_sim_gen){ 150, 8 };
	s.o.gens = &s.gen;
	s.o.n_gens = 1;
	s.o.check = (struct pool_sim_gen){ 10, 8 };
	s.o.counts = &s.counts;
	pthread_create(&s.t, NULL, sim_thread, &s);
	nap(0.1);
	snprintf(env, sizeof env, "sim:%s", s.path);
	setenv(POOL_ENV, env, 1);

	struct bridge_dir d = {
		.name = name, .cap_dev = "pool:151", .play_dev = "pool:11",
		.cap_fmt = SND_PCM_FORMAT_S24_LE, .play_fmt = SND_PCM_FORMAT_S24_LE,
		.channels = 8, .rate = 48000, .period = 192, .periods = 4,
		.target = 384, .coarse = 192, .hold_s = 1.0, .update_s = 0.1,
	};
	bridge_stop = 0;
	bridge_failed = 0;
	pthread_create(&tb, NULL, bridge_run, &d);
	nap(seconds);
	bridge_stop = 1;
	pthread_join(tb, NULL);
	s.stop = 1;
	pthread_join(s.t, NULL);
	unlink(s.path);
	CHECK(!bridge_failed, "%s: the direction failed", name);
	*good = s.counts.good;
	*gaps = s.counts.gaps;
	*wrong = s.counts.wrong;
	*jumps = s.counts.jumps;
}

int main(void)
{
	long good, gaps, wrong, jumps;

	printf("steady\n");
	run("steady", 3.0, 10, &good, &gaps, &wrong, &jumps);
	CHECK(good > 3.0 * 48000 * 0.85, "good frames %ld", good);
	CHECK(gaps == 0 && wrong == 0 && jumps == 0, "gaps %ld wrong %ld jumps %ld", gaps, wrong, jumps);

	printf("bad ports\n");
	{
		struct sim s = { .o = { 0 } };
		char env[96];
		pthread_t tb;
		snprintf(s.path, sizeof s.path, "/tmp/test_bridge_pool_%d_bad", (int)getpid());
		pthread_create(&s.t, NULL, sim_thread, &s);
		nap(0.1);
		snprintf(env, sizeof env, "sim:%s", s.path);
		setenv(POOL_ENV, env, 1);
		struct bridge_dir d = {
			.name = "bad", .cap_dev = "pool:190", .play_dev = "pool:11",
			.cap_fmt = SND_PCM_FORMAT_S24_LE, .play_fmt = SND_PCM_FORMAT_S24_LE,
			.channels = 8, .rate = 48000, .period = 192, .periods = 4,
			.target = 384, .coarse = 192, .hold_s = 1.0, .update_s = 0.1,
		};
		bridge_stop = 0;
		bridge_failed = 0;
		pthread_create(&tb, NULL, bridge_run, &d);
		pthread_join(tb, NULL);
		CHECK(bridge_failed, "ports 190-197 of 192 refused");
		struct bridge_dir e = d;
		e.cap_dev = "pool:151";
		e.cap_fmt = SND_PCM_FORMAT_S32_LE;
		bridge_stop = 0;
		bridge_failed = 0;
		pthread_create(&tb, NULL, bridge_run, &e);
		pthread_join(tb, NULL);
		CHECK(bridge_failed, "a pool side in S32_LE refused");
		s.stop = 1;
		pthread_join(s.t, NULL);
		unlink(s.path);
	}

	printf(fails ? "FAIL test_bridge_pool: %d\n" : "PASS test_bridge_pool\n", fails);
	return fails != 0;
}
