// SPDX-License-Identifier: MIT
/* link_alsa.c: see link.h. The FPGA link card (S24_LE, 48 kHz). */
#include "link.h"

#include <alsa/asoundlib.h>
#include <stdio.h>
#include <stdlib.h>

#define RATE     48000
#define STALL_MS 500            /* a block comes every few ms while the FPGA runs */

struct link {
	snd_pcm_t *pcm;
	int to_core;
	unsigned int channels, period, periods, queue;
	int32_t *silence;
	struct link_counts n;
};

static int start(struct link *l)
{
	int err = snd_pcm_prepare(l->pcm);

	if (err >= 0 && l->to_core) {
		snd_pcm_sframes_t w = snd_pcm_writei(l->pcm, l->silence,
						     (snd_pcm_uframes_t)l->queue * l->period);
		err = w < 0 ? (int)w : 0;
	}
	if (err >= 0)
		err = snd_pcm_start(l->pcm);
	return err;
}

/* 0, or -1 if the card is gone. */
static int restart(struct link *l)
{
	int err;

	snd_pcm_drop(l->pcm);
	err = start(l);
	if (err < 0) {
		fprintf(stderr, "link %s: can't restart: %s\n",
			l->to_core ? "to core" : "from core", snd_strerror(err));
		return -1;
	}
	return 0;
}

static int broken(struct link *l, int err)
{
	if (err == -EINTR)
		return 0;
	if (err == -ENODEV || err == -EBADFD) {
		fprintf(stderr, "link: %s\n", snd_strerror(err));
		return -1;
	}
	l->n.xruns++;
	return restart(l);
}

struct link *link_open(const char *dev, int to_core, unsigned int channels,
		       unsigned int period, unsigned int periods, unsigned int queue)
{
	struct link *l = calloc(1, sizeof *l);
	const snd_pcm_uframes_t buffer = (snd_pcm_uframes_t)period * periods;
	snd_pcm_hw_params_t *hw;
	snd_pcm_sw_params_t *sw;
	const char *step = "open";
	int err;

	if (!l)
		return NULL;
	*l = (struct link){ .to_core = to_core, .channels = channels, .period = period,
			    .periods = periods, .queue = queue };
	l->silence = calloc((size_t)queue * period * channels, sizeof *l->silence);
	err = snd_pcm_open(&l->pcm, dev, to_core ? SND_PCM_STREAM_PLAYBACK :
			   SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK);
	if (err < 0) {
		l->pcm = NULL;
		goto fail;
	}
	step = "set-up";
	snd_pcm_hw_params_alloca(&hw);
	snd_pcm_sw_params_alloca(&sw);
	/* exactly this geometry: the timing rests on it */
	if ((err = snd_pcm_hw_params_any(l->pcm, hw)) < 0 ||
	    (err = snd_pcm_hw_params_set_access(l->pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED)) < 0 ||
	    (err = snd_pcm_hw_params_set_format(l->pcm, hw, SND_PCM_FORMAT_S24_LE)) < 0 ||
	    (err = snd_pcm_hw_params_set_channels(l->pcm, hw, channels)) < 0 ||
	    (err = snd_pcm_hw_params_set_rate(l->pcm, hw, RATE, 0)) < 0 ||
	    (err = snd_pcm_hw_params_set_period_size(l->pcm, hw, period, 0)) < 0 ||
	    (err = snd_pcm_hw_params_set_buffer_size(l->pcm, hw, buffer)) < 0 ||
	    (err = snd_pcm_hw_params(l->pcm, hw)) < 0 ||
	    (err = snd_pcm_sw_params_current(l->pcm, sw)) < 0 ||
	    /* to the core: woken when one block of the queue has been played */
	    (err = snd_pcm_sw_params_set_avail_min(l->pcm, sw,
			to_core ? buffer - (snd_pcm_uframes_t)(queue - 1) * period : period)) < 0 ||
	    /* started by us */
	    (err = snd_pcm_sw_params_set_start_threshold(l->pcm, sw, buffer + 1)) < 0 ||
	    (err = snd_pcm_sw_params(l->pcm, sw)) < 0)
		goto fail;
	step = "start";
	err = l->silence ? start(l) : -ENOMEM;
	if (err < 0)
		goto fail;
	return l;
fail:
	fprintf(stderr, "link %s, %s: %s: %s\n", dev, to_core ? "to core" : "from core", step,
		snd_strerror(err));
	link_close(l);
	return NULL;
}

void link_close(struct link *l)
{
	if (!l)
		return;
	if (l->pcm)
		snd_pcm_close(l->pcm);
	free(l->silence);
	free(l);
}

int link_wait(struct link *l)
{
	int r = snd_pcm_wait(l->pcm, STALL_MS);

	if (r > 0)
		return 1;
	if (r < 0)
		return broken(l, r);
	l->n.stalls++;
	return restart(l);
}

int link_write(struct link *l, const int32_t *block)
{
	snd_pcm_sframes_t w = snd_pcm_writei(l->pcm, block, l->period);

	if (w < 0)
		return broken(l, w);
	l->n.blocks++;
	return 1;
}

int link_read(struct link *l, int32_t *block)
{
	int r = link_wait(l);
	snd_pcm_sframes_t n;

	if (r <= 0)
		return r;
	n = snd_pcm_readi(l->pcm, block, l->period);
	if (n < 0)
		return broken(l, n);
	l->n.blocks++;
	return 1;
}

const struct link_counts *link_counts(const struct link *l)
{
	return &l->n;
}
