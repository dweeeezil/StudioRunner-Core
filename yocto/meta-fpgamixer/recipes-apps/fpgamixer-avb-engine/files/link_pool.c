// SPDX-License-Identifier: MIT
/*
 * link_pool.c: see link.h. The port pool (D3, discovery proposal sec. 15.5):
 * dev is "pool:N", the block's first port (from 1, as devd numbers them);
 * the block is `channels` ports. libpcmpool (../fpgamixer-bridge-core) does
 * the rings; this is link_alsa.c's behaviour on top of it:
 *   to the core    queue blocks ahead of the PL; link_wait returns when one
 *                  has played (at most queue - 1 left), link_write adds one.
 *                  Written too late: restarted with the queue refilled as
 *                  silence (frames skipped: the PL zeroed them), an xrun;
 *   from the core  link_read waits for a whole block the PL has written.
 *                  More than a ring behind: restarted at the PL's frame, an
 *                  xrun.
 * Both wait on the pool's interrupt (every 1 ms) while the block is further
 * off than that, then sleep the frames that are left: the engine takes the
 * time of each block when it is woken, so it must be woken on the block's
 * boundary, as the formatter's interrupt did, not up to a millisecond later
 * (the first pool run of test_engine.py re-centred and clicked).
 * Nothing for STALL_MS (the PL stopped): restarted, a stall. The pool is
 * opened per direction.
 */
#define _GNU_SOURCE
#include "link.h"
#include "pcmpool.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define STALL_MS 500
#define NEAR     48              /* frames: within one interrupt, sleep instead */

struct link {
	struct pool *pool;
	struct pool_block b;
	int to_core;
	unsigned int channels, period, queue;
	struct link_counts n;
};

static double mono(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

static void start(struct link *l)
{
	pool_restart(&l->b, l->to_core ? (long)l->queue * l->period : 0);
}

struct link *link_open(const char *dev, int to_core, unsigned int channels,
		       unsigned int period, unsigned int periods, unsigned int queue)
{
	struct link *l;
	char *end;
	long first;

	(void)periods;
	if (strncmp(dev, "pool:", 5) || (first = strtol(dev + 5, &end, 10)) < 1 || *end) {
		fprintf(stderr, "link %s: not pool:N (the first port, from 1)\n", dev);
		return NULL;
	}
	l = calloc(1, sizeof *l);
	if (!l)
		return NULL;
	*l = (struct link){ .to_core = to_core, .channels = channels, .period = period,
			    .queue = queue };
	l->pool = pool_open(NULL);
	if (!l->pool)
		goto fail;
	if (pool_block_init(&l->b, l->pool, to_core, (unsigned int)first - 1, channels)) {
		fprintf(stderr, "link %s: %u ports don't fit the pool's %u\n", dev, channels,
			pool_ports(l->pool));
		goto fail;
	}
	if ((long)queue * period + POOL_LEAD >= (long)pool_ring(l->pool)) {
		fprintf(stderr, "link %s: a queue of %u x %u frames is more than the ring\n",
			dev, queue, period);
		goto fail;
	}
	start(l);
	return l;
fail:
	link_close(l);
	return NULL;
}

void link_close(struct link *l)
{
	if (!l)
		return;
	pool_close(l->pool);
	free(l);
}

/* -1 if the pool can't be waited on; 0 woken or not, 1 on a stall. `left`:
 * frames until what we wait for is there (the PL's frames, 48 kHz). */
static int wait_tick(struct link *l, double since, long left)
{
	int r;

	if (left <= NEAR) {
		struct timespec ts = { 0, left * 1000000000L / POOL_RATE + 2000 };
		nanosleep(&ts, NULL);
		return mono() - since > STALL_MS / 1000.0;
	}
	r = pool_wait(l->pool, 100, NULL);

	if (r < 0) {
		fprintf(stderr, "link: pool wait: %s\n", strerror(errno));
		return -1;
	}
	return mono() - since > STALL_MS / 1000.0;
}

int link_wait(struct link *l)
{
	const long low = (long)(l->queue - 1) * l->period;
	double t0 = mono();

	for (;;) {
		long q = pool_queued(&l->b);
		int r;

		if (q < POOL_LEAD) {
			l->n.xruns++;
			start(l);
			return 0;
		}
		if (q <= low)
			return 1;
		r = wait_tick(l, t0, q - low);
		if (r < 0)
			return -1;
		if (r > 0) {
			l->n.stalls++;
			start(l);
			return 0;
		}
	}
}

int link_write(struct link *l, const int32_t *block)
{
	long w = pool_write(&l->b, block, l->period);

	if (w == -EPIPE) {
		l->n.xruns++;
		start(l);
		return 0;
	}
	if (w < 0)
		return 1;              /* no room: more than a ring queued, can't be */
	l->n.blocks++;
	return 1;
}

int link_read(struct link *l, int32_t *block)
{
	double t0 = mono();

	for (;;) {
		long a = pool_avail(&l->b);
		int r;

		if (a < 0) {
			l->n.xruns++;
			start(l);
			return 0;
		}
		if (a >= (long)l->period) {
			if (pool_read(&l->b, block, l->period) < 0) {
				l->n.xruns++;
				start(l);
				return 0;
			}
			l->n.blocks++;
			return 1;
		}
		r = wait_tick(l, t0, (long)l->period - a);
		if (r < 0)
			return -1;
		if (r > 0) {
			l->n.stalls++;
			start(l);
			return 0;
		}
	}
}

const struct link_counts *link_counts(const struct link *l)
{
	return &l->n;
}
