// SPDX-License-Identifier: MIT
/*
 * test_link.c: link_alsa.c against a made-up sound card with a made-up clock
 * (the few alsa-lib calls it uses, below). The card moves a block per 2 ms,
 * like the FPGA link's. Checks what the timing rests on: when each side is
 * woken, how much is queued, and that a break or a silent card is restarted.
 *   gcc -I <alsa headers> test_link.c link_alsa.c        (no libasound)
 */
#include "link.h"

#include <alsa/asoundlib.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define P  96
#define CH 8

static int checks, fails;
#define CHECK(x) do { checks++; if (!(x)) { fails++; \
	printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #x); } } while (0)

struct _snd_pcm {
	int play, running, xrun;
	long period, buffer, avail_min, start_threshold;
	long level;                     /* frames waiting: to be played, or read */
	int opens, starts, drops;
};
static struct _snd_pcm card;
static int64_t ms;                      /* the made-up time */
static int stuck, gone, refuse;         /* the card: silent until it is restarted; unplugged; no such geometry */
static long last_first;                 /* the first sample written last */

/* one block's time: the card plays or records a period */
static void tick(void)
{
	ms += 2;
	if (!card.running || stuck)
		return;
	if (card.play) {
		card.level -= card.period;
		if (card.level <= 0)            /* stop_threshold: the buffer is empty */
			card.xrun = 1;
	} else {
		card.level += card.period;
		if (card.level >= card.buffer)
			card.xrun = 1;
	}
	if (card.xrun)
		card.running = 0;
}
static long avail(void) { return card.play ? card.buffer - card.level : card.level; }

int snd_pcm_open(snd_pcm_t **h, const char *n, snd_pcm_stream_t s, int mode)
{
	(void)n;
	if (mode != SND_PCM_NONBLOCK)
		return -EINVAL;
	memset(&card, 0, sizeof card);
	card.play = s == SND_PCM_STREAM_PLAYBACK;
	*h = &card;
	return 0;
}
int snd_pcm_close(snd_pcm_t *h) { (void)h; return 0; }
int snd_pcm_wait(snd_pcm_t *h, int timeout)
{
	const int64_t end = ms + timeout;
	for (;;) {
		if (gone)
			return -ENODEV;
		if (h->xrun)
			return -EPIPE;
		if (avail() >= h->avail_min)
			return 1;
		if (ms >= end)
			return 0;
		tick();
	}
}
int snd_pcm_prepare(snd_pcm_t *h)
{
	if (gone)
		return -ENODEV;
	h->xrun = h->running = 0;
	h->level = 0;
	return 0;
}
int snd_pcm_start(snd_pcm_t *h) { h->running = 1; h->starts++; return h->play && !h->level ? -EPIPE : 0; }
int snd_pcm_drop(snd_pcm_t *h) { stuck = 0; h->running = 0; h->drops++; return 0; }
snd_pcm_sframes_t snd_pcm_writei(snd_pcm_t *h, const void *b, snd_pcm_uframes_t n)
{
	if (h->xrun)
		return -EPIPE;
	if ((long)n > avail())
		return -EAGAIN;
	last_first = *(const int32_t *)b;
	h->level += n;
	return n;
}
snd_pcm_sframes_t snd_pcm_readi(snd_pcm_t *h, void *b, snd_pcm_uframes_t n)
{
	if (h->xrun)
		return -EPIPE;
	if ((long)n > avail())
		return -EAGAIN;
	memset(b, 1, n * CH * 4);
	h->level -= n;
	return n;
}
const char *snd_strerror(int e) { return strerror(-e); }
size_t snd_pcm_hw_params_sizeof(void) { return 16; }
size_t snd_pcm_sw_params_sizeof(void) { return 16; }
int snd_pcm_hw_params_any(snd_pcm_t *h, snd_pcm_hw_params_t *p) { (void)h; (void)p; return 0; }
int snd_pcm_hw_params_set_access(snd_pcm_t *h, snd_pcm_hw_params_t *p, snd_pcm_access_t a)
{ (void)h; (void)p; return a == SND_PCM_ACCESS_RW_INTERLEAVED ? 0 : -EINVAL; }
int snd_pcm_hw_params_set_format(snd_pcm_t *h, snd_pcm_hw_params_t *p, snd_pcm_format_t f)
{ (void)h; (void)p; return f == SND_PCM_FORMAT_S24_LE ? 0 : -EINVAL; }
int snd_pcm_hw_params_set_channels(snd_pcm_t *h, snd_pcm_hw_params_t *p, unsigned int c)
{ (void)h; (void)p; return c == CH ? 0 : -EINVAL; }
int snd_pcm_hw_params_set_rate(snd_pcm_t *h, snd_pcm_hw_params_t *p, unsigned int r, int d)
{ (void)h; (void)p; return r == 48000 && !d ? 0 : -EINVAL; }
int snd_pcm_hw_params_set_period_size(snd_pcm_t *h, snd_pcm_hw_params_t *p, snd_pcm_uframes_t n, int d)
{ (void)p; (void)d; h->period = n; return refuse ? -EINVAL : 0; }
int snd_pcm_hw_params_set_buffer_size(snd_pcm_t *h, snd_pcm_hw_params_t *p, snd_pcm_uframes_t n)
{ (void)p; h->buffer = n; return 0; }
int snd_pcm_hw_params(snd_pcm_t *h, snd_pcm_hw_params_t *p) { (void)h; (void)p; return 0; }
int snd_pcm_sw_params_current(snd_pcm_t *h, snd_pcm_sw_params_t *p) { (void)h; (void)p; return 0; }
int snd_pcm_sw_params_set_avail_min(snd_pcm_t *h, snd_pcm_sw_params_t *p, snd_pcm_uframes_t n)
{ (void)p; h->avail_min = n; return 0; }
int snd_pcm_sw_params_set_start_threshold(snd_pcm_t *h, snd_pcm_sw_params_t *p, snd_pcm_uframes_t n)
{ (void)p; h->start_threshold = n; return 0; }
int snd_pcm_sw_params(snd_pcm_t *h, snd_pcm_sw_params_t *p) { (void)h; (void)p; return 0; }

int main(void)
{
	int32_t b[P * CH] = { 0 };
	struct link *l;
	int64_t t;

	/* to the core: 2 blocks queued after every write, one write per 2 ms */
	l = link_open("x", 1, CH, P, 4, 2);
	CHECK(l && card.running && card.level == 2 * P && card.start_threshold > card.buffer);
	for (int i = 0; i < 1000; i++) {
		t = ms;
		CHECK(link_wait(l) == 1 && ms == t + 2 && card.level == P);
		b[0] = i;
		CHECK(link_write(l, b) == 1 && card.level == 2 * P && last_first == i);
	}
	CHECK(link_counts(l)->blocks == 1000 && !link_counts(l)->xruns && !link_counts(l)->stalls);
	/* 2 ms late: still in time; the next wait doesn't wait */
	link_wait(l); link_write(l, b);
	card.level += P;                        /* (room for the late one) */
	tick();
	CHECK(link_wait(l) == 1);
	link_write(l, b);
	/* too late: it ran dry; restarted with silence, and on */
	for (int i = 0; i < 4; i++)
		tick();
	CHECK(card.xrun && link_wait(l) == 0 && link_counts(l)->xruns == 1);
	CHECK(card.running && card.level == 2 * P && last_first == 0);
	CHECK(link_wait(l) == 1 && link_write(l, b) == 1);
	/* it runs dry between the wake-up and the write */
	CHECK(link_wait(l) == 1);
	tick(); tick();
	CHECK(link_write(l, b) == 0 && link_counts(l)->xruns == 2 && card.level == 2 * P);
	/* no interrupts: noticed after half a second, restarted, counted */
	stuck = 1;
	card.level = 2 * P;
	t = ms;
	CHECK(link_wait(l) == 0 && ms - t >= 500 && ms - t < 510 && link_counts(l)->stalls == 1);
	CHECK(!stuck && card.running && card.level == 2 * P);
	CHECK(link_wait(l) == 1 && link_write(l, b) == 1);
	/* unplugged: give up */
	gone = 1;
	CHECK(link_wait(l) == -1 && link_counts(l)->xruns == 2);
	gone = 0;
	link_close(l);

	/* from the core */
	l = link_open("x", 0, CH, P, 4, 2);
	CHECK(l && card.running && card.avail_min == P);
	for (int i = 0; i < 1000; i++) {
		t = ms;
		b[0] = 0;
		CHECK(link_read(l, b) == 1 && ms == t + 2 && card.level == 0 && b[0]);
	}
	tick(); tick();                         /* late: two blocks at once */
	t = ms;
	CHECK(link_read(l, b) == 1 && link_read(l, b) == 1 && ms == t);
	for (int i = 0; i < 5; i++)
		tick();
	CHECK(card.xrun && link_read(l, b) == 0 && link_counts(l)->xruns == 1 && card.running);
	CHECK(link_read(l, b) == 1);
	stuck = 1;
	CHECK(link_read(l, b) == 0 && link_counts(l)->stalls == 1);
	CHECK(!stuck && link_read(l, b) == 1);
	link_close(l);

	refuse = 1;                             /* no other geometry will do */
	CHECK(!link_open("x", 1, CH, P, 4, 2));
	printf("%s: %d checks, %d failed\n", fails ? "FAIL" : "PASS", checks, fails);
	return fails != 0;
}
