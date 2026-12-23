// SPDX-License-Identifier: MIT
/*
 * fpgamixer-usbhost-bridge: the USB-host front door's Linux half (Phase 11;
 * made generic in D1, discovery proposal sec. 13.3). Moves audio between one
 * class-compliant USB audio device on the board's Type-A ports and a PS<->PL
 * link card (8 ch, S24_LE, mclk time):
 *
 *   A  device capture -> [resample] -> link playback   (its inputs -> core)
 *   B  link capture   -> [resample] -> device playback (core -> its outputs)
 *
 * Nothing here knows a device: fpgamixer-devd says which card, its format,
 * rate and channel count each way, and how many of its channels have ports
 * (all of them read from what the USB audio class standard reports). A
 * device with no inputs or no outputs runs one direction only.
 *
 * The two clocks are unrelated (the device's crystal vs mclk, which is
 * locked to gPTP), and neither can be steered from here, so each direction
 * resamples (bridge_rate_src, libsamplerate). The ratio's centre is the two
 * rates' ratio (1 at 48 kHz; 48000 / 44100 for a 44.1 kHz device), and a PI
 * servo on that direction's playback queue trims it: a queue above target
 * means too many frames are produced, so the ratio goes down (both
 * directions alike, since the resampler always sits before the playback
 * queue).
 *
 * Only the channels with ports are carried and resampled, the first ones in
 * order; a device's outputs without ports get zeros (bridge_core's channel
 * remap). On the port pool (D3: -l pool:N into the core, -L pool:N out of
 * it) the blocks are exactly the carried channels, any number; on an ALSA
 * link card (before D3) it opens at 8 and the rest get zeros.
 *
 * fpgamixer-devd starts it (fpgamixer-usbhost-bridge@.service) when the
 * device has ports and stops it when the device goes or its ports change.
 * It exits when the card goes away; an unplugged device is silence on its
 * core channels (pcm_link plays zeros when starved).
 *
 * Usage: fpgamixer-usbhost-bridge -c CARD -l LINK_IN [-L LINK_OUT]
 *            [-i IN -f FORMAT [-r RATE] [-I CARRIED]]
 *            [-o OUT -F FORMAT [-R RATE] [-O CARRIED]]
 *            [-q fastest|medium|best|linear] [-v]
 *   CARD     the ALSA card, its number or id
 *   IN, OUT  the device's capture / playback channels at its rate (0: none)
 *   FORMAT   its sample format each way (ALSA names: S16_LE, S24_3LE, S32_LE, ...)
 *   RATE     its rate each way (default 48000)
 *   CARRIED  how many of them have ports (default all; at most 8 on a link card)
 *   LINK_IN  the link into the core: pool:N, its first port (devd's), or a card
 *   LINK_OUT the link out of the core (default LINK_IN's)
 */
#define _GNU_SOURCE
#include "bridge_core.h"
#include "bridge_rate_src.h"

#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define LINK_CHANNELS 8
#define LINK_RATE     48000
#define PERIOD        192        /* frames; 4 ms (the USB bridge's) */
#define PERIODS       4          /* the link allows 2..6 */
#define TARGET        (PERIOD * 2)
#define UPDATE_MS     100
#define RATIO_SPAN    1000.0     /* ppm: clamp around the centre (crystals are +/- 100) */
#define KP            0.5        /* ppm per frame of queue error */
#define KI            0.05       /* ppm per frame-second */
#define COARSE        PERIOD
#define HOLD_S        1.0
#define MAX_CHANNELS  64         /* a device's channels each way */

/* ----- the servo: queue error -> resampler ratio ----- */

struct ratio_servo {
	const char *dir_name;
	struct rate_src *rs;
	double centre;               /* output rate / input rate */
	double integ, ppm;
};

static int servo_start(void *ctx)
{
	struct ratio_servo *s = ctx;
	s->integ = 0;
	s->ppm = 0;
	rate_src_set_ratio(s->rs, s->centre);
	return 0;
}

static void servo_update(void *ctx, double err_avg, double dt)
{
	struct ratio_servo *s = ctx;
	s->integ += err_avg * dt;
	/* anti-windup: the integral alone may not exceed the span */
	if (KI * s->integ >  RATIO_SPAN) s->integ =  RATIO_SPAN / KI;
	if (KI * s->integ < -RATIO_SPAN) s->integ = -RATIO_SPAN / KI;
	double ppm = KP * err_avg + KI * s->integ;
	if (ppm >  RATIO_SPAN) ppm =  RATIO_SPAN;
	if (ppm < -RATIO_SPAN) ppm = -RATIO_SPAN;
	s->ppm = ppm;
	rate_src_set_ratio(s->rs, s->centre * (1.0 - ppm * 1e-6));    /* queue high -> fewer frames */
}

static void servo_describe(void *ctx, char *buf, size_t n)
{
	snprintf(buf, n, "integral %.0f", ((struct ratio_servo *)ctx)->integ);
}

static void servo_stop(void *ctx)
{
	(void)ctx;
}

static int converter_from(const char *q)
{
	if (!strcmp(q, "fastest")) return SRC_SINC_FASTEST;
	if (!strcmp(q, "medium"))  return SRC_SINC_MEDIUM_QUALITY;
	if (!strcmp(q, "best"))    return SRC_SINC_BEST_QUALITY;
	if (!strcmp(q, "linear"))  return SRC_LINEAR;
	return -1;
}

static int usage(const char *me)
{
	fprintf(stderr, "usage: %s -c CARD -l LINK_IN [-L LINK_OUT] [-i IN -f FORMAT [-r RATE] [-I CARRIED]]\n"
		"       [-o OUT -F FORMAT [-R RATE] [-O CARRIED]] [-q fastest|medium|best|linear] [-v]\n",
		me);
	return 2;
}

/* One direction's device side, from the options. */
struct side {
	unsigned int channels, rate, carried;
	snd_pcm_format_t fmt;
	const char *fmt_name;
};

static int side_ok(const char *what, struct side *s)
{
	if (!s->channels)
		return 1;
	if (s->channels > MAX_CHANNELS) {
		fprintf(stderr, "%s: %u channels, at most %d\n", what, s->channels, MAX_CHANNELS);
		return 0;
	}
	if (!s->fmt_name || (s->fmt = snd_pcm_format_value(s->fmt_name)) == SND_PCM_FORMAT_UNKNOWN) {
		fprintf(stderr, "%s: a sample format is needed (-f / -F)\n", what);
		return 0;
	}
	if (s->rate < 8000 || s->rate > 384000) {
		fprintf(stderr, "%s: rate %u\n", what, s->rate);
		return 0;
	}
	if (!s->carried || s->carried > s->channels)
		s->carried = s->channels;
	return 1;
}

static int is_pool(const char *link)
{
	return !strncmp(link, "pool:", 5);
}

/* The link side's channel count: a pool block is exactly the carried
 * channels; a link card opens at LINK_CHANNELS and carries at most that. */
static unsigned int link_channels(const char *link, struct side *s)
{
	if (is_pool(link))
		return s->carried;
	if (s->carried > LINK_CHANNELS)
		s->carried = LINK_CHANNELS;
	return LINK_CHANNELS;
}

int main(int argc, char **argv)
{
	const char *card = NULL, *link = NULL, *link_out = NULL, *quality = "fastest";
	struct side in = { .rate = LINK_RATE }, out = { .rate = LINK_RATE };
	char dev[64];
	pthread_t ta, tb;
	int c, conv;

	while ((c = getopt(argc, argv, "c:l:L:i:f:r:I:o:F:R:O:q:v")) != -1) {
		switch (c) {
		case 'c': card = optarg; break;
		case 'l': link = optarg; break;
		case 'L': link_out = optarg; break;
		case 'i': in.channels = (unsigned int)atoi(optarg); break;
		case 'f': in.fmt_name = optarg; break;
		case 'r': in.rate = (unsigned int)atoi(optarg); break;
		case 'I': in.carried = (unsigned int)atoi(optarg); break;
		case 'o': out.channels = (unsigned int)atoi(optarg); break;
		case 'F': out.fmt_name = optarg; break;
		case 'R': out.rate = (unsigned int)atoi(optarg); break;
		case 'O': out.carried = (unsigned int)atoi(optarg); break;
		case 'q': quality = optarg; break;
		case 'v': bridge_verbose = 1; break;
		default:  return usage(argv[0]);
		}
	}
	if (!card || !link || optind != argc)
		return usage(argv[0]);
	if (!link_out)
		link_out = link;
	if ((conv = converter_from(quality)) < 0) {
		fprintf(stderr, "bad -q\n");
		return 2;
	}
	if (!side_ok("inputs", &in) || !side_ok("outputs", &out))
		return 2;
	const unsigned int link_in_ch = link_channels(link, &in);
	const unsigned int link_out_ch = link_channels(link_out, &out);
	if (!in.channels && !out.channels) {
		fprintf(stderr, "no inputs and no outputs (-i / -o)\n");
		return 2;
	}
	if (snd_card_get_index(card) < 0) {
		bridge_log("card '%s' not present", card);
		return 1;
	}
	snprintf(dev, sizeof dev, "hw:%s", card);

	struct rate_src ra = { .converter = conv, .name = "A usb->pl" };
	struct rate_src rb = { .converter = conv, .name = "B pl->usb" };
	struct ratio_servo sa = { .dir_name = "A usb->pl", .rs = &ra,
				  .centre = (double)LINK_RATE / in.rate };
	struct ratio_servo sb = { .dir_name = "B pl->usb", .rs = &rb,
				  .centre = (double)out.rate / LINK_RATE };
	const struct bridge_rate rra = RATE_SRC_OPS(&ra), rrb = RATE_SRC_OPS(&rb);
	const struct bridge_servo ssa = { &sa, servo_start, servo_update, servo_describe, servo_stop };
	const struct bridge_servo ssb = { &sb, servo_start, servo_update, servo_describe, servo_stop };

	struct bridge_dir a = {
		.name = "A usb->pl", .cap_dev = dev, .play_dev = link,
		.cap_fmt = in.fmt, .play_fmt = SND_PCM_FORMAT_S24_LE,
		.channels = in.channels, .play_channels = link_in_ch, .carry = in.carried,
		.rate = LINK_RATE, .cap_rate = in.rate, .play_rate = LINK_RATE,
		.period = PERIOD, .periods = PERIODS,
		.target = TARGET, .coarse = COARSE, .hold_s = HOLD_S,
		.update_s = UPDATE_MS / 1000.0, .servo = &ssa, .resampler = &rra,
	};
	struct bridge_dir b = {
		.name = "B pl->usb", .cap_dev = link_out, .play_dev = dev,
		.cap_fmt = SND_PCM_FORMAT_S24_LE, .play_fmt = out.fmt,
		.channels = link_out_ch, .play_channels = out.channels, .carry = out.carried,
		.rate = LINK_RATE, .cap_rate = LINK_RATE, .play_rate = out.rate,
		.period = PERIOD, .periods = PERIODS,
		.target = TARGET, .coarse = COARSE, .hold_s = HOLD_S,
		.update_s = UPDATE_MS / 1000.0, .servo = &ssb, .resampler = &rrb,
	};

	if (in.channels)
		bridge_log("inputs:  %s, %u ch %s at %u Hz, %u carried -> %s",
			   dev, in.channels, in.fmt_name, in.rate, in.carried, link);
	if (out.channels)
		bridge_log("outputs: %s -> %s, %u ch %s at %u Hz, %u carried",
			   link_out, dev, out.channels, out.fmt_name, out.rate, out.carried);
	bridge_log("resampler %s", quality);
	bridge_setup_process(50);
	if (in.channels)
		pthread_create(&ta, NULL, bridge_run, &a);
	if (out.channels)
		pthread_create(&tb, NULL, bridge_run, &b);

	/* Unplugged while running: stop both directions; devd sees it too. */
	while (!bridge_stop) {
		sleep(1);
		if (snd_card_get_index(card) < 0) {
			bridge_log("card '%s' gone; stopping", card);
			bridge_failed = 1;
			bridge_stop = 1;
		}
	}
	if (in.channels)
		pthread_join(ta, NULL);
	if (out.channels)
		pthread_join(tb, NULL);
	return bridge_failed ? 1 : 0;
}
