// SPDX-License-Identifier: MIT
/*
 * fpgamixer-avb-engine: AVB audio between the network and the core
 * (docs/avb_engine_proposal_2026-12-21.md, step E3). Replaces
 * fpgamixer-avb-bridge.
 *
 * Two threads, each woken once per block (2 ms) by the link's own interrupt,
 * which runs on mclk, which is locked to gPTP:
 *
 *   A net->core   takes in the packets that arrived, writes a block to the core
 *   B core->net   takes a block from the core, sends it as packets
 *
 * The first thread's audio is placed by the packets' presentation times. Time
 * is the network clock (/dev/ptp0); the system's clock is not used.
 *
 * What to receive and send comes from a file (table.h), looked at ten times a
 * second. A change touches only the streams that changed: what we send never
 * pauses because something else did. (A pause made the Mac stop sending until
 * it was reconnected: the proposal, sec. 11.) With no tx line nothing is
 * sent: avb_entityd adds it once the network clock is right, because
 * timestamps from a wrong clock upset the Mac as well.
 *
 *   fpgamixer-avb-engine -l LINK_IN [-L LINK_OUT] [-t TABLE] [-c CLOCK]
 *     LINK_IN, LINK_OUT  the link into / out of the core. D3: the port pool,
 *                        pool:N (its first port; link_pool.c), as
 *                        fpgamixer-devd writes them to
 *                        /run/fpgamixer/ports/network.env; LINK_OUT defaults
 *                        to LINK_IN. Built with link_alsa.c instead, an ALSA
 *                        card (before D3: hw:FPGAmixerLink2)
 *     defaults: /run/fpgamixer/avb-streams, /dev/ptp0
 *     CLOCK "monotonic": the machine's own, for tests
 *
 * It ends, and systemd starts it again, when the link or the network can't be
 * used or when the table's audio or net line changes.
 */
#define _GNU_SOURCE
#include "avb_engine.h"
#include "link.h"
#include "table.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define LINK_CH  8
#define LOG_S    10
#define LOOK_MS  100
#define RT_PRIO  50

static volatile sig_atomic_t stop;
static int failed;              /* a thread gave up */

static void on_signal(int s) { (void)s; stop = 1; }

static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	vprintf(fmt, ap);
	va_end(ap);
	putchar('\n');
	fflush(stdout);
}

/* ----- the network clock ----- */

static clockid_t net_clock;

static int clock_open(const char *dev)
{
	struct timespec ts;
	int fd;

	if (!strcmp(dev, "monotonic")) {
		net_clock = CLOCK_MONOTONIC;
		return 0;
	}
	fd = open(dev, O_RDWR | O_CLOEXEC);
	if (fd < 0)
		return -errno;
	net_clock = ((~(clockid_t)fd) << 3) | 3;        /* the kernel's FD_TO_CLOCKID */
	return clock_gettime(net_clock, &ts) ? -errno : 0;
}

static int64_t net_now(void)
{
	struct timespec ts;
	clock_gettime(net_clock, &ts);
	return ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

/* ----- a new table for a thread, taken between two blocks ----- */

struct handover {
	pthread_mutex_t lock;
	int fresh;
	unsigned int n;
	struct avb_conf c[AVB_MAX_STREAMS];
};

static void hand_over(struct handover *h, const struct avb_conf *c, unsigned int n)
{
	pthread_mutex_lock(&h->lock);
	memcpy(h->c, c, sizeof h->c);
	h->n = n;
	__atomic_store_n(&h->fresh, 1, __ATOMIC_RELEASE);
	pthread_mutex_unlock(&h->lock);
}

/* 1: there is one, and the lock is held until taken(). Never waits. */
static int fresh(struct handover *h)
{
	return __atomic_load_n(&h->fresh, __ATOMIC_ACQUIRE) && !pthread_mutex_trylock(&h->lock);
}

static void taken(struct handover *h)
{
	__atomic_store_n(&h->fresh, 0, __ATOMIC_RELEASE);
	pthread_mutex_unlock(&h->lock);
}

/* ----- the two threads ----- */

static struct avb_receiver rx;
static struct avb_sender tx;
static struct link *to_core, *from_core;
static struct handover new_rx = { .lock = PTHREAD_MUTEX_INITIALIZER };
static struct handover new_tx = { .lock = PTHREAD_MUTEX_INITIALIZER };
static int tx_open;             /* set once, by main */
static long sent;

static void give_up(void)
{
	__atomic_store_n(&failed, 1, __ATOMIC_RELEASE);
	stop = 1;
}

static void *receive_thread(void *arg)
{
	int32_t *block = arg;
	const size_t size = rx.time.period * LINK_CH * sizeof *block;
	int r;

	while (!stop) {
		r = link_wait(to_core);
		if (r > 0) {
			if (fresh(&new_rx)) {
				avb_receiver_table(&rx, new_rx.c, new_rx.n);
				taken(&new_rx);
			}
			memset(block, 0, size);
			avb_receiver_block(&rx, net_now(), block, LINK_CH);
			r = link_write(to_core, block);
		}
		if (r == 0)
			avb_timeline_restart(&rx.time);
		else if (r < 0)
			give_up();
	}
	return NULL;
}

static void *send_thread(void *arg)
{
	int32_t *block = arg;
	int r;

	while (!stop) {
		r = link_read(from_core, block);
		if (r < 0)
			give_up();
		if (!__atomic_load_n(&tx_open, __ATOMIC_ACQUIRE))
			continue;
		if (r == 0)
			avb_timeline_restart(&tx.time);
		if (r <= 0)
			continue;
		if (fresh(&new_tx)) {
			avb_sender_table(&tx, new_tx.c, new_tx.n);
			taken(&new_tx);
		}
		avb_sender_build(&tx, net_now(), block, LINK_CH);
		if (avb_timeline_settling(&tx.time))
			continue;
		__atomic_fetch_add(&sent, avb_sender_send(&tx, 0, avb_sender_turns(&tx)),
				   __ATOMIC_RELAXED);
	}
	return NULL;
}

static int start_thread(pthread_t *th, void *(*body)(void *), void *arg)
{
	struct sched_param sp = { .sched_priority = RT_PRIO };
	pthread_attr_t a;
	int err;

	pthread_attr_init(&a);
	pthread_attr_setinheritsched(&a, PTHREAD_EXPLICIT_SCHED);
	pthread_attr_setschedpolicy(&a, SCHED_FIFO);
	pthread_attr_setschedparam(&a, &sp);
	err = pthread_create(th, &a, body, arg);
	if (err == EPERM) {
		say("no real-time priority: allowed for tests only");
		err = pthread_create(th, NULL, body, arg);
	}
	pthread_attr_destroy(&a);
	return err;
}

/* ----- the table ----- */

static struct table now;        /* in force */

/* Joins what `t` needs and `now` hasn't, or the reverse; the kernel counts, so
 * an address used twice is joined twice. */
static void join(const struct table *t, const struct table *other, int on)
{
	for (unsigned int i = 0; i < AVB_MAX_STREAMS; i++) {
		const struct avb_conf *c = &t->rx[i], *o = &other->rx[i];
		if (!c->id || (o->id && !memcmp(c->mac, o->mac, 6)))
			continue;
		int err = pkt_rx_join(&rx.net, c->mac, on);
		if (err && on)
			say("rx %u: can't join its address: %s", i, strerror(-err));
	}
}

static void describe(const char *what, unsigned int i, const struct avb_conf *c,
		     const char *name)
{
	char id[24];

	table_id(c->id, id);
	say("%s %u: %s (%s), %u channels from %u%s%s", what, i, id,
	    c->format == AAF_INT24 ? "24-bit" : "32-bit", c->channels, c->first,
	    name && *name ? ", " : "", name ? name : "");
}

static int differs(const struct avb_conf *a, const struct avb_conf *b)
{
	return a->id != b->id || memcmp(a->mac, b->mac, 6) || a->format != b->format ||
	       a->channels != b->channels || a->first != b->first ||
	       a->transit_ns != b->transit_ns;
}

/* 0, or -1 when only a restart will do. */
static int apply(const struct table *t)
{
	int rx_changed = 0, tx_changed = 0, err;

	if (t->tx_n && !tx_open) {
		err = avb_sender_open(&tx, t->hardware ? t->parent : t->vlan_if,
				      t->hardware ? PKT_DIRECT : PKT_VLAN, t->prio, t->vlan,
				      t->period, 0);
		if (err) {
			say("can't send on %s: %s", t->parent, strerror(-err));
			return -1;
		}
		say("sending; packets spaced by the %s",
		    t->hardware ? "network chip" : "kernel");
	}
	for (unsigned int i = 0; i < AVB_MAX_STREAMS; i++) {
		if (differs(&t->rx[i], &now.rx[i])) {
			rx_changed = 1;
			if (t->rx[i].id)
				describe("rx", i, &t->rx[i], t->rx_name[i]);
			else
				say("rx %u: none", i);
		}
		if (differs(&t->tx[i], &now.tx[i])) {
			tx_changed = 1;
			if (t->tx[i].id)
				describe("tx", i, &t->tx[i], NULL);
			else
				say("tx %u: none", i);
		}
	}
	if (rx_changed) {
		join(t, &now, 1);
		hand_over(&new_rx, t->rx, t->rx_n);
		join(&now, t, 0);
	}
	if (tx_changed) {
		hand_over(&new_tx, t->tx, t->tx_n);
		if (!tx_open)
			__atomic_store_n(&tx_open, 1, __ATOMIC_RELEASE);
	}
	now = *t;
	return 0;
}

/* The file was replaced since the last look? */
static int changed(const char *path)
{
	static struct stat last;
	struct stat st;

	if (stat(path, &st))
		return 0;
	if (st.st_ino == last.st_ino && st.st_size == last.st_size &&
	    st.st_mtim.tv_sec == last.st_mtim.tv_sec &&
	    st.st_mtim.tv_nsec == last.st_mtim.tv_nsec)
		return 0;
	last = st;
	return 1;
}

/* ----- the log ----- */

/* Streams that started or stopped since the last look. */
static void watch(void)
{
	static uint64_t was[AVB_MAX_STREAMS];

	for (unsigned int i = 0; i < AVB_MAX_STREAMS; i++) {
		const struct avb_rx_stream *s = &rx.s[i];
		const uint64_t id = now.rx[i].id && s->id == now.rx[i].id && s->locked ? s->id : 0;
		if (id && was[i] != id)
			say("rx %u: audio arrives", i);
		else if (!id && was[i] && was[i] == now.rx[i].id)
			say("rx %u: audio STOPPED arriving", i);
		was[i] = id;
	}
}

static const char *ms(char *out, size_t n, int frames)
{
	if (frames == AVB_SPARE_NONE)
		snprintf(out, n, "-");
	else
		snprintf(out, n, "%.2f ms", frames / 48.0);
	return out;
}

/* The counters since the start, the rates and the spare time since the last
 * call. "xruns" and the direction in front are what fpgamixer-health looks for. */
static void status(double seconds)
{
	static long packets_was[AVB_MAX_STREAMS], slips_was[AVB_MAX_STREAMS], sent_was;
	static uint64_t id_was[AVB_MAX_STREAMS];
	long lost = 0, late = 0, early = 0, bad = 0, resyncs = 0, stops = 0, got = 0;
	const struct link_counts *c = link_counts(to_core);
	const long s_now = __atomic_load_n(&sent, __ATOMIC_RELAXED);
	unsigned int streams = 0;
	int spare = AVB_SPARE_NONE;
	char text[24];

	for (unsigned int i = 0; i < now.rx_n; i++) {
		struct avb_rx_stream *s = &rx.s[i];
		long p = s->packets, sl = s->slips;
		int sp;

		if (!now.rx[i].id || s->id != now.rx[i].id)
			continue;
		if (s->id != id_was[i] || p < packets_was[i])   /* a new stream here */
			packets_was[i] = slips_was[i] = 0;
		id_was[i] = s->id;
		sp = __atomic_exchange_n(&s->spare, AVB_SPARE_NONE, __ATOMIC_RELAXED);
		if (sp < spare)
			spare = sp;
		streams++;
		got += p - packets_was[i];
		lost += s->lost; late += s->late; early += s->early;
		bad += s->bad_format; resyncs += s->resyncs; stops += s->stops;
		if (now.rx_n > 1)
			say("  rx %u: %.0f frames/s, lost %ld, late %ld, early %ld, wrong format "
			    "%ld, re-centred %ld, stops %ld, spare %s", i,
			    (p - packets_was[i]) * AAF_FRAMES / seconds, s->lost, s->late,
			    s->early, s->bad_format, s->resyncs, s->stops,
			    ms(text, sizeof text, sp));
		if (sl - slips_was[i] >= 2)
			say("rx %u%s%s: its clock is off the network's by about %.0f ppm: a click "
			    "each time it is re-centred. Is it set to follow the network's clock?",
			    i, *now.rx_name[i] ? ", " : "", now.rx_name[i],
			    (sl - slips_was[i]) * AVB_SLIP_FRAMES / 0.048 / seconds);
		packets_was[i] = p;
		slips_was[i] = sl;
	}
	say("A net->core: %.0f frames/s, %u stream%s, lost %ld, late %ld, early %ld, wrong format "
	    "%ld, re-centred %ld, stops %ld, spare %s, dropped %ld, xruns %ld, stalls %ld, "
	    "clock steps %ld",
	    streams ? got * AAF_FRAMES / seconds / streams : 0, streams, streams == 1 ? "" : "s",
	    lost, late, early, bad, resyncs, stops, ms(text, sizeof text, spare),
	    pkt_rx_dropped(&rx.net), c->xruns, c->stalls, rx.time.steps);
	c = link_counts(from_core);
	if (tx_open && now.tx_n)
		say("B core->net: %.0f frames/s, %u stream%s, refused %ld%s%s%s, xruns %ld, "
		    "stalls %ld, clock steps %ld",
		    (s_now - sent_was) * AAF_FRAMES / seconds / now.tx_n, now.tx_n,
		    now.tx_n == 1 ? "" : "s", tx.net.refused, tx.net.err ? " (" : "",
		    tx.net.err ? strerror(tx.net.err) : "", tx.net.err ? ")" : "",
		    c->xruns, c->stalls, tx.time.steps);
	else
		say("B core->net: not sending: waiting for the network clock (avb_entityd), "
		    "xruns %ld, stalls %ld", c->xruns, c->stalls);
	sent_was = s_now;
}

static double seconds_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec + ts.tv_nsec / 1e9;
}

int main(int argc, char **argv)
{
	const char *path = "/run/fpgamixer/avb-streams", *dev = NULL, *dev_out = NULL;
	const char *clk = "/dev/ptp0";
	struct sigaction sa = { .sa_handler = on_signal };
	static struct table t;
	char err[160];
	pthread_t a, b;
	int32_t *in, *out;
	double logged;
	int c, e, rc = 0;

	while ((c = getopt(argc, argv, "t:l:L:c:")) != -1)
		switch (c) {
		case 't': path = optarg; break;
		case 'l': dev = optarg; break;
		case 'L': dev_out = optarg; break;
		case 'c': clk = optarg; break;
		default:
			dev = NULL;
			optind = argc + 1;
			break;
		}
	if (!dev || optind != argc) {
		fprintf(stderr, "usage: %s -l link_in [-L link_out] [-t table] [-c clock]\n", argv[0]);
		return 2;
	}
	if (!dev_out)
		dev_out = dev;
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);

	changed(path);
	if (table_read(&t, path, LINK_CH, err, sizeof err)) {
		say("%s: %s", path, err);
		return 1;
	}
	if ((e = clock_open(clk))) {
		say("%s: %s", clk, strerror(-e));
		return 1;
	}
	if ((e = avb_receiver_open(&rx, t.vlan_if, t.period, t.margin_us * 1000LL))) {
		say("can't receive on %s: %s", t.vlan_if, strerror(-e));
		return 1;
	}
	in = calloc(t.period * LINK_CH, sizeof *in);
	out = calloc(t.period * LINK_CH, sizeof *out);
	if (!in || !out)
		return 1;
	mlockall(MCL_CURRENT | MCL_FUTURE);
	say("fpgamixer-avb-engine: %s <-> %s / %s, blocks of %u frames, %u queued to the core, "
	    "margin %u us", t.vlan_if, dev, dev_out, t.period, t.queue, t.margin_us);
	if (apply(&t))
		return 1;
	to_core = link_open(dev, 1, LINK_CH, t.period, t.periods, t.queue);
	from_core = to_core ? link_open(dev_out, 0, LINK_CH, t.period, t.periods, t.queue) : NULL;
	if (!from_core)
		return 1;
	if (start_thread(&a, receive_thread, out))
		return 1;
	if (start_thread(&b, send_thread, in)) {
		stop = 1;
		pthread_join(a, NULL);
		return 1;
	}

	logged = seconds_now();
	while (!stop) {
		usleep(LOOK_MS * 1000);
		if (changed(path)) {
			if (table_read(&t, path, LINK_CH, err, sizeof err)) {
				say("%s: %s; going on with the last good one", path, err);
			} else if (!table_same_setup(&now, &t) ||
				   (tx_open && t.tx_n &&
				    (tx.net.path == PKT_DIRECT) != t.hardware)) {
				say("%s: the set-up changed: starting again", path);
				break;
			} else if (apply(&t)) {
				rc = 1;
				break;
			}
		}
		watch();
		if (seconds_now() - logged >= LOG_S) {
			status(seconds_now() - logged);
			logged = seconds_now();
		}
	}
	stop = 1;
	pthread_join(a, NULL);
	pthread_join(b, NULL);
	if (__atomic_load_n(&failed, __ATOMIC_ACQUIRE))
		rc = 1;
	if (seconds_now() - logged > 0.5)
		status(seconds_now() - logged);
	link_close(to_core);
	link_close(from_core);
	avb_receiver_close(&rx);
	if (tx_open)
		avb_sender_close(&tx);
	free(in);
	free(out);
	say("stopped");
	return rc;
}
