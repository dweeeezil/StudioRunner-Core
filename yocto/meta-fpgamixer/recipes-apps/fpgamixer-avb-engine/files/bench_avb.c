// SPDX-License-Identifier: MIT
/*
 * bench_avb.c: step E2 of docs/avb_engine_proposal_2026-12-21.md: what the
 * AVB engine costs on the board, and which way of spacing its packets is
 * cheapest. Run through avb-bench.sh, which stops and restores AVB audio.
 *
 *   fpgamixer-avb-bench busy SECONDS         CPU in use, the whole system
 *   fpgamixer-avb-bench stages               packing and unpacking alone
 *   fpgamixer-avb-bench tx PARENT VLAN_IF CBS_PARENT SECONDS
 *   fpgamixer-avb-bench wire PARENT VLAN_IF CBS_PARENT [exact]
 *   fpgamixer-avb-bench rx FROM_IF TO_IF SECONDS     (a virtual cable)
 *   fpgamixer-avb-bench receive PARENT VLAN_IF CBS_PARENT STREAM_ID MAC
 *                                            (with tools/avb_load.py on the PC)
 *   fpgamixer-avb-bench off PARENT           hardware shaper off
 *
 * CPU is measured by what is left over: a lowest-priority loop on every core
 * counts how much work it gets done. That includes the kernel's interrupt
 * work, which `top` misses on this kernel (sec. 1). 100 % = one core.
 *
 * tx sends to the board's own MAC address: a switch has learned that address
 * on the port the packets come in on, so it doesn't forward them.
 */
#define _GNU_SOURCE
#include "avb_engine.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/errqueue.h>
#include <linux/filter.h>
#include <linux/net_tstamp.h>
#include <net/if.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define PERIOD   96
#define BLOCK_NS 2000000
#define STRIDE   (AVB_MAX_STREAMS * 8)
#define PRIO     3
#define VLAN     2
#define MAXCPU   16
#define KBPS     20000          /* reserved per stream, as avb.conf */
/* what a 32-bit stream takes: 246 bytes a packet with preamble and checksum,
 * and 1 % over, so that the queue drains */
#define EXACT_KBPS (246 * 8 * 8 * 101 / 100)

static volatile sig_atomic_t stop;
static void on_signal(int s) { (void)s; stop = 1; }

static int64_t clk(clockid_t c)
{
	struct timespec t;
	clock_gettime(c, &t);
	return t.tv_sec * 1000000000LL + t.tv_nsec;
}
static int64_t mono(void) { return clk(CLOCK_MONOTONIC); }

static void nap_until(int64_t t)
{
	struct timespec ts = { t / 1000000000, t % 1000000000 };
	while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR && !stop)
		;
}

/* the network clock, read as the engine will; the system's without one */
static clockid_t ptp = CLOCK_MONOTONIC;
static void open_ptp(void)
{
	int fd = open("/dev/ptp0", O_RDWR);
	if (fd >= 0)
		ptp = ((~(clockid_t)fd) << 3) | 3;
	else
		printf("(no /dev/ptp0: using the system clock)\n");
}

/* ----- the CPU meter ----- */

struct cell { long n; int64_t best; char pad[48]; };
static struct cell cells[MAXCPU];
static int ncpu;

static void *spin(void *arg)
{
	struct cell *c = arg;
	struct sched_param sp = { 0 };
	cpu_set_t set;
	int64_t t0 = mono(), t1;

	CPU_ZERO(&set);
	CPU_SET(c - cells, &set);
	pthread_setaffinity_np(pthread_self(), sizeof set, &set);
	pthread_setschedparam(pthread_self(), SCHED_IDLE, &sp);
	for (;;) {
		uint32_t x = 1;
		for (int i = 0; i < 20000; i++) {
			__asm__ volatile("" : "+r"(x));         /* not optimised away */
			x = x * 1664525u + 1013904223u;
		}
		t1 = mono();
		if (!c->best || t1 - t0 < c->best)
			__atomic_store_n(&c->best, t1 - t0, __ATOMIC_RELAXED);
		__atomic_store_n(&c->n, c->n + 1, __ATOMIC_RELAXED);
		t0 = t1;
	}
	return NULL;
}

static void meter_init(void)
{
	pthread_t t;
	ncpu = sysconf(_SC_NPROCESSORS_ONLN);
	if (ncpu > MAXCPU)
		ncpu = MAXCPU;
	for (int i = 0; i < ncpu; i++)
		pthread_create(&t, NULL, spin, &cells[i]);
	usleep(300000);
}

struct reading { int64_t t; long n[MAXCPU]; };

static void meter_read(struct reading *r)
{
	r->t = mono();
	for (int i = 0; i < ncpu; i++)
		r->n[i] = __atomic_load_n(&cells[i].n, __ATOMIC_RELAXED);
}

/* % of one core in use since `a`, all cores added up */
static double meter_busy(const struct reading *a)
{
	struct reading b;
	int64_t best = 0;
	double busy = 0;

	meter_read(&b);
	for (int i = 0; i < ncpu; i++)          /* the cores are alike */
		if (!best || (cells[i].best && cells[i].best < best))
			best = cells[i].best;
	for (int i = 0; i < ncpu; i++)
		busy += 100.0 * (1 - (double)(b.n[i] - a->n[i]) * best / (b.t - a->t));
	return busy;
}

static double quiet(double seconds)
{
	struct reading r;
	meter_read(&r);
	usleep(seconds * 1e6);
	return meter_busy(&r);
}

/* ----- the network chip's registers ----- */

#define CBS_CONTROL 0x4BC
#define CBS_SLOPE_A 0x4C0       /* queue A: the highest */

static volatile uint32_t *gem;

static int gem_open(const char *ifname)
{
	char path[128], link[256], *base;
	ssize_t n;
	int fd;

	snprintf(path, sizeof path, "/sys/class/net/%s/device", ifname);
	n = readlink(path, link, sizeof link - 1);
	if (n < 0)
		return -1;
	link[n] = 0;
	base = strrchr(link, '/');
	base = base ? base + 1 : link;
	if (!strstr(base, ".ethernet"))
		return -1;
	fd = open("/dev/mem", O_RDWR | O_SYNC);
	if (fd < 0)
		return -1;
	void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd,
		       strtoul(base, NULL, 16));
	close(fd);
	if (p == MAP_FAILED)
		return -1;
	gem = p;
	return 0;
}

static void gem_shaper(unsigned int kbps)
{
	if (!gem)
		return;
	gem[CBS_CONTROL / 4] &= ~1u;
	gem[CBS_SLOPE_A / 4] = kbps * 125;      /* bytes per second, as macb writes it */
	if (kbps)
		gem[CBS_CONTROL / 4] |= 1;
}

static void gem_off(void)
{
	gem_shaper(0);
}

/* ----- sending ----- */

enum way { BURST, SOFT, HARD, HARD_EXACT, TIMED, WAYS };
static const char *const way_name[WAYS] = {
	"no spacing (reference)", "B: software shaper", "A: hardware shaper",
	"A at the streams' rate", "C: engine, every 125 us" };

struct job {
	pthread_t th;
	struct avb_sender *tx;
	struct avb_receiver *rx;
	int32_t *audio;
	double seconds;
	int timed;                      /* a wake-up per turn */
	int64_t *wire;                  /* by packet number: when it left */
	long wire_n, sent, late_wakes;
	int64_t cpu;                    /* ns used by the thread */
	int64_t worst;                  /* the latest wake-up, ns */
};

/* The chip's send times of the packets that have left. */
static void wire_times(struct job *j)
{
	for (;;) {
		char ctl[256];
		struct msghdr m = { .msg_control = ctl, .msg_controllen = sizeof ctl };
		int64_t t = 0;
		long id = -1;

		if (recvmsg(j->tx->net.fd, &m, MSG_ERRQUEUE | MSG_DONTWAIT) < 0)
			return;
		for (struct cmsghdr *c = CMSG_FIRSTHDR(&m); c; c = CMSG_NXTHDR(&m, c)) {
			if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_TIMESTAMPING) {
				struct scm_timestamping ts;
				memcpy(&ts, CMSG_DATA(c), sizeof ts);
				t = ts.ts[2].tv_sec * 1000000000LL + ts.ts[2].tv_nsec;
			} else if (c->cmsg_level == SOL_PACKET && c->cmsg_type == PACKET_TX_TIMESTAMP) {
				struct sock_extended_err e;
				memcpy(&e, CMSG_DATA(c), sizeof e);
				id = e.ee_data;
			}
		}
		if (t && id >= 0 && id < j->wire_n)
			j->wire[id] = t;
	}
}

static void rt(int prio)
{
	struct sched_param sp = { .sched_priority = prio };
	pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
}

static void *send_thread(void *arg)
{
	struct job *j = arg;
	const unsigned int turns = avb_sender_turns(j->tx);
	int64_t t = mono() + BLOCK_NS, end = t + j->seconds * 1e9, late;

	rt(50);
	for (; t < end && !stop; t += BLOCK_NS) {
		nap_until(t);
		late = mono() - t;
		if (late > j->worst)
			j->worst = late;
		avb_sender_build(j->tx, clk(ptp), j->audio, STRIDE);
		if (j->timed)
			for (unsigned int k = 0; k < turns; k++) {
				nap_until(t + (int64_t)k * AAF_PDU_NS);
				late = mono() - (t + (int64_t)k * AAF_PDU_NS);
				if (late > j->worst)
					j->worst = late;
				j->late_wakes += late > AAF_PDU_NS;
				j->sent += avb_sender_send(j->tx, k, 1);
			}
		else
			j->sent += avb_sender_send(j->tx, 0, turns);
		if (j->wire)
			wire_times(j);
	}
	j->cpu = clk(CLOCK_THREAD_CPUTIME_ID);
	return NULL;
}

static int32_t *noise(void)
{
	int32_t *a = malloc(PERIOD * STRIDE * sizeof *a);
	for (int i = 0; i < PERIOD * STRIDE; i++)
		a[i] = (int32_t)((uint32_t)rand() << 9) >> 8;
	return a;
}

static int own_mac(const char *ifname, uint8_t mac[6])
{
	struct ifreq q = { 0 };
	int fd = socket(AF_INET, SOCK_DGRAM, 0), r;
	strncpy(q.ifr_name, ifname, IFNAMSIZ - 1);
	r = ioctl(fd, SIOCGIFHWADDR, &q);
	close(fd);
	memcpy(mac, q.ifr_hwaddr.sa_data, 6);
	return r;
}

/* The kernel's shaper, resized for n streams (avb_net.py cbs_params). */
static int soft_shaper(const char *parent, const char *at, int n)
{
	char cmd[256];
	long idle = (long)n * KBPS, sendslope = idle - 1000000;
	snprintf(cmd, sizeof cmd, "tc qdisc change dev %s parent %s cbs idleslope %ld "
		 "sendslope %ld hicredit %ld locredit %ld offload 0", parent, at, idle,
		 sendslope, idle * 1522 / 1000000 + 1, sendslope * 238 / 1000000 - 1);
	return system(cmd);
}

struct ends { const char *parent, *vlan_if, *cbs; };

/* One run; the job's results filled in. 0 if it could be set up. */
static int send_run(const struct ends *e, enum way w, int n, struct job *j)
{
	static struct avb_sender tx;
	uint8_t mac[6];
	int err = own_mac(e->parent, mac);

	if (!err)
		err = avb_sender_open(&tx, w == SOFT ? e->vlan_if : e->parent,
				      w == SOFT ? PKT_VLAN : PKT_DIRECT, PRIO, VLAN,
				      PERIOD, 2500000);
	for (int i = 0; i < n && !err; i++)
		err = avb_sender_add(&tx, 0xBE9C000000000000ULL + i, mac, AAF_INT32, 8, i * 8);
	if (err) {
		printf("  send set-up: %s\n", strerror(err < 0 ? -err : errno));
		return -1;
	}
	if (w == SOFT && soft_shaper(e->parent, e->cbs, n)) {
		avb_sender_close(&tx);
		return -1;
	}
	if (w == HARD || w == HARD_EXACT)
		gem_shaper(n * (w == HARD ? KBPS : EXACT_KBPS));
	j->tx = &tx;
	j->timed = w == TIMED;
	if (j->wire) {
		int f = SOF_TIMESTAMPING_TX_HARDWARE | SOF_TIMESTAMPING_RAW_HARDWARE |
			SOF_TIMESTAMPING_OPT_ID | SOF_TIMESTAMPING_OPT_TSONLY;
		int buf = 8 << 20;
		setsockopt(tx.net.fd, SOL_SOCKET, SO_RCVBUFFORCE, &buf, sizeof buf);
		setsockopt(tx.net.fd, SOL_SOCKET, SO_TIMESTAMPING, &f, sizeof f);
	}
	pthread_create(&j->th, NULL, send_thread, j);
	return 0;
}

/* Returns the packets the kernel or the chip's queue refused. */
static long send_end(struct job *j)
{
	long refused;

	pthread_join(j->th, NULL);
	usleep(20000);                  /* what still waits for the shaper */
	if (j->wire)
		wire_times(j);
	refused = j->tx->net.refused;
	gem_off();
	avb_sender_close(j->tx);
	return refused;
}

static void bench_tx(const struct ends *e, double seconds)
{
	static const int counts[] = { 1, 2, 4, 8, 16 };
	int32_t *audio = noise();
	double base = quiet(2);

	printf("\nSending, %% of one core, kernel included (the engine's own thread)\n");
	printf("%-26s", "streams");
	for (int c = 0; c < 5; c++)
		printf("%14d", counts[c]);
	printf("\n");
	for (int w = 0; w < WAYS && !stop; w++) {
		char notes[256] = "";
		printf("%-26s", way_name[w]);
		for (int c = 0; c < 5 && !stop; c++) {
			struct job j = { .audio = audio, .seconds = seconds + 0.4 };
			struct reading r;
			double busy;
			if ((w == HARD || w == HARD_EXACT) && !gem) {
				printf("%14s", "no chip");
				continue;
			}
			if (send_run(e, w, counts[c], &j)) {
				printf("%14s", "not possible");
				continue;
			}
			usleep(200000);
			meter_read(&r);
			usleep(seconds * 1e6);
			busy = meter_busy(&r) - base;
			long refused, want = (long)((seconds + 0.4) * 500 + 0.5) * 16 * counts[c];
			refused = send_end(&j);
			printf("%7.1f (%4.1f)", busy, j.cpu / (seconds + 0.4) / 1e7);
			if (refused || j.sent < want * 99 / 100 || j.late_wakes)
				snprintf(notes + strlen(notes), sizeof notes - strlen(notes),
					 "  %d streams: %ld of %ld sent, %ld refused, %ld late;",
					 counts[c], j.sent, want, refused, j.late_wakes);
			fflush(stdout);
		}
		printf("\n");
		if (*notes)
			printf("   !%s\n", notes);
	}
	free(audio);
}

static int cmp64(const void *a, const void *b)
{
	int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
	return (x > y) - (x < y);
}

/* When packets really leave, from the chip's own clock. */
static void bench_wire(const struct ends *e, int only)
{
	static const int counts[] = { 1, 8 };
	int32_t *audio = noise();

	printf("\nOn the wire: time between one stream's packets, us (wanted: 125)\n");
	printf("%-26s%8s%10s%10s%10s%10s%10s\n", "", "streams", "least", "1 in 100",
	       "middle", "99 in 100", "most");
	for (int w = 0; w < WAYS && !stop; w++)
		for (int c = 0; c < 2 && !stop; c++) {
			if (only >= 0 && w != only)
				continue;
			const int n = counts[c];
			struct job j = { .audio = audio, .seconds = 1, .wire_n = 8200L * n };
			int64_t *gap = calloc(j.wire_n, sizeof *gap);
			long g = 0, seen = 0;

			j.wire = calloc(j.wire_n, sizeof *j.wire);
			if (((w == HARD || w == HARD_EXACT) && !gem) || send_run(e, w, n, &j)) {
				printf("%-26s%8d   not possible\n", way_name[w], n);
				free(gap); free(j.wire);
				continue;
			}
			send_end(&j);
			for (long i = 0; i < j.wire_n; i++) {
				seen += j.wire[i] != 0;
				/* the first blocks fill the pipe */
				if (i >= 160L * n && j.wire[i] && j.wire[i - n])
					gap[g++] = j.wire[i] - j.wire[i - n];
			}
			if (g < 100)
				printf("%-26s%8d   no send times from the chip (%ld)\n",
				       way_name[w], n, seen);
			else {
				qsort(gap, g, sizeof *gap, cmp64);
				printf("%-26s%8d%10.1f%10.1f%10.1f%10.1f%10.1f\n", way_name[w], n,
				       gap[0] / 1e3, gap[g / 100] / 1e3, gap[g / 2] / 1e3,
				       gap[g - 1 - g / 100] / 1e3, gap[g - 1] / 1e3);
			}
			free(gap); free(j.wire);
			fflush(stdout);
		}
	free(audio);
}

/* ----- receiving ----- */

static void *receive_thread(void *arg)
{
	struct job *j = arg;
	int64_t t = mono() + BLOCK_NS, end = t + j->seconds * 1e9;
	int n = 0;

	rt(50);
	for (; t < end && !stop; t += BLOCK_NS) {
		nap_until(t);
		avb_receiver_block(j->rx, clk(ptp), j->audio, STRIDE);
		if (++n == 20)          /* what waited before we started isn't a fault */
			for (unsigned int i = 0; i < j->rx->n; i++)
				j->rx->s[i].late = j->rx->s[i].early = j->rx->s[i].resyncs = 0;
	}
	j->cpu = clk(CLOCK_THREAD_CPUTIME_ID);
	return NULL;
}

static void receive_faults(struct avb_receiver *rx, char *out, size_t len)
{
	long lost = 0, late = 0, other = rx->unknown, got = 0;
	for (unsigned int i = 0; i < rx->n; i++) {
		const struct avb_rx_stream *s = &rx->s[i];
		got += s->packets;
		lost += s->lost;
		late += s->late;
		other += s->early + s->bad_format + s->resyncs;
	}
	lost += pkt_rx_dropped(&rx->net);
	*out = 0;
	if (!got || lost || late || other)
		snprintf(out, len, "%ld received, %ld lost, %ld late, %ld other", got, lost,
			 late, other);
}

static void bench_rx(const char *from, const char *to, double seconds)
{
	static const int counts[] = { 1, 2, 4, 8, 16 };
	static struct avb_receiver rx;
	static struct avb_sender tx;
	int32_t *audio = noise(), *out = noise();

	printf("\nReceiving over a virtual cable, %% of one core (without the network chip's "
	       "driver)\n%-10s%22s%18s\n", "streams", "kernel + engine", "engine's thread");
	for (int c = 0; c < 5 && !stop; c++) {
		double busy[2] = { 0 }, cpu = 0;
		char faults[128] = "";
		for (int with = 0; with < 2 && !stop; with++) {
			struct job g = { .audio = audio, .seconds = seconds + 0.6, .tx = &tx };
			struct job r = { .audio = out, .seconds = seconds + 0.4, .rx = &rx };
			struct reading m;
			int err = avb_sender_open(&tx, from, PKT_VLAN, PRIO, VLAN, PERIOD, 2500000);
			if (!err && with)
				err = avb_receiver_open(&rx, to, PERIOD, 125000);
			for (int i = 0; i < counts[c] && !err; i++) {
				uint8_t mac[6] = { 0x91, 0xE0, 0xF0, 0, 0xFD, i };
				err = avb_sender_add(&tx, 0xBE9C + i, mac, AAF_INT32, 8, i * 8);
				if (!err && with)
					err = avb_receiver_add(&rx, 0xBE9C + i, mac, AAF_INT32, 8, i * 8);
			}
			if (err) {
				printf("  set-up: %s\n", strerror(-err));
				return;
			}
			pthread_create(&g.th, NULL, send_thread, &g);
			if (with)
				pthread_create(&r.th, NULL, receive_thread, &r);
			usleep(200000);
			meter_read(&m);
			usleep(seconds * 1e6);
			busy[with] = meter_busy(&m);
			if (with) {
				pthread_join(r.th, NULL);
				cpu = r.cpu / r.seconds / 1e7;
				receive_faults(&rx, faults, sizeof faults);
				avb_receiver_close(&rx);
			}
			pthread_join(g.th, NULL);
			avb_sender_close(&tx);
		}
		printf("%-10d%22.1f%18.1f   %s\n", counts[c], busy[1] - busy[0], cpu, faults);
		fflush(stdout);
	}
	free(audio); free(out);
}

/* ----- receiving from the network (E2b) ----- */

/* The interface looks for packets again after `us` instead of taking an
 * interrupt for each. The driver's own setting is 20 us, once. */
#define TODAY_US 20
static int defer_irqs(const char *ifname, int us)
{
	static const char *const name[2] = { "napi_defer_hard_irqs", "gro_flush_timeout" };
	const long value[2] = { us == TODAY_US ? 1 : 2, us * 1000L };
	int bad = 0;

	for (int i = 0; i < 2; i++) {
		char path[128];
		FILE *f;
		snprintf(path, sizeof path, "/sys/class/net/%s/%s", ifname, name[i]);
		f = fopen(path, "w");
		if (!f || fprintf(f, "%ld", value[i]) < 0)
			bad = 1;
		if (f && fclose(f))
			bad = 1;
	}
	return bad;
}

static long packets_in(const char *ifname)
{
	char path[128];
	long n = 0;
	FILE *f;
	snprintf(path, sizeof path, "/sys/class/net/%s/statistics/rx_packets", ifname);
	f = fopen(path, "r");
	if (f && fscanf(f, "%ld", &n) != 1)
		n = 0;
	if (f)
		fclose(f);
	return n;
}

static long interrupts(const char *ifname)
{
	char line[1024];
	long sum = 0;
	FILE *f = fopen("/proc/interrupts", "r");
	while (f && fgets(line, sizeof line, f)) {
		char *p = strchr(line, ':'), *e;
		if (!p || !strstr(line, ifname))
			continue;
		for (long v; v = strtol(++p, &e, 10), e != p; p = e)
			sum += v;
	}
	if (f)
		fclose(f);
	return sum;
}

/* The PC (tools/avb_load.py) says hello here, and is told what to send. It
 * stops by itself when it hears nothing for a second. */
#define PORT_CONTROL 47110
#define PORT_DATA    47111

struct pc { int control, data; struct sockaddr_in at; long rate; int bunch; };

static int udp(int port)
{
	struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(port) };
	int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	if (fd >= 0 && bind(fd, (struct sockaddr *)&a, sizeof a)) {
		close(fd);
		fd = -1;
	}
	return fd;
}

static int pc_find(struct pc *pc)
{
	struct sock_filter none = { 0x06, 0, 0, 0 };    /* drop every packet */
	struct sock_fprog prog = { 1, &none };
	struct timeval tv = { .tv_sec = 1 };
	char b[16];

	pc->rate = 0;
	pc->bunch = 0;
	pc->control = udp(PORT_CONTROL);
	pc->data = udp(PORT_DATA);
	if (pc->control < 0 || pc->data < 0)
		return -1;
	setsockopt(pc->data, SOL_SOCKET, SO_ATTACH_FILTER, &prog, sizeof prog);
	setsockopt(pc->control, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
	for (int i = 0; i < 15 && !stop; i++) {
		socklen_t l = sizeof pc->at;
		if (recvfrom(pc->control, b, sizeof b, 0, (struct sockaddr *)&pc->at, &l) > 0)
			return 0;
	}
	return -1;
}

static void pc_tell(struct pc *pc, long rate, int bunch)
{
	char b[48];
	pc->rate = rate;
	pc->bunch = bunch;
	snprintf(b, sizeof b, "send %ld %d", rate, bunch);
	sendto(pc->control, b, strlen(b), 0, (struct sockaddr *)&pc->at, sizeof pc->at);
}

static void pc_wait(struct pc *pc, double seconds)
{
	for (int64_t end = mono() + seconds * 1e9; mono() < end && !stop; ) {
		pc_tell(pc, pc->rate, pc->bunch);
		usleep(100000);
	}
}

struct load { double busy, pps, irqs; };

static struct load measure(struct pc *pc, const char *ifname, double seconds)
{
	struct reading r;
	struct load l;
	long p0 = packets_in(ifname), i0 = interrupts(ifname);
	double t;

	meter_read(&r);
	pc_wait(pc, seconds);
	l.busy = meter_busy(&r);
	t = (mono() - r.t) / 1e9;
	l.pps = (packets_in(ifname) - p0) / t;
	l.irqs = (interrupts(ifname) - i0) / t;
	return l;
}

/* The Mac's stream: its ID and address as in avb_rx's ALSA settings, its
 * format found by trying. 0 if it's there. */
struct found { uint64_t id; uint8_t mac[6]; enum aaf_format f; };

static int find_stream(const char *vlan_if, const char *sid, const char *addr, struct found *s)
{
	static struct avb_receiver rx;
	unsigned int b[8], m[6];
	int32_t *out;

	if (sscanf(sid, "%x:%x:%x:%x:%x:%x:%2x%2x", b, b + 1, b + 2, b + 3, b + 4, b + 5,
		   b + 6, b + 7) != 8 ||
	    sscanf(addr, "%x:%x:%x:%x:%x:%x", m, m + 1, m + 2, m + 3, m + 4, m + 5) != 6)
		return -1;
	s->id = 0;
	for (int i = 0; i < 8; i++)
		s->id = s->id << 8 | b[i];
	for (int i = 0; i < 6; i++)
		s->mac[i] = m[i];
	out = noise();
	for (int k = 0; k < 2; k++) {
		struct job r = { .audio = out, .seconds = 0.3, .rx = &rx };
		s->f = k ? AAF_INT24 : AAF_INT32;
		if (avb_receiver_open(&rx, vlan_if, PERIOD, 125000) ||
		    avb_receiver_add(&rx, s->id, s->mac, s->f, 8, 0))
			break;
		pthread_create(&r.th, NULL, receive_thread, &r);
		pthread_join(r.th, NULL);
		avb_receiver_close(&rx);
		if (rx.s[0].packets) {
			free(out);
			return 0;
		}
	}
	free(out);
	return -1;
}

#define WAITS 4

static void bench_receive(const struct ends *e, const char *sid, const char *addr)
{
	static const int waits[WAITS] = { TODAY_US, 125, 250, 500 };
	static const struct { long rate; int bunch; const char *name; } col[] = {
		{ 8000, 1, "1" }, { 16000, 1, "2" }, { 32000, 1, "4" }, { 64000, 1, "8" },
		{ 64000, 8, "8, bunched" } };
	enum { COLS = sizeof col / sizeof *col };
	static struct avb_receiver rx;
	static struct load l[WAITS][COLS];
	double base[WAITS] = { 0 };
	int32_t *out = noise(), *in = noise();
	struct found mac;
	struct pc pc;
	int have;

	printf("\nWaiting for the PC (tools/avb_load.py) ...\n");
	if (pc_find(&pc)) {
		printf("The PC isn't there: start the test with tools/avb_load.py\n");
		return;
	}
	have = !find_stream(e->vlan_if, sid, addr, &mac);
	printf("The PC is there%s. Measuring: about a minute, the first half silent.\n",
	       have ? ", and so is the Mac's stream" :
	       "; the Mac's stream ISN'T (is it playing to the board?)");

	for (int w = 0; w < WAITS && !stop; w++) {
		if (defer_irqs(e->parent, waits[w])) {
			printf("can't set the interrupt wait\n");
			return;
		}
		pc_tell(&pc, 0, 1);
		pc_wait(&pc, 0.3);
		base[w] = measure(&pc, e->parent, 0.8).busy;
		for (int c = 0; c < COLS && !stop; c++) {
			pc_tell(&pc, col[c].rate, col[c].bunch);
			pc_wait(&pc, 0.3);
			l[w][c] = measure(&pc, e->parent, 0.8);
		}
	}
	for (int part = 0; part < 3; part++) {
		printf("\n%s\n%-22s", part == 0 ?
		       "Packets from the PC, % of one core (the driver and the kernel; no engine)" :
		       part == 1 ? "The chip's interrupts per second" :
		       "Packets per second, really", "streams' worth");
		for (int c = 0; c < COLS; c++)
			printf("%12s", col[c].name);
		printf("\n");
		for (int w = 0; w < WAITS; w++) {
			char what[40];
			snprintf(what, sizeof what, "every %d us%s", waits[w],
				 waits[w] == TODAY_US ? " (today)" : "");
			printf("%-22s", what);
			for (int c = 0; c < COLS; c++)
				if (part == 0)
					printf("%12.1f", l[w][c].busy - base[w]);
				else
					printf("%12.0f", part == 1 ? l[w][c].irqs : l[w][c].pps);
			printf("\n");
		}
	}

	printf("\nWith the engine, %% of one core\n%-22s%12s%14s%14s%14s\n", "",
	       "Mac alone", "Mac + 7", "sending 8", "all at once");
	for (int w = 0; w < WAITS && !stop; w++) {
		char what[40], faults[128], notes[512] = "";
		snprintf(what, sizeof what, "every %d us%s", waits[w],
			 waits[w] == TODAY_US ? " (today)" : "");
		printf("%-22s", what);
		defer_irqs(e->parent, waits[w]);
		for (int k = 0; k < 4 && !stop; k++) {
			const int recv = k != 2, load = k == 1 || k == 3, send = k >= 2;
			struct job r = { .audio = out, .seconds = 1.5, .rx = &rx };
			struct job t = { .audio = in, .seconds = 1.5 };
			double busy;
			long refused = 0;

			if (recv && (!have || avb_receiver_open(&rx, e->vlan_if, PERIOD, 125000) ||
				     avb_receiver_add(&rx, mac.id, mac.mac, mac.f, 8, 0))) {
				printf("%*s", k ? 14 : 12, "no stream");
				continue;
			}
			pc_tell(&pc, load ? 56000 : 0, 1);
			if (send && send_run(e, HARD_EXACT, 8, &t)) {
				if (recv)
					avb_receiver_close(&rx);
				printf("%14s", "not possible");
				continue;
			}
			if (recv)
				pthread_create(&r.th, NULL, receive_thread, &r);
			pc_wait(&pc, 0.3);
			busy = measure(&pc, e->parent, 1).busy - base[w];
			*faults = 0;
			if (recv) {
				pthread_join(r.th, NULL);
				receive_faults(&rx, faults, sizeof faults);
				avb_receiver_close(&rx);
			}
			if (send) {
				refused = send_end(&t);
				if (refused || t.sent < 750 * 128 * 99 / 100)
					snprintf(faults + strlen(faults), sizeof faults - strlen(faults),
						 " sent %ld of %d, %ld refused", t.sent, 750 * 128, refused);
			}
			if (*faults)
				snprintf(notes + strlen(notes), sizeof notes - strlen(notes),
					 "   ! column %d: %s\n", k + 1, faults);
			printf("%*.1f", k ? 14 : 12, busy);
			fflush(stdout);
		}
		printf("\n%s", notes);
	}
	defer_irqs(e->parent, TODAY_US);
	for (int i = 0; i < 3; i++) {
		sendto(pc.control, "stop", 4, 0, (struct sockaddr *)&pc.at, sizeof pc.at);
		usleep(20000);
	}
	free(out);
	free(in);
}

/* ----- packing alone ----- */

static void bench_stages(void)
{
	int32_t *a = noise();
	static struct avb_rx_stream rx;
	struct avb_tx_stream tx;
	uint8_t pdu[AAF_MAX_PDU], mac[6] = { 0 };

	printf("\nBuilding and taking apart one packet, ns (no network)\n%-10s%10s%10s\n",
	       "format", "build", "take in");
	for (int f = AAF_INT32; f <= AAF_INT24; f++) {
		const int n = 200000;
		int64_t t0, t1, t2;
		avb_tx_init(&tx, 1, mac, f, 8, 0);
		avb_rx_init(&rx, 1, f, 8, 0);
		t0 = mono();
		for (int i = 0; i < n; i++)
			avb_tx_packet(&tx, pdu, a + i % 16 * 6 * STRIDE, STRIDE, i * 125000LL);
		t1 = mono();
		tx.seq = 0;
		for (int i = 0; i < n; i++) {
			aaf_stamp(pdu, i, i * 125000LL);
			avb_rx_packet(&rx, pdu, tx.bytes, i / 16 * 96, i / 16 * 2000000LL);
			if (i % 16 == 15)
				avb_rx_read(&rx, i / 16 * 96, PERIOD, a, STRIDE);
		}
		t2 = mono();
		printf("%-10s%10.0f%10.0f%s\n", f == AAF_INT24 ? "24-bit" : "32-bit",
		       (double)(t1 - t0) / n, (double)(t2 - t1) / n,
		       rx.packets == n && !rx.resyncs && !rx.late ? "" : "  (not all taken)");
	}
	free(a);
}

int main(int argc, char **argv)
{
	const char *c = argc > 1 ? argv[1] : "";

	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	setvbuf(stdout, NULL, _IOLBF, 0);
	if (!strcmp(c, "stages")) {
		bench_stages();
		return 0;
	}
	if (!strcmp(c, "off") && argc == 3) {
		if (!gem_open(argv[2]))
			gem_off();
		return 0;
	}
	mlockall(MCL_CURRENT);
	open_ptp();
	if (!strcmp(c, "busy") && argc == 3) {
		meter_init();
		printf("%.1f\n", quiet(atof(argv[2])));
	} else if (!strcmp(c, "tx") && argc == 6) {
		struct ends e = { argv[2], argv[3], argv[4] };
		gem_open(argv[2]);
		meter_init();
		bench_tx(&e, atof(argv[5]));
	} else if (!strcmp(c, "wire") && (argc == 5 || argc == 6)) {
		struct ends e = { argv[2], argv[3], argv[4] };
		gem_open(argv[2]);
		bench_wire(&e, argc == 6 ? HARD_EXACT : -1);
	} else if (!strcmp(c, "rx") && argc == 5) {
		meter_init();
		bench_rx(argv[2], argv[3], atof(argv[4]));
	} else if (!strcmp(c, "receive") && argc == 7) {
		struct ends e = { argv[2], argv[3], argv[4] };
		gem_open(argv[2]);
		meter_init();
		bench_receive(&e, argv[5], argv[6]);
	} else {
		fprintf(stderr, "run it through avb-bench.sh\n");
		return 2;
	}
	gem_off();
	return 0;
}
