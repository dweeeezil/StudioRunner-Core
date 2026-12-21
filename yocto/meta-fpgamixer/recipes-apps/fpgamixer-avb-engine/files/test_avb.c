// SPDX-License-Identifier: MIT
/*
 * test_avb.c: unit tests of aaf.c and avb_stream.c (no network, no clock).
 *   gcc -O2 -Wall -Wextra -fsanitize=address,undefined -o t test_avb.c \
 *       aaf.c avb_stream.c && ./t
 */
#include "avb_engine.h"

#include <stdio.h>
#include <stdlib.h>

static int fails, checks;
#define CHECK(c) do { checks++; if (!(c)) { fails++; \
	printf("%s:%d: %s\n", __func__, __LINE__, #c); } } while (0)

#define P    96
#define BNS  2000000LL
#define ID   0x00183E0506480003ULL
static const uint8_t MAC[6] = { 0x91, 0xE0, 0xF0, 0, 0xFE, 1 };

/* A sample that names its frame and channel; never 0. Both signs. */
static int32_t val(int64_t frame, unsigned int ch)
{
	uint32_t v = (uint32_t)((frame & 0xFFFFF) << 3 | ch) + 1;
	return (frame & 1) ? -(int32_t)(v & 0x7FFFFF) : (int32_t)(v & 0x7FFFFF);
}

static void test_header(void)
{
	/* laid out by hand from the field positions tools/aaf_check.py reads */
	static const uint8_t want[AAF_HDR] = {
		0x02, 0x81, 7, 0, 0x00, 0x18, 0x3E, 0x05, 0x06, 0x48, 0x00, 0x03,
		0xDE, 0xAD, 0xBE, 0xEF, 0x02, 0x50, 0x08, 24, 0x00, 0xC0, 0, 0 };
	uint8_t h[AAF_HDR];

	aaf_header(h, ID, AAF_INT32, 8);
	aaf_stamp(h, 7, 0xDEADBEEF);
	CHECK(!memcmp(h, want, AAF_HDR));
	CHECK(aaf_stream_id(h) == ID && aaf_seq(h) == 7 && aaf_ptime(h) == 0xDEADBEEF);
	CHECK(aaf_pdu_bytes(AAF_INT32, 8) == 216 && aaf_pdu_bytes(AAF_INT24, 8) == 168);
	aaf_header(h, ID, AAF_INT24, 8);
	CHECK(h[16] == 3 && h[20] == 0 && h[21] == 144);
}

static void test_matches(void)
{
	uint8_t want[AAF_HDR], h[AAF_MAX_PDU] = { 0 };
	static const int bad[] = { 0, 16, 17, 18, 20, 21 };

	aaf_header(want, ID, AAF_INT32, 8);
	memcpy(h, want, AAF_HDR);
	aaf_stamp(h, 9, 123);
	CHECK(aaf_matches(h, 216, want));
	CHECK(!aaf_matches(h, 215, want));
	CHECK(!aaf_matches(h, 10, want));
	h[19] = 32; h[22] = 0x05; h[23] = 1;            /* bit depth, evt, reserved */
	CHECK(aaf_matches(h, 216, want));
	h[1] |= 0x08;                                   /* mr: the talker restarted its clock */
	CHECK(aaf_matches(h, 216, want));
	for (unsigned int i = 0; i < sizeof bad / sizeof *bad; i++) {
		h[bad[i]] ^= 1;
		CHECK(!aaf_matches(h, 216, want));
		h[bad[i]] ^= 1;
	}
	h[1] ^= 0x10; CHECK(!aaf_matches(h, 216, want)); h[1] ^= 0x10;  /* version */
	h[1] ^= 0x80; CHECK(!aaf_matches(h, 216, want)); h[1] ^= 0x80;  /* no stream ID */
	h[22] |= 0x10; CHECK(!aaf_matches(h, 216, want));               /* sparse timestamps */
}

static void test_samples(void)
{
	enum { CH = 7, STRIDE = 11, FR = 6 };
	int32_t in[STRIDE * FR], back[CH * FR];
	uint8_t w[CH * FR * 4 + 8];

	for (int f = AAF_INT32; f <= AAF_INT24; f++) {
		const unsigned int b = aaf_sample_bytes(f);
		for (int i = 0; i < STRIDE * FR; i++)
			in[i] = i == 0 ? 0x7FFFFF : i == 1 ? -0x800000 : i == 2 ? -1 :
				(int32_t)((uint32_t)rand() << 9) >> 8;
		memset(w, 0xEE, sizeof w);
		aaf_pack(w, in, STRIDE, CH, FR, f);
		for (int n = 0; n < CH * FR; n++) {
			uint32_t v = (uint32_t)in[n / CH * STRIDE + n % CH];
			CHECK(w[n * b] == (uint8_t)(v >> 16) && w[n * b + 1] == (uint8_t)(v >> 8) &&
			      w[n * b + 2] == (uint8_t)v && (b == 3 || w[n * b + 3] == 0));
		}
		CHECK(w[CH * FR * b] == 0xEE);          /* wrote no further */
		aaf_unpack(back, w, CH, FR, f);
		for (int n = 0; n < CH * FR; n++)
			CHECK(back[n] == in[n / CH * STRIDE + n % CH]);
		/* the link cards leave the top byte 0 on negative samples */
		uint8_t w2[sizeof w];
		memset(w2, 0xEE, sizeof w2);
		for (int i = 0; i < STRIDE * FR; i++)
			in[i] &= 0xFFFFFF;
		aaf_pack(w2, in, STRIDE, CH, FR, f);
		CHECK(!memcmp(w, w2, sizeof w));
	}
	/* 32 bits deep: the top 24 are taken */
	const uint8_t deep[4] = { 0xFF, 0xFF, 0xFE, 0xFF };
	aaf_unpack(back, deep, 1, 1, AAF_INT32);
	CHECK(back[0] == -2);
}

static void test_timeline(void)
{
	struct avb_timeline tl;
	int64_t now = 5000000000LL;

	avb_timeline_init(&tl, P);
	CHECK(tl.period_ns == BNS);
	CHECK(!avb_timeline_tick(&tl, now) && tl.frame == 0 && tl.t_ns == now);

	/* wake-ups 0-300 us late: the timeline stays with the earliest */
	for (int i = 1; i <= 2000; i++) {
		now += BNS;
		CHECK(!avb_timeline_tick(&tl, now + rand() % 300000));
		CHECK(tl.frame == (int64_t)i * P);
	}
	CHECK(llabs(tl.t_ns - now) < 40000);

	/* the audio clock 100 ppm off: followed, without a step */
	for (int i = 0; i < 20000; i++) {
		now += BNS + 200;
		avb_timeline_tick(&tl, now + rand() % 50000);
	}
	CHECK(tl.steps == 0 && llabs(tl.t_ns - now) < 80000);

	/* restarted: the frames go on, the time starts anew */
	struct avb_timeline u;
	avb_timeline_init(&u, P);
	avb_timeline_restart(&u);
	CHECK(!avb_timeline_tick(&u, 1000) && u.frame == 0);
	CHECK(!avb_timeline_tick(&u, 1000 + BNS) && u.frame == P);
	avb_timeline_restart(&u);
	CHECK(!avb_timeline_tick(&u, 777) && u.frame == 2 * P && u.t_ns == 777 && !u.steps);
	/* that was a late one: right with the next */
	CHECK(!avb_timeline_tick(&u, BNS) && u.t_ns == BNS);

	/* the first wake-up 1.2 ms late: right with the next one, and steady by
	 * the time anything is sent */
	avb_timeline_init(&u, P);
	avb_timeline_tick(&u, 1200000);
	for (int i = 1; i < AVB_SETTLE_BLOCKS; i++) {
		CHECK(avb_timeline_settling(&u));
		CHECK(!avb_timeline_tick(&u, i * BNS + (i % 7 ? 40000 : 5000)));
	}
	CHECK(!avb_timeline_settling(&u) && !u.steps);
	CHECK(llabs(u.t_ns - (AVB_SETTLE_BLOCKS - 1) * BNS) <= 6000);
	/* afterwards an earlier one moves it only slowly */
	int64_t before = u.t_ns;
	avb_timeline_tick(&u, AVB_SETTLE_BLOCKS * BNS - 100000);
	CHECK(llabs(u.t_ns - before - BNS) <= 500);

	/* one wake-up 5 ms late: nothing happens */
	now += BNS;
	CHECK(!avb_timeline_tick(&tl, now + 5000000));
	for (int i = 0; i < 10; i++) {
		now += BNS;
		CHECK(!avb_timeline_tick(&tl, now));
	}

	/* the time jumps back 37 s: at once */
	int64_t f = tl.frame;
	now += BNS - 37000000000LL;
	CHECK(avb_timeline_tick(&tl, now) && tl.t_ns == now && tl.frame == f + P);
	/* forward 1 h: after 8 blocks */
	now += 3600000000000LL;
	int n = 0;
	do { now += BNS; n++; } while (!avb_timeline_tick(&tl, now) && n < 100);
	CHECK(n == 8 && tl.t_ns == now && tl.steps == 2);
	now += BNS;
	CHECK(!avb_timeline_tick(&tl, now) && tl.t_ns == now);
}

/* ----- a talker and a listener on a made-up network ----- */

struct rig {
	struct avb_tx_stream tx;
	struct avb_rx_stream *rx;
	uint8_t pdu[AAF_MAX_PDU];
	int64_t sent;                   /* the talker's next frame */
	int64_t t0;                     /* gPTP time of the talker's frame 0 */
	int64_t frame, t_ns;            /* the listener's block */
	int32_t out[P * 10];
};

static void rig_init(struct rig *r, enum aaf_format f, int64_t offset_ns)
{
	memset(r, 0, sizeof *r);
	r->rx = malloc(sizeof *r->rx);
	avb_tx_init(&r->tx, ID, MAC, f, 8, 0);
	avb_rx_init(r->rx, ID, f, 8, 1);
	r->t_ns = 0xFFFFF000LL;         /* the 32-bit timestamp wraps early on */
	r->t0 = r->t_ns + offset_ns;
	r->tx.seq = 250;
}

/* The talker's next packet; `ts_err` ns wrong; delivered unless dropped. */
static void rig_packet(struct rig *r, int64_t ts_err, int deliver)
{
	int32_t in[AAF_FRAMES * 8];

	for (int i = 0; i < AAF_FRAMES * 8; i++)
		in[i] = val(r->sent + i / 8, i % 8);
	avb_tx_packet(&r->tx, r->pdu, in, 8, r->t0 + r->sent * 125000 / 6 + ts_err);
	r->sent += AAF_FRAMES;
	if (deliver)
		avb_rx_packet(r->rx, r->pdu, r->tx.bytes, r->frame, r->t_ns);
}

static void rig_read(struct rig *r)
{
	for (int i = 0; i < P * 10; i++)
		r->out[i] = 0x5555;
	avb_rx_read(r->rx, r->frame, P, r->out, 10);
	r->frame += P;
	r->t_ns += BNS;
}

/* Frames of the last block that hold the talker's frame `from` + n exactly;
 * -1 if any holds anything that is neither that nor silence. */
static int rig_good(const struct rig *r, int64_t from)
{
	int good = 0;
	for (int f = 0; f < P; f++) {
		int ok = 1, zero = 1;
		if (r->out[f * 10] != 0x5555 || r->out[f * 10 + 9] != 0x5555)
			return -1;              /* somebody else's channels */
		for (int c = 0; c < 8; c++) {
			ok &= r->out[f * 10 + 1 + c] == val(from + f, c);
			zero &= r->out[f * 10 + 1 + c] == 0;
		}
		if (!ok && !zero)
			return -1;
		good += ok;
	}
	return good;
}

/* n healthy blocks; how many were complete. `shift`: the talker's frame at
 * the listener's frame 0, negated. */
static int rig_run(struct rig *r, int n, int64_t shift)
{
	int complete = 0;
	while (n--) {
		int64_t f = r->frame;
		for (int i = 0; i < P / 6; i++)
			rig_packet(r, rand() % 4001 - 2000, 1);
		rig_read(r);
		complete += rig_good(r, f - shift) == P;
	}
	return complete;
}

static void test_receive(void)
{
	/* The talker's frame 0 is presented 1 ms + 5 us (48.24 frames) after the
	 * listener's: it must land on frame 48. */
	for (int f = AAF_INT32; f <= AAF_INT24; f++) {
		struct rig r;
		rig_init(&r, f, 1005000);
		rig_run(&r, 1, 48);
		CHECK(rig_good(&r, -48) == 48 && r.out[1] == 0);  /* half silence, half audio */
		CHECK(rig_run(&r, 1000, 48) == 1000);
		CHECK(r.rx->packets == 1001 * 16 && !r.rx->lost && !r.rx->late &&
		      !r.rx->early && !r.rx->resyncs && !r.rx->stops && !r.rx->bad_format);
		free(r.rx);
	}
}

static void test_alignment(void)
{
	/* Two talkers, different phase, latency and start: the same moment
	 * comes out in the same frame. */
	struct rig a, b;
	rig_init(&a, AAF_INT32, 1000000);
	rig_init(&b, AAF_INT24, 1000000 + 125000 * 3 + 7000);   /* 18.3 frames later */
	CHECK(rig_run(&a, 50, 48) >= 49);
	CHECK(rig_run(&b, 50, 48 + 18) >= 49);
	free(a.rx); free(b.rx);
}

static void test_lost(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	int64_t f = r.frame;
	for (int i = 0; i < 16; i++)
		rig_packet(&r, 0, i != 2 && i != 3 && i != 5);
	rig_read(&r);                           /* frames 48+12..24 and 48+30..36 missing */
	CHECK(rig_good(&r, f - 48) == P - 18);
	CHECK(r.rx->lost == 3 && !r.rx->resyncs);
	CHECK(rig_run(&r, 50, 48) == 50);
	free(r.rx);
}

static void test_reordered(void)
{
	struct rig r;
	uint8_t held[AAF_MAX_PDU];
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	int64_t f = r.frame;
	for (int i = 0; i < 16; i++) {
		rig_packet(&r, 0, i != 4);
		if (i == 4)
			memcpy(held, r.pdu, sizeof held);
		if (i == 5) {                   /* late by one, and again */
			avb_rx_packet(r.rx, held, r.tx.bytes, r.frame, r.t_ns);
			avb_rx_packet(r.rx, held, r.tx.bytes, r.frame, r.t_ns);
		}
	}
	rig_read(&r);
	CHECK(rig_good(&r, f - 48) == P);
	CHECK(r.rx->lost == 1);                 /* counted when it was passed over, once */
	CHECK(rig_run(&r, 50, 48) == 50 && !r.rx->resyncs);
	free(r.rx);
}

static void test_stop_start(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	for (int b = 0; b < 40; b++) {
		int64_t f = r.frame;
		rig_read(&r);
		CHECK(rig_good(&r, f - 48) == (b == 0 ? 48 : 0));
	}
	CHECK(r.rx->stops == 1 && !r.rx->locked);
	/* back after 80 ms, its numbering restarted, 7 frames later in time */
	r.sent = 0;
	r.tx.seq = 99;
	r.t0 = r.t_ns + 1000000 + 7 * 125000 / 6;
	CHECK(rig_run(&r, 50, r.frame + 48 + 7) >= 49);
	CHECK(!r.rx->resyncs && r.rx->stops == 1 && !r.rx->lost);
	free(r.rx);
}

static void test_time_jump(void)
{
	/* The talker's gPTP time jumps 1 s: the timestamps are far off for a few
	 * packets, then the listener's own time (same network) has jumped too. */
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	r.t0 += 1000000000;
	for (int i = 0; i < 3; i++)
		rig_packet(&r, 0, 1);           /* placed by their number meanwhile */
	CHECK(!r.rx->resyncs);
	r.t_ns += 1000000000;
	int64_t f = r.frame;
	for (int i = 3; i < 16; i++)
		rig_packet(&r, 0, 1);
	rig_read(&r);
	CHECK(rig_good(&r, f - 48) == P);
	CHECK(rig_run(&r, 50, 48) == 50 && !r.rx->resyncs);

	/* The talker re-times for good, 480 frames: believed at the 4th packet. */
	r.t0 += 10000000;
	rig_run(&r, 30, 48 + 480);
	CHECK(r.rx->resyncs == 1);
	CHECK(rig_run(&r, 50, 48 + 480) == 50);
	free(r.rx);
}

static void test_outlier(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	int64_t f = r.frame;
	for (int i = 0; i < 16; i++)
		rig_packet(&r, i == 7 ? 900000 : 0, 1);
	rig_read(&r);
	CHECK(rig_good(&r, f - 48) == P && !r.rx->resyncs);
	CHECK(rig_run(&r, 10, 48) == 10);
	for (int i = 0; i < 160; i++)           /* many, but never running */
		rig_packet(&r, i % 5 == 0 ? -700000 : 0, 1), i % 16 == 15 ? rig_read(&r) : (void)0;
	CHECK(!r.rx->resyncs && rig_run(&r, 10, 48) == 10);
	free(r.rx);
}

static void test_uncertain(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 10, 48);
	int64_t f = r.frame;
	for (int i = 0; i < 16; i++) {          /* tu, or no timestamp at all */
		rig_packet(&r, 500000000, 0);
		if (i & 1) r.pdu[3] |= 1; else r.pdu[1] &= ~1;
		avb_rx_packet(r.rx, r.pdu, r.tx.bytes, r.frame, r.t_ns);
	}
	rig_read(&r);
	CHECK(rig_good(&r, f - 48) == P && !r.rx->resyncs);
	/* never a start on such a packet */
	struct rig q;
	rig_init(&q, AAF_INT32, 1000000);
	rig_packet(&q, 0, 0);
	q.pdu[3] |= 1;
	avb_rx_packet(q.rx, q.pdu, q.tx.bytes, q.frame, q.t_ns);
	CHECK(!q.rx->locked);
	free(r.rx); free(q.rx);
}

static void test_drift(void)
{
	/* A talker 100 ppm off our media clock: no glitch until it is 4 frames
	 * out, then a re-centring; 100 ppm is 4.8 frames/s. */
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	double t = r.t0;
	for (int b = 0; b < 5000; b++) {        /* 10 s: 48 frames of drift */
		for (int i = 0; i < 16; i++) {
			r.t0 = (int64_t)t - r.sent * 125000 / 6;
			rig_packet(&r, 0, 1);
			t += 125000 * (1 + 100e-6);
		}
		rig_read(&r);
	}
	CHECK(r.rx->resyncs >= 10 && r.rx->resyncs <= 12);
	CHECK(!r.rx->lost && !r.rx->late && !r.rx->early && !r.rx->stops);
	free(r.rx);
}

static int64_t frames(int64_t n) { return n * 125000 / 6; }

static void test_too_late_too_early(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, -5000000);      /* presented 5 ms ago */
	rig_run(&r, 5, 0);
	CHECK(r.rx->late > 0);
	for (int i = 0; i < P * 10; i++)
		CHECK(r.out[i] == ((i % 10 == 0 || i % 10 == 9) ? 0x5555 : 0));
	free(r.rx);
	rig_init(&r, AAF_INT32, 100000000);     /* in 100 ms: beyond the ring */
	rig_run(&r, 5, 0);
	CHECK(r.rx->early == 5 * 16);
	free(r.rx);
	/* half late: a packet across the block's start keeps its second half */
	rig_init(&r, AAF_INT32, -3 * 125000 / 6);
	rig_packet(&r, 0, 1);
	rig_read(&r);
	CHECK(rig_good(&r, 3) == 3 && r.rx->late == 1);
	for (int b = 0; b < 12; b++) {          /* the late half doesn't come out later */
		rig_read(&r);
		CHECK(rig_good(&r, 0) == 0);
	}
	free(r.rx);
	/* the last place in the ring, and one past it */
	rig_init(&r, AAF_INT32, frames(AVB_RING_FRAMES - AAF_FRAMES));
	rig_packet(&r, 0, 1);
	CHECK(!r.rx->early);
	free(r.rx);
	rig_init(&r, AAF_INT32, frames(AVB_RING_FRAMES - AAF_FRAMES + 1));
	rig_packet(&r, 0, 1);
	CHECK(r.rx->early == 1);
	free(r.rx);
}

static void test_spare_and_slips(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);       /* 48 frames ahead */
	CHECK(r.rx->spare == AVB_SPARE_NONE);
	rig_run(&r, 3, 48);
	CHECK(r.rx->spare == 48);
	r.rx->spare = AVB_SPARE_NONE;
	rig_packet(&r, 0, 0);                   /* one lost: the next has 6 more */
	rig_packet(&r, 0, 1);
	CHECK(r.rx->spare == 54);
	free(r.rx);
	/* only drift counts as a slip: a talker that jumps is a re-centring */
	rig_init(&r, AAF_INT32, 1000000);
	rig_run(&r, 5, 48);
	r.t0 += 1000000;
	rig_run(&r, 5, 96);
	CHECK(r.rx->resyncs == 1 && r.rx->slips == 0);
	free(r.rx);
}

/* ----- tables of streams ----- */

/* room for the packets, without a network */
static void pkt_tx_fake(struct pkt_tx *n)
{
	const unsigned int slots = P / AAF_FRAMES * AVB_MAX_STREAMS;
	n->slots = slots;
	n->buf = calloc(slots, PKT_TX_SLOT);
	n->iov = calloc(slots, sizeof *n->iov);
	n->to = calloc(slots, sizeof *n->to);
}

static void test_tables(void)
{
	static struct avb_receiver rx;
	static struct avb_sender tx;
	struct avb_conf c[3] = { { 11, { 1 }, AAF_INT32, 8, 0, 5 }, { 0 },
				 { 33, { 3 }, AAF_INT24, 2, 8, 7 } };

	memset(&rx, 0, sizeof rx);
	avb_receiver_table(&rx, c, 3);
	CHECK(rx.n == 3 && rx.s[0].id == 11 && rx.s[1].id == 0 && rx.s[2].id == 33);
	CHECK(rx.s[2].format == AAF_INT24 && rx.s[2].channels == 2 && rx.s[2].first == 8);
	/* an entry that stays is left alone; one that changes starts anew */
	rx.s[0].packets = rx.s[2].packets = 100;
	c[1] = (struct avb_conf){ 22, { 2 }, AAF_INT32, 8, 0, 0 };
	avb_receiver_table(&rx, c, 3);
	CHECK(rx.s[0].packets == 100 && rx.s[1].id == 22 && rx.s[2].packets == 100);
	const struct avb_conf other[] = {
		{ 12, { 1 }, AAF_INT32, 8, 0, 5 }, { 11, { 1 }, AAF_INT24, 8, 0, 5 },
		{ 11, { 1 }, AAF_INT32, 7, 0, 5 }, { 11, { 1 }, AAF_INT32, 8, 1, 5 } };
	for (int i = 0; i < 4; i++) {
		c[0] = (struct avb_conf){ 11, { 1 }, AAF_INT32, 8, 0, 5 };
		avb_receiver_table(&rx, c, 1);
		rx.s[0].packets = 100;
		avb_receiver_table(&rx, &other[i], 1);
		CHECK(rx.n == 1 && rx.s[0].packets == 0 && rx.s[0].id == other[i].id);
	}
	/* removed and back: anew */
	avb_receiver_table(&rx, c, 1);
	rx.s[0].packets = 100;
	avb_receiver_table(&rx, c, 0);
	avb_receiver_table(&rx, c, 1);
	CHECK(rx.s[0].packets == 0);

	/* sending: the packets' numbers go on through a change, not for another
	 * stream in the same place */
	avb_timeline_init(&tx.time, P);
	pkt_tx_fake(&tx.net);
	c[1] = (struct avb_conf){ 22, { 2 }, AAF_INT24, 8, 8, 9 };
	avb_sender_table(&tx, c, 2);
	CHECK(tx.n == 2 && tx.s[0].transit_ns == 5 && tx.s[1].transit_ns == 9);
	tx.s[0].seq = 77; tx.s[1].seq = 88;
	c[0].format = AAF_INT24; c[0].transit_ns = 6; c[1].id = 23;
	avb_sender_table(&tx, c, 2);
	CHECK(tx.s[0].seq == 77 && tx.s[0].transit_ns == 6 && tx.s[0].format == AAF_INT24);
	CHECK(tx.s[1].seq == 0 && tx.s[1].id == 23);
	CHECK(tx.net.iov[2].iov_len == tx.s[0].bytes && tx.net.to[3].sll_addr[0] == 2);
	free(tx.net.buf); free(tx.net.iov); free(tx.net.to);
}

static void test_bad_format(void)
{
	struct rig r;
	rig_init(&r, AAF_INT32, 1000000);
	rig_packet(&r, 0, 0);
	r.pdu[18] = 2;
	avb_rx_packet(r.rx, r.pdu, r.tx.bytes, r.frame, r.t_ns);
	CHECK(r.rx->bad_format == 1 && !r.rx->locked && !r.rx->packets);
	free(r.rx);
}

int main(void)
{
	srand(1);
	test_header();
	test_matches();
	test_samples();
	test_timeline();
	test_receive();
	test_alignment();
	test_lost();
	test_reordered();
	test_stop_start();
	test_time_jump();
	test_outlier();
	test_uncertain();
	test_drift();
	test_too_late_too_early();
	test_bad_format();
	test_spare_and_slips();
	test_tables();
	printf("%s: %d checks, %d failed\n", fails ? "FAIL" : "PASS", checks, fails);
	return fails != 0;
}
