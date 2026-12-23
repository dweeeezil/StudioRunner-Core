// SPDX-License-Identifier: MIT
/*
 * test_link_pool: link_pool.c (link.h on the port pool) against the
 * simulated pool (../fpgamixer-bridge-core/pcmpool_sim.c): blocks go round
 * through a loop in the simulated core, ports 1-8 back out on 9-16, and come
 * back in order, as they were written; a writer that is late, a reader more
 * than a ring behind and a pool that stops are each one restart, counted.
 *
 *   BC=../fpgamixer-bridge-core; gcc -O2 -Wall -Wextra -I$BC -o t test_link_pool.c \
 *       link_pool.c $BC/pcmpool.c $BC/pcmpool_sim.c -lpthread && ./t
 */
#define _GNU_SOURCE
#include "link.h"
#include "pcmpool.h"
#include "pcmpool_sim.h"

#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define CH     8
#define PERIOD 96

static int fails;
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("  FAIL %s:%d: ", __FILE__, __LINE__); \
	printf(__VA_ARGS__); printf("\n"); } } while (0)

static volatile int sim_stop;
static struct pool_sim_opts opts;
static char path[64];

static void *sim(void *arg)
{
	(void)arg;
	pool_sim_run(path, &opts, &sim_stop);
	return NULL;
}

static void nap_ms(long ms)
{
	struct timespec ts = { ms / 1000, (ms % 1000) * 1000000L };
	nanosleep(&ts, NULL);
}

static int32_t mark(long n, unsigned int c)
{
	return (int32_t)((n * 16 + c + 1) & 0x7FFFFF);
}

int main(void)
{
	struct pool_sim_loop loop = { 0, 8, CH };
	int32_t in[PERIOD * CH], out[PERIOD * CH];
	pthread_t t;
	char env[96];

	snprintf(path, sizeof path, "/tmp/test_link_pool_%d", (int)getpid());
	opts.loops = &loop;
	opts.n_loops = 1;
	pthread_create(&t, NULL, sim, NULL);
	nap_ms(100);
	snprintf(env, sizeof env, "sim:%s", path);
	setenv(POOL_ENV, env, 1);

	printf("open\n");
	CHECK(!link_open("hw:FPGAmixerLink2", 1, CH, PERIOD, 4, 2), "a card's name refused");
	CHECK(!link_open("pool:190", 1, CH, PERIOD, 4, 2), "ports 190-197 refused");
	CHECK(!link_open("pool:1", 1, CH, PERIOD, 4, 11), "a queue longer than the ring refused");
	struct link *to = link_open("pool:1", 1, CH, PERIOD, 4, 2);
	struct link *from = link_open("pool:9", 0, CH, PERIOD, 4, 2);
	CHECK(to && from, "opened");
	if (!to || !from)
		return 1;

	printf("round\n");
	long sent = 0, got = 0, first = -1, last = -1, order = 0;
	for (int i = 0; i < 500; i++) {          /* 1 s */
		int r = link_wait(to);
		CHECK(r == 1, "wait %d at %d", r, i);
		for (int f = 0; f < PERIOD; f++)
			for (unsigned int c = 0; c < CH; c++)
				in[f * CH + c] = mark(sent * PERIOD + f, c);
		CHECK(link_write(to, in) == 1, "write");
		sent++;
		/* read what has come round (the reader's pace is the same) */
		r = link_read(from, out);
		CHECK(r == 1, "read %d at %d", r, i);
		for (int f = 0; f < PERIOD; f++) {
			if (!out[f * CH])
				continue;
			long n = (out[f * CH] - 1) / 16;
			for (unsigned int c = 1; c < CH; c++)
				order += out[f * CH + c] != mark(n, c);
			if (first < 0)
				first = n;
			else
				order += n != last + 1;
			last = n;
			got++;
		}
	}
	CHECK(order == 0, "%ld frames out of order or wrong", order);
	CHECK(got > 480 * PERIOD, "frames back: %ld of %ld", got, sent * PERIOD);
	CHECK(link_counts(to)->xruns == 0 && link_counts(from)->xruns == 0, "no xruns");
	printf("  %ld blocks, latency %.1f ms\n", sent, (sent * PERIOD - last) / 48.0);

	printf("late writer\n");
	nap_ms(20);                               /* the queue was 4 ms */
	CHECK(link_wait(to) == 0 && link_counts(to)->xruns == 1, "one restart");
	CHECK(link_wait(to) == 1, "then wanted again");

	printf("reader a ring behind\n");
	nap_ms(30);                               /* the ring is 21 ms */
	CHECK(link_read(from, out) == 0 && link_counts(from)->xruns == 1, "one restart");
	CHECK(link_read(from, out) == 1, "then blocks again");

	printf("the pool stops\n");
	link_wait(to);                            /* late again (the reader's nap): queued afresh */
	sim_stop = 1;
	pthread_join(t, NULL);
	CHECK(link_read(from, out) == 0 && link_counts(from)->stalls == 1, "a stall");
	CHECK(link_wait(to) == 0 && link_counts(to)->stalls == 1, "a stall");

	link_close(to);
	link_close(from);
	unlink(path);
	printf(fails ? "FAIL test_link_pool: %d\n" : "PASS test_link_pool\n", fails);
	return fails != 0;
}
