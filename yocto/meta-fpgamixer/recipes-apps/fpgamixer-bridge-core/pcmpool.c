// SPDX-License-Identifier: MIT
/* pcmpool.c: see pcmpool.h. */
#define _GNU_SOURCE
#include "pcmpool.h"

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/timerfd.h>
#include <unistd.h>

#define SIM_TICK_NS 1000000L           /* the simulated pool's wake-up: 1 ms */

struct pool {
	int fd;                        /* the device, or the simulated pool's file */
	int wake;                      /* what poll() waits on: fd, or a timerfd (sim) */
	int sim;
	unsigned int ports, ring;
	const volatile uint32_t *status;
	int32_t *rx;                   /* the ring into the core */
	const int32_t *tx;             /* the ring out of the core */
	size_t ring_bytes;
	int64_t now, rx_next, tx_last; /* the last values seen, unwrapped */
};

static uint32_t rd(const struct pool *p, unsigned int off)
{
	/* acquire: the ring's contents are read only after the counter that
	 * says they are ready (LDAR; allowed on device memory too) */
	return __atomic_load_n(&p->status[off / 4], __ATOMIC_ACQUIRE);
}

uint32_t pool_stat(const struct pool *p, unsigned int offset)
{
	return offset < POOL_STATUS_LEN ? rd(p, offset & ~3u) : 0;
}

static int64_t unwrap(int64_t *last, uint32_t now)
{
	*last += (int32_t)(now - (uint32_t)*last);
	return *last;
}

int64_t pool_now(struct pool *p)     { return unwrap(&p->now, rd(p, POOL_FRAMES)); }
int64_t pool_rx_next(struct pool *p) { return unwrap(&p->rx_next, rd(p, POOL_RX_NEXT)); }
int64_t pool_tx_last(struct pool *p) { return unwrap(&p->tx_last, rd(p, POOL_TX_LAST)); }

unsigned int pool_ports(const struct pool *p) { return p->ports; }
unsigned int pool_ring(const struct pool *p)  { return p->ring; }
int pool_fd(const struct pool *p)             { return p->wake; }

static void *map(int fd, size_t len, int prot, unsigned long off)
{
	void *m = mmap(NULL, len, prot, MAP_SHARED, fd, (off_t)off);
	return m == MAP_FAILED ? NULL : m;
}

struct pool *pool_open(const char *dev)
{
	struct pool *p = calloc(1, sizeof *p);
	const char *path;
	uint32_t id, log2;
	int err = 0;

	if (!p)
		return NULL;
	if (!dev)
		dev = getenv(POOL_ENV);
	if (!dev || !*dev)
		dev = POOL_DEV;
	p->sim = !strncmp(dev, "sim:", 4);
	path = p->sim ? dev + 4 : dev;
	p->fd = p->wake = -1;

	p->fd = open(path, (p->sim ? O_RDWR : O_RDWR | O_NONBLOCK) | O_CLOEXEC);
	if (p->fd < 0) {
		err = errno;
		fprintf(stderr, "pool %s: %s\n", path, strerror(err));
		goto fail;
	}
	p->status = map(p->fd, POOL_STATUS_LEN, PROT_READ, POOL_MAP_STATUS);
	if (!p->status) {
		err = errno;
		fprintf(stderr, "pool %s: status: %s\n", path, strerror(err));
		goto fail;
	}
	id = rd(p, POOL_ID);
	log2 = rd(p, POOL_RING_LOG2);
	p->ports = rd(p, POOL_CONFIG) & 0xFFFF;
	if (id != POOL_STAT_ID || !p->ports || p->ports > POOL_SLOTS || log2 < 2 || log2 > 16) {
		err = ENODEV;
		fprintf(stderr, "pool %s: not a port pool (ID %08x, %u ports, ring 2^%u)\n",
			path, id, p->ports, log2);
		goto fail;
	}
	p->ring = 1u << log2;
	p->ring_bytes = (size_t)p->ring * POOL_SLOTS * 4;
	p->rx = map(p->fd, p->ring_bytes, PROT_READ | PROT_WRITE, POOL_MAP_RX);
	p->tx = map(p->fd, p->ring_bytes, PROT_READ, POOL_MAP_TX);
	if (!p->rx || !p->tx) {
		err = errno;
		fprintf(stderr, "pool %s: rings: %s\n", path, strerror(err));
		goto fail;
	}
	if (p->sim) {
		struct itimerspec t = { { 0, SIM_TICK_NS }, { 0, SIM_TICK_NS } };
		p->wake = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
		if (p->wake < 0 || timerfd_settime(p->wake, 0, &t, NULL) < 0) {
			err = errno;
			fprintf(stderr, "pool %s: timer: %s\n", path, strerror(err));
			goto fail;
		}
	} else {
		p->wake = p->fd;
	}
	p->now = rd(p, POOL_FRAMES);
	p->rx_next = rd(p, POOL_RX_NEXT);
	p->tx_last = rd(p, POOL_TX_LAST);
	return p;
fail:
	pool_close(p);
	errno = err;
	return NULL;
}

void pool_close(struct pool *p)
{
	if (!p)
		return;
	if (p->rx)
		munmap(p->rx, p->ring_bytes);
	if (p->tx)
		munmap((void *)p->tx, p->ring_bytes);
	if (p->status)
		munmap((void *)p->status, POOL_STATUS_LEN);
	if (p->sim && p->wake >= 0)
		close(p->wake);
	if (p->fd >= 0)
		close(p->fd);
	free(p);
}

int pool_wait(struct pool *p, int timeout_ms, unsigned int *missed)
{
	struct pollfd pfd = { .fd = p->wake, .events = POLLIN };
	uint64_t n64 = 0;
	uint32_t n32 = 0;
	ssize_t r;
	int k;

	if (missed)
		*missed = 0;
	k = poll(&pfd, 1, timeout_ms);
	if (k < 0)
		return errno == EINTR ? 0 : -1;
	if (k == 0)
		return 0;
	/* the driver: a u32 count of interrupts since the last read; a
	 * timerfd: a u64 count of expiries */
	if (p->sim) {
		r = read(p->wake, &n64, sizeof n64);
		n32 = (uint32_t)n64;
	} else {
		r = read(p->wake, &n32, sizeof n32);
	}
	if (r < 0)
		return errno == EAGAIN || errno == EINTR ? 0 : -1;
	if (missed && n32 > 1)
		*missed = n32 - 1;
	return 1;
}

/* ----- blocks ----- */

int pool_block_init(struct pool_block *b, struct pool *p, int to_core,
		    unsigned int first, unsigned int count)
{
	if (!count || first >= p->ports || count > p->ports - first)
		return -EINVAL;
	*b = (struct pool_block){ .p = p, .first = first, .count = count, .to_core = to_core };
	pool_restart(b, 0);
	return 0;
}

void pool_restart(struct pool_block *b, long queue)
{
	if (b->to_core) {
		if (queue < POOL_LEAD)
			queue = POOL_LEAD;
		if (queue > (long)b->p->ring - 1)
			queue = b->p->ring - 1;
		b->pos = pool_rx_next(b->p) + queue;
	} else {
		b->pos = pool_tx_last(b->p) + 1;
	}
}

long pool_queued(struct pool_block *b)
{
	return (long)(b->pos - pool_rx_next(b->p));
}

long pool_write(struct pool_block *b, const int32_t *in, long n)
{
	struct pool *p = b->p;
	int64_t next = pool_rx_next(p);
	long room, k;

	if (b->pos - next < POOL_LEAD) {
		b->late++;
		return -EPIPE;
	}
	room = (long)(next + p->ring - b->pos);
	if (n <= 0)
		return 0;
	if (room <= 0)
		return -EAGAIN;
	if (n > room)
		n = room;
	for (k = 0; k < n; k++) {
		int32_t *slot = p->rx + (size_t)((b->pos + k) & (p->ring - 1)) * POOL_SLOTS + b->first;
		memcpy(slot, in + (size_t)k * b->count, b->count * sizeof *in);
	}
	/* the PL reads the ring over AXI: the frames are out of the CPU's
	 * buffers before the PL can be told about them (it never is: it fetches
	 * by time, which the margin of POOL_LEAD covers) */
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	b->pos += n;
	return n;
}

void pool_skip(struct pool_block *b, long n)
{
	if (n > 0)
		b->pos += n;
}

/* The oldest frame still whole in the ring out of the core: the PL may be
 * writing frame TX_LAST + 1 over frame TX_LAST + 1 - R right now. */
static int64_t oldest(struct pool *p, int64_t last)
{
	return last + 2 - p->ring;
}

long pool_avail(struct pool_block *b)
{
	int64_t last = pool_tx_last(b->p);

	if (b->pos < oldest(b->p, last)) {
		b->lost++;
		return -EPIPE;
	}
	return (long)(last + 1 - b->pos);
}

long pool_read(struct pool_block *b, int32_t *out, long n)
{
	struct pool *p = b->p;
	long have = pool_avail(b), k;

	if (have < 0)
		return have;
	if (n > have)
		n = have;
	for (k = 0; k < n; k++) {
		const int32_t *slot = p->tx + (size_t)((b->pos + k) & (p->ring - 1)) * POOL_SLOTS + b->first;
		memcpy(out + (size_t)k * b->count, slot, b->count * sizeof *out);
	}
	/* still whole? the PL may have come round while they were copied */
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	if (n > 0 && b->pos < oldest(p, pool_tx_last(p))) {
		b->lost++;
		return -EPIPE;
	}
	b->pos += n;
	return n;
}
