// SPDX-License-Identifier: MIT
/*
 * bridge_core.c: see bridge_core.h. The logic (prefill, coarse fix, hold,
 * filtered queue error, 10 s log line) is the Phase 8 USB bridge's, moved
 * here unchanged except for the wait: one poll over both PCMs instead of a
 * blocking read on the capture side (the reason is in bridge_core.h). The
 * hardening added the clock-step restart and the stall watchdog, both
 * opt-in per direction, and the idle drops counted apart from the coarse
 * fixes (bridge_watch.h).
 *
 * D3: a side named "pool:N" is a block of the port pool (pcmpool.h) instead
 * of an ALSA PCM. The direction loop doesn't change: the `side` layer below
 * gives a pool block the PCM's few verbs (poll, avail, read, write, delay,
 * start). The pool's queue is how far the bridge writes ahead of the PL's
 * RX_NEXT, its xrun a write that came too late, its silence frames skipped
 * (the PL zeroed them), and it always runs.
 */
#define _GNU_SOURCE
#include "bridge_core.h"
#include "bridge_convert.h"
#include "bridge_watch.h"
#include "pcmpool.h"

#include <errno.h>
#include <poll.h>
#include <sched.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_PFD    16
#define LOG_S      10.0
#define IDLE_MS    1000      /* poll timeout: an idle source sends nothing */

volatile sig_atomic_t bridge_stop;
volatile sig_atomic_t bridge_failed;
int bridge_verbose;

void bridge_log(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
}

double bridge_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static void on_signal(int sig)
{
	(void)sig;
	bridge_stop = 1;
}

void bridge_setup_process(int prio)
{
	struct sigaction sa = { .sa_handler = on_signal };
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);

	struct sched_param sp = { .sched_priority = prio };
	if (sched_setscheduler(0, SCHED_FIFO, &sp) < 0 && bridge_verbose)
		bridge_log("SCHED_FIFO not available (%s); running at normal priority",
			   strerror(errno));
}

/* ----- formats ----- */

static int fmt_ok(snd_pcm_format_t f)
{
	return f == SND_PCM_FORMAT_S24_LE || f == SND_PCM_FORMAT_S24_3LE ||
	       f == SND_PCM_FORMAT_S24_3BE || f == SND_PCM_FORMAT_S32_BE ||
	       f == SND_PCM_FORMAT_S32_LE || f == SND_PCM_FORMAT_S16_LE;
}

/* in (fmt) -> int32 holding 24-bit audio (the S24_LE layout) */
static void unpack(const void *in, snd_pcm_format_t fmt, int32_t *out, size_t samples)
{
	switch (fmt) {
	case SND_PCM_FORMAT_S24_3LE: s24_3le_to_s32(in, out, samples); break;
	case SND_PCM_FORMAT_S24_3BE: s24_3be_to_s32(in, out, samples); break;
	case SND_PCM_FORMAT_S32_BE:  s32be_to_s32(in, out, samples); break;
	case SND_PCM_FORMAT_S32_LE:  s32le_to_s32(in, out, samples); break;
	case SND_PCM_FORMAT_S16_LE:  s16le_to_s32(in, out, samples); break;
	default: s24le_to_s32(in, out, samples); break; /* S24_LE: sign from bit 23 */
	}
}

/* int32 (24-bit audio) -> out (fmt) */
static void pack(const int32_t *in, void *out, snd_pcm_format_t fmt, size_t samples)
{
	switch (fmt) {
	case SND_PCM_FORMAT_S24_3LE: s32_to_s24_3le(in, out, samples); break;
	case SND_PCM_FORMAT_S24_3BE: s32_to_s24_3be(in, out, samples); break;
	case SND_PCM_FORMAT_S32_BE:  s32_to_s32be(in, out, samples); break;
	case SND_PCM_FORMAT_S32_LE:  s32_to_s32le(in, out, samples); break;
	case SND_PCM_FORMAT_S16_LE:  s32_to_s16le(in, out, samples); break;
	default: memcpy(out, in, samples * 4); break;
	}
}

/* Copy `frames` frames of `from` channels into `to` channels: the first
 * min(from, to) carried, extra channels zero. In place is not allowed. */
static void remap(const int32_t *in, unsigned int from, int32_t *out, unsigned int to,
		  size_t frames)
{
	unsigned int keep = from < to ? from : to;
	for (size_t f = 0; f < frames; f++) {
		unsigned int c = 0;
		for (; c < keep; c++)
			out[f * to + c] = in[f * from + c];
		for (; c < to; c++)
			out[f * to + c] = 0;
	}
}

/* ----- PCM setup ----- */

static unsigned int play_ch(const struct bridge_dir *d)
{
	return d->play_channels ? d->play_channels : d->channels;
}

static unsigned int cap_rate(const struct bridge_dir *d)
{
	return d->cap_rate ? d->cap_rate : d->rate;
}

static unsigned int play_rate(const struct bridge_dir *d)
{
	return d->play_rate ? d->play_rate : d->rate;
}

static int open_pcm(snd_pcm_t **h, const char *dev, snd_pcm_stream_t dir,
		    snd_pcm_format_t fmt, unsigned int channels, unsigned int want_rate,
		    snd_pcm_uframes_t *period, snd_pcm_uframes_t *buffer)
{
	snd_pcm_hw_params_t *hw;
	snd_pcm_sw_params_t *sw;
	const char *what = dir == SND_PCM_STREAM_PLAYBACK ? "playback" : "capture";
	unsigned int rate = want_rate;
	int err;

	if ((err = snd_pcm_open(h, dev, dir, SND_PCM_NONBLOCK)) < 0) {
		bridge_log("%s %s: open: %s", what, dev, snd_strerror(err));
		return err;
	}
	snd_pcm_hw_params_alloca(&hw);
	snd_pcm_hw_params_any(*h, hw);
	if ((err = snd_pcm_hw_params_set_access(*h, hw, SND_PCM_ACCESS_RW_INTERLEAVED)) < 0 ||
	    (err = snd_pcm_hw_params_set_format(*h, hw, fmt)) < 0 ||
	    (err = snd_pcm_hw_params_set_channels(*h, hw, channels)) < 0 ||
	    (err = snd_pcm_hw_params_set_rate_near(*h, hw, &rate, 0)) < 0 ||
	    (err = snd_pcm_hw_params_set_period_size_near(*h, hw, period, 0)) < 0 ||
	    (err = snd_pcm_hw_params_set_buffer_size_near(*h, hw, buffer)) < 0 ||
	    (err = snd_pcm_hw_params(*h, hw)) < 0) {
		snd_output_t *out;
		bridge_log("%s %s: hw params refused: %s; the device allows:",
			   what, dev, snd_strerror(err));
		snd_output_stdio_attach(&out, stderr, 0);
		snd_pcm_hw_params_any(*h, hw);
		snd_pcm_hw_params_dump(hw, out);
		snd_output_close(out);
		snd_pcm_close(*h);
		*h = NULL;
		return err;
	}
	snd_pcm_hw_params_get_period_size(hw, period, NULL);
	snd_pcm_hw_params_get_buffer_size(hw, buffer);
	if (rate != want_rate)
		bridge_log("%s %s: rate %u, not %u", what, dev, rate, want_rate);

	snd_pcm_sw_params_alloca(&sw);
	snd_pcm_sw_params_current(*h, sw);
	/*
	 * Capture wakes the poll per period. Playback only matters to the poll
	 * when it is (nearly) empty: with avail_min = buffer a hw playback PCM
	 * doesn't wake it all the time; an ioplug (AAF) PCM's descriptor is its
	 * own timer, whatever avail_min says.
	 */
	snd_pcm_sw_params_set_avail_min(*h, sw,
		dir == SND_PCM_STREAM_PLAYBACK ? *buffer : *period);
	/* playback starts explicitly, after the prefill */
	snd_pcm_sw_params_set_start_threshold(*h, sw,
		dir == SND_PCM_STREAM_PLAYBACK ? *buffer + 1 : 1);
	snd_pcm_sw_params(*h, sw);

	bridge_log("%s %s: %s, %u ch, period %lu, buffer %lu frames", what, dev,
		   snd_pcm_format_name(fmt), channels, *period, *buffer);
	return 0;
}

/* ----- a side: an ALSA PCM or a block of the port pool (D3) ----- */

struct side {
	const char *dev;
	int playback;
	snd_pcm_t *pcm;                    /* ALSA, or */
	struct pool *pool;                 /* the pool: */
	struct pool_block blk;
};

static int is_pool(const char *dev)
{
	return !strncmp(dev, "pool:", 5);
}

/* "pool:N": ports N .. N + channels - 1 of the pool, numbered from 1 as the
 * patch and devd number them (slot N - 1). The pool's samples are S24 in
 * int32 at 48 kHz on the PL's clock: fmt S24_LE, rate 48000. */
static int open_pool(struct side *s, snd_pcm_format_t fmt, unsigned int channels,
		     unsigned int rate, snd_pcm_uframes_t period, snd_pcm_uframes_t *buffer)
{
	const char *what = s->playback ? "playback" : "capture";
	char *end;
	long n = strtol(s->dev + 5, &end, 10);
	int err;

	if (end == s->dev + 5 || *end || n < 1) {
		bridge_log("%s %s: the pool's first port, from 1", what, s->dev);
		return -EINVAL;
	}
	if (fmt != SND_PCM_FORMAT_S24_LE || rate != POOL_RATE) {
		bridge_log("%s %s: the pool is S24_LE at %u Hz", what, s->dev, POOL_RATE);
		return -EINVAL;
	}
	s->pool = pool_open(NULL);
	if (!s->pool)
		return -ENODEV;
	err = pool_block_init(&s->blk, s->pool, s->playback, (unsigned int)n - 1, channels);
	if (err < 0) {
		bridge_log("%s %s: %u ports from %ld: outside the pool's %u", what, s->dev,
			   channels, n, pool_ports(s->pool));
		pool_close(s->pool);
		s->pool = NULL;
		return err;
	}
	/* what may be queued: never more than the ring, less the PL's lead */
	if (*buffer > pool_ring(s->pool) - POOL_LEAD - 1)
		*buffer = pool_ring(s->pool) - POOL_LEAD - 1;
	bridge_log("%s %s: pool ports %ld-%ld of %u, ring %u frames, period %lu", what, s->dev,
		   n, n + channels - 1, pool_ports(s->pool), pool_ring(s->pool), period);
	return 0;
}

static int side_open(struct side *s, const char *dev, int playback, snd_pcm_format_t fmt,
		     unsigned int channels, unsigned int rate, snd_pcm_uframes_t *period,
		     snd_pcm_uframes_t *buffer)
{
	*s = (struct side){ .dev = dev, .playback = playback };
	if (is_pool(dev))
		return open_pool(s, fmt, channels, rate, *period, buffer);
	return open_pcm(&s->pcm, dev, playback ? SND_PCM_STREAM_PLAYBACK : SND_PCM_STREAM_CAPTURE,
			fmt, channels, rate, period, buffer);
}

static void side_close(struct side *s)
{
	if (s->pcm)
		snd_pcm_close(s->pcm);
	if (s->pool)
		pool_close(s->pool);
	s->pcm = NULL;
	s->pool = NULL;
}

/* The descriptors to poll: a pool's playback needs none (it is never woken
 * for); its capture is woken by the PL's interrupt. A PCM's playback only
 * while it runs (see bridge_run). */
static int side_poll_count(struct side *s)
{
	if (s->pool)
		return s->playback ? 0 : 1;
	if (s->playback && snd_pcm_state(s->pcm) != SND_PCM_STATE_RUNNING)
		return 0;
	return snd_pcm_poll_descriptors_count(s->pcm);
}

static int side_poll_fill(struct side *s, struct pollfd *pfd, int n)
{
	if (s->pool) {
		pfd[0] = (struct pollfd){ .fd = pool_fd(s->pool), .events = POLLIN };
		return 1;
	}
	return snd_pcm_poll_descriptors(s->pcm, pfd, n);
}

static int side_revents(struct side *s, struct pollfd *pfd, int n, unsigned short *rev)
{
	if (s->pool) {
		*rev = pfd[0].revents;
		if (pfd[0].revents & POLLIN)
			pool_wait(s->pool, 0, NULL);     /* take the wake-up */
		return 0;
	}
	return snd_pcm_poll_descriptors_revents(s->pcm, pfd, n, rev);
}

/* Started (or waiting to be): what the stall watchdog watches. */
static int side_active(struct side *s)
{
	snd_pcm_state_t st;

	if (s->pool)
		return 1;
	st = snd_pcm_state(s->pcm);
	return st == SND_PCM_STATE_RUNNING || st == SND_PCM_STATE_PREPARED;
}

/* The playback queue in frames; 0 if it can be read */
static int side_delay(struct side *s, snd_pcm_sframes_t *delay)
{
	if (s->pool) {
		*delay = pool_queued(&s->blk);
		return 0;
	}
	return snd_pcm_delay(s->pcm, delay);
}

static snd_pcm_sframes_t side_avail(struct side *s)
{
	return s->pool ? pool_avail(&s->blk) : snd_pcm_avail_update(s->pcm);
}

static snd_pcm_sframes_t side_read(struct side *s, void *buf, snd_pcm_uframes_t n)
{
	if (s->pool) {
		long k = pool_read(&s->blk, buf, (long)n);
		return k == 0 ? -EAGAIN : k;
	}
	return snd_pcm_readi(s->pcm, buf, n);
}

static snd_pcm_sframes_t side_write(struct side *s, const void *buf, snd_pcm_uframes_t n)
{
	return s->pool ? pool_write(&s->blk, buf, (long)n) : snd_pcm_writei(s->pcm, buf, n);
}

/* The frames written (0 if none could be). A pool's silence is frames
 * skipped: the PL zeroed them after their last fetch. */
static long write_silence(struct side *play, const struct bridge_dir *d,
			  snd_pcm_uframes_t frames)
{
	size_t bytes;
	void *z;
	snd_pcm_sframes_t w;

	if (play->pool) {
		pool_skip(&play->blk, (long)frames);
		return (long)frames;
	}
	bytes = frames * play_ch(d) * snd_pcm_format_physical_width(d->play_fmt) / 8;
	z = calloc(1, bytes);
	w = z ? snd_pcm_writei(play->pcm, z, frames) : 0;
	free(z);
	return w > 0 ? w : 0;
}

/* Both return the frames queued by the (re)start: the stall watchdog counts
 * consumption from there. */
static long prefill(struct side *play, const struct bridge_dir *d)
{
	long w;

	if (play->pool) {
		pool_restart(&play->blk, (long)d->target);
		return pool_queued(&play->blk);
	}
	w = write_silence(play, d, d->target);
	snd_pcm_start(play->pcm);
	return w;
}

/* What the bridge tracks of the playback's consumption (bridge_watch.h). */
struct play_watch {
	struct bridge_stall stall;
	struct bridge_drop drop;
};

static long restart_play(struct side *play, const struct bridge_dir *d, int err,
			 struct play_watch *pwt)
{
	long w;

	if (play->pcm) {
		snd_pcm_recover(play->pcm, err, 1);
		snd_pcm_drop(play->pcm);
		snd_pcm_prepare(play->pcm);
	}
	w = prefill(play, d);
	bridge_stall_reset(&pwt->stall, 0, bridge_now());
	bridge_drop_reset(&pwt->drop);
	return w;
}

static void restart_cap(struct side *cap, int err)
{
	if (cap->pool) {
		pool_restart(&cap->blk, 0);
		return;
	}
	snd_pcm_recover(cap->pcm, err, 1);
	snd_pcm_drop(cap->pcm);
	snd_pcm_prepare(cap->pcm);
	snd_pcm_start(cap->pcm);
}

static void start_cap(struct side *cap)
{
	if (cap->pool)
		pool_restart(&cap->blk, 0);
	else
		snd_pcm_start(cap->pcm);
}

static const char *strerr(int err)
{
	return snd_strerror(err);
}

/* ----- one direction ----- */

void *bridge_run(void *arg)
{
	struct bridge_dir *d = arg;
	const struct bridge_servo *sv = d->servo;
	const struct bridge_rate *rs = d->resampler;
	const unsigned int cch = d->channels, pch = play_ch(d);
	const unsigned int wide_ch = cch < pch ? cch : pch;
	const unsigned int mch = d->carry && d->carry < wide_ch ? d->carry : wide_ch;   /* carried (and resampled) */
	const unsigned int crate = cap_rate(d), prate = play_rate(d);
	struct side cap = { 0 }, play = { 0 };
	snd_pcm_uframes_t cp = d->period, cb = d->period * d->periods;
	snd_pcm_uframes_t pp = d->period, pb = d->period * d->periods;
	double err_avg = 0, t_last, t_log, t_hold = 0;
	long frames_moved = 0, xruns_cap = 0, xruns_play = 0, coarse = 0, idle = 0;
	long steps = 0, stalls = 0;
	long pw = 0;                        /* frames written since playback's (re)start */
	struct play_watch pwt = { .stall = { .stall_s = d->stall_s } };
	struct bridge_stall *const stall = &pwt.stall;
	int step_fd = -1;
	void *inbuf = NULL, *outbuf = NULL;
	int32_t *mid = NULL, *narrow = NULL, *rated = NULL, *wide = NULL;
	long max_out;
	int servo_on = 0, rate_on = 0;

	if (!fmt_ok(d->cap_fmt) || !fmt_ok(d->play_fmt)) {
		bridge_log("%s: unsupported format", d->name);
		goto fail;
	}
	if (crate != prate && !rs) {
		bridge_log("%s: rates %u and %u need a rate stage", d->name, crate, prate);
		goto fail;
	}
	if (side_open(&cap, d->cap_dev, 0, d->cap_fmt, cch, crate, &cp, &cb) < 0 ||
	    side_open(&play, d->play_dev, 1, d->play_fmt, pch, prate, &pp, &pb) < 0)
		goto fail;
	if (cp != pp)
		bridge_log("%s: capture period %lu != playback period %lu", d->name, cp, pp);
	if (rs) {
		if (rs->start(rs->ctx, mch) < 0)
			goto fail;
		rate_on = 1;
	}
	if (sv) {
		if (sv->start(sv->ctx) < 0)
			goto fail;
		servo_on = 1;
	}

	/* capture -> mid (cch) -> narrow (mch) -> [rate] -> rated (mch) -> wide (pch) -> out */
	max_out = rs ? BRIDGE_RATE_MAX_OUT((long)((double)cp * prate / crate) + 1) : (long)cp;
	inbuf  = malloc(cp * cch * 4);
	mid    = malloc(cp * cch * sizeof(int32_t));
	narrow = malloc(cp * mch * sizeof(int32_t));
	rated  = malloc(max_out * mch * sizeof(int32_t));
	wide   = malloc(max_out * pch * sizeof(int32_t));
	outbuf = malloc(max_out * pch * 4);
	if (!inbuf || !mid || !narrow || !rated || !wide || !outbuf) {
		bridge_log("%s: out of memory", d->name);
		goto fail;
	}

	if (d->realtime) {
		step_fd = bridge_clockstep_open();
		if (step_fd < 0) {
			bridge_log("%s: clock-step detector: %s", d->name, strerror(-step_fd));
			goto fail;
		}
	}

	pw = prefill(&play, d);
	start_cap(&cap);
	t_last = t_log = bridge_now();
	bridge_stall_reset(stall, 0, t_last);

	while (!bridge_stop) {
		struct pollfd pfd[MAX_PFD];
		unsigned short crev = 0, prev = 0;
		int nc, np, ns, err, idle_pass;
		snd_pcm_sframes_t av, delay;

		/*
		 * Ask for exactly each PCM's own descriptor count: the AAF
		 * plugin (an ioplug) refuses any other 'space' with -EINVAL
		 * (aaf_poll_descriptors: space != FD_COUNT_*), which the first
		 * AVB bridge, asking for "up to MAX_PFD", died on at start-up
		 * (Phase 10 bench, 2026-09-30).
		 *
		 * Playback is polled only while it runs. A drained hw playback
		 * (e.g. while the source is idle) sits in XRUN, and its
		 * descriptor would then report an error on every poll: a busy
		 * loop. Stopped, it is restarted by the next write instead, as
		 * the Phase 8 bridge did. (A pool's playback is never polled.)
		 */
		int cc = side_poll_count(&cap);
		int pc = side_poll_count(&play);
		if (cc <= 0 || pc < 0 || cc + pc + 1 > MAX_PFD) {
			bridge_log("%s: poll descriptor counts %d + %d", d->name, cc, pc);
			goto fail;
		}
		nc = side_poll_fill(&cap, pfd, cc);
		np = pc > 0 ? side_poll_fill(&play, pfd + nc, pc) : 0;
		if (nc < 0 || np < 0) {
			bridge_log("%s: poll descriptors: %s", d->name,
				   strerr(nc < 0 ? nc : np));
			goto fail;
		}
		ns = 0;
		if (step_fd >= 0) {
			pfd[nc + np] = (struct pollfd){ .fd = step_fd, .events = POLLIN };
			ns = 1;
		}
		err = poll(pfd, nc + np + ns, IDLE_MS);
		if (err < 0 && errno != EINTR) {
			bridge_log("%s: poll: %s", d->name, strerror(errno));
			goto fail;
		}

		/*
		 * A CLOCK_REALTIME step (H-F4, bridge_watch.h): the AAF timers
		 * would stay armed at the old time (stepped back: silent for as
		 * long as the step). Restart the PCMs on that clock, which re-arms
		 * them from the new time. Before anything is read or written.
		 */
		if (ns && err > 0 && (pfd[nc + np].revents & POLLIN)) {
			int s = bridge_clockstep_check(step_fd);
			if (s < 0) {
				bridge_log("%s: clock-step detector: %s", d->name, strerror(-s));
				goto fail;
			}
			if (s > 0) {
				steps++;
				bridge_log("%s: the system clock was stepped; restarting the %s",
					   d->name,
					   d->realtime == (BRIDGE_RT_CAP | BRIDGE_RT_PLAY) ?
					   "capture and the playback" :
					   d->realtime & BRIDGE_RT_PLAY ? "playback" : "capture");
				if (d->realtime & BRIDGE_RT_PLAY)
					pw = restart_play(&play, d, 0, &pwt);
				if (d->realtime & BRIDGE_RT_CAP)
					restart_cap(&cap, 0);
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
				continue;
			}
		}

		/*
		 * The stall watchdog (playback started, nothing consumed for
		 * stall_s): checked on every pass, idle ones included.
		 */
		if (stall->stall_s > 0) {
			int active = side_active(&play);
			long consumed = 0;
			if (active && side_delay(&play, &delay) == 0)
				consumed = pw - (long)delay;
			else
				active = 0;
			if (bridge_stall_check(stall, active, consumed, bridge_now())) {
				stalls++;
				bridge_log("%s: playback %s started but consumed nothing for %.1f s; "
					   "restarting it", d->name, d->play_dev, d->stall_s);
				pw = restart_play(&play, d, 0, &pwt);
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
				continue;
			}
		}

		/*
		 * Idle (nothing in IDLE_MS: the source is off) or a signal: no PCM
		 * work, but still the 10 s line below, so an idle direction says
		 * "0 frames/s" instead of nothing (hardening: the USB A mac->pl
		 * line was missing from fpgamixer-health while the Mac played
		 * nothing). The servo treats it like a hold.
		 */
		idle_pass = err <= 0;
		if (idle_pass)
			goto tick;

		/* Let both PCMs handle their events: for the AAF plugin this is
		 * where a timer tick transmits a period (playback) or presents
		 * one (capture), and where received PDUs are taken in. */
		err = np > 0 ? side_revents(&play, pfd + nc, np, &prev) : 0;
		if (err < 0) {
			xruns_play++;
			if (bridge_verbose)
				bridge_log("%s: playback %s", d->name, strerr(err));
			pw = restart_play(&play, d, err, &pwt);
			t_hold = bridge_now() + d->hold_s;
			err_avg = 0;
			continue;
		}
		err = side_revents(&cap, pfd, nc, &crev);
		if (err < 0) {
			av = err;
			goto cap_xrun;
		}

		av = side_avail(&cap);
		if (av < 0)
			goto cap_xrun;

		while (av >= (snd_pcm_sframes_t)cp && !bridge_stop) {
			snd_pcm_sframes_t n, w;

			n = side_read(&cap, inbuf, cp);
			if (n == -EAGAIN)
				break;
			if (n < 0) {
				av = n;
				goto cap_xrun;
			}
			av -= n;

			/*
			 * Coarse correction, before anything else: a queue more
			 * than `coarse` over target is drained by dropping this
			 * period; one more than `coarse` under is topped up with
			 * silence below. (The USB bridge's start-up case: the
			 * gadget's IN stream only runs once the Mac opens its
			 * inputs; Phase 8, 2026-09-26.) A servo keeps its state.
			 * A drop while the playback consumes nothing is counted as
			 * idle, apart from the coarse fixes (H-F1, bridge_watch.h).
			 */
			if (side_delay(&play, &delay) == 0 &&
			    delay > (snd_pcm_sframes_t)(d->target + d->coarse)) {
				if (bridge_drop_idle(&pwt.drop, pw - (long)delay))
					idle++;
				else
					coarse++;
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
				continue;
			}

			long m = n;
			unpack(inbuf, d->cap_fmt, mid, n * cch);
			remap(mid, cch, narrow, mch, n);
			if (rs) {
				m = rs->process(rs->ctx, narrow, n, rated, max_out);
				if (m < 0) {
					bridge_log("%s: rate stage failed", d->name);
					goto fail;
				}
			} else {
				memcpy(rated, narrow, n * mch * sizeof(int32_t));
			}
			remap(rated, mch, wide, pch, m);
			pack(wide, outbuf, d->play_fmt, m * pch);
			if (m == 0)
				continue;              /* the converter is still filling */
			w = side_write(&play, outbuf, m);
			if (w == -EAGAIN) {              /* no room: treat as too full */
				if (side_delay(&play, &delay) == 0 &&
				    bridge_drop_idle(&pwt.drop, pw - (long)delay))
					idle++;
				else
					coarse++;
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
				continue;
			}
			if (w < 0) {
				xruns_play++;
				if (bridge_verbose)
					bridge_log("%s: playback %s", d->name, strerr(w));
				pw = restart_play(&play, d, w, &pwt);
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
				continue;
			}
			frames_moved += w;
			pw += w;

			if (side_delay(&play, &delay) == 0 &&
			    delay < (snd_pcm_sframes_t)d->target - (snd_pcm_sframes_t)d->coarse) {
				pw += write_silence(&play, d, d->target - delay);
				coarse++;
				t_hold = bridge_now() + d->hold_s;
				err_avg = 0;
			}

			if (side_delay(&play, &delay) == 0)
				err_avg += 0.2 * ((double)(delay - (snd_pcm_sframes_t)d->target) - err_avg);
		}

tick:;
		double t = bridge_now();
		/* After an xrun or a coarse fix the queue restarts near the
		 * setpoint and the filter restarts; a servo sits out hold_s so
		 * the transient isn't integrated. */
		if (t < t_hold || idle_pass) {
			t_last = t;
		} else if (sv && t - t_last >= d->update_s) {
			sv->update(sv->ctx, err_avg, t - t_last);
			t_last = t;
		}
		if (t - t_log >= LOG_S) {
			char extra[160] = "";
			if (sv && sv->describe)
				sv->describe(sv->ctx, extra, sizeof extra);
			if (rs && rs->describe) {
				size_t used = strlen(extra);
				if (used && used + 2 < sizeof extra) {
					strcat(extra, ", ");
					used += 2;
				}
				rs->describe(rs->ctx, extra + used, sizeof extra - used);
			}
			char watch[64] = "";
			if (d->realtime || d->stall_s > 0)
				snprintf(watch, sizeof watch, ", clock steps %ld, stalls %ld",
					 steps, stalls);
			bridge_log("%s: %.0f frames/s, queue %+.1f frames from target%s%s, "
				   "xruns %ld/%ld (capture/playback), coarse fixes %ld, "
				   "idle drops %ld%s",
				   d->name, frames_moved / (t - t_log), err_avg,
				   extra[0] ? ", " : "", extra, xruns_cap, xruns_play, coarse,
				   idle, watch);
			frames_moved = 0;
			t_log = t;
		}
		continue;

cap_xrun:
		xruns_cap++;
		if (bridge_verbose)
			bridge_log("%s: capture %s", d->name, strerr((int)av));
		restart_cap(&cap, (int)av);
		t_hold = bridge_now() + d->hold_s;
		err_avg = 0;
	}
	goto out;

fail:
	bridge_failed = 1;
	bridge_stop = 1;
out:
	if (servo_on && sv->stop)
		sv->stop(sv->ctx);
	if (rate_on && rs->stop)
		rs->stop(rs->ctx);
	side_close(&cap);
	side_close(&play);
	if (step_fd >= 0) close(step_fd);
	free(inbuf);
	free(outbuf);
	free(mid);
	free(narrow);
	free(rated);
	free(wide);
	bridge_log("%s: stopped", d->name);
	return NULL;
}
