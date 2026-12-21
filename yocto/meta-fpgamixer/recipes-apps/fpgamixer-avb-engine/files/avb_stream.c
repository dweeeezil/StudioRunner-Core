// SPDX-License-Identifier: MIT
/* avb_stream.c: see avb_stream.h. */
#include "avb_stream.h"

/* ----- the timeline ----- */

#define WINDOW     AVB_SETTLE_BLOCKS    /* blocks per drift measurement */
#define TRIM_MAX   500          /* ns per block: 250 ppm at 2 ms */
#define BACK_NS    500000       /* earlier than this: the time jumped back */
#define AHEAD_NS   1000000      /* later than this ... */
#define AHEAD_N    8            /* ... this many times running: jumped forward */

void avb_timeline_init(struct avb_timeline *tl, unsigned int period)
{
	memset(tl, 0, sizeof *tl);
	tl->period = period;
	tl->period_ns = (int64_t)(period / AAF_FRAMES) * AAF_PDU_NS;
}

static void anchor(struct avb_timeline *tl, int64_t now)
{
	tl->t_ns = now;
	tl->min_phase = INT64_MAX;
	tl->trim = 0;
	tl->seen = tl->late = 0;
	tl->settle = AVB_SETTLE_BLOCKS - 1;
}

int avb_timeline_tick(struct avb_timeline *tl, int64_t now)
{
	int64_t phase;

	if (!tl->started) {
		tl->started = 1;
		if (tl->ticked)
			tl->frame += tl->period;
		tl->ticked = 1;
		anchor(tl, now);
		return 0;
	}
	tl->frame += tl->period;
	tl->t_ns += tl->period_ns + tl->trim;
	phase = now - tl->t_ns;
	if (tl->settle) {
		tl->settle--;
		if (phase < 0 && phase >= -tl->period_ns) {
			tl->t_ns = now;
			phase = 0;
			tl->min_phase = 0;
		}
	}
	tl->late = phase > AHEAD_NS ? tl->late + 1 : 0;
	if (phase < -BACK_NS || tl->late >= AHEAD_N) {
		anchor(tl, now);
		tl->steps++;
		return 1;
	}
	if (phase < tl->min_phase)
		tl->min_phase = phase;
	if (++tl->seen == WINDOW) {
		/* half the error, spread over the next window */
		int64_t t = tl->min_phase / (2 * WINDOW);
		tl->trim = t > TRIM_MAX ? TRIM_MAX : t < -TRIM_MAX ? -TRIM_MAX : t;
		tl->min_phase = INT64_MAX;
		tl->seen = 0;
	}
	return 0;
}

void avb_timeline_restart(struct avb_timeline *tl)
{
	tl->started = 0;
}

/* ----- receive ----- */

#define NEAR_NS     62500       /* 3 frames: a packet is where its number says */
#define MISFITS     4           /* packets elsewhere before we believe them */
#define QUIET       4           /* blocks without a packet: the talker stopped */

/* frames <-> ns; 6 frames are 125,000 ns */
static inline int64_t frames_ns(int64_t f) { return f * AAF_PDU_NS / AAF_FRAMES; }

static inline int64_t ns_frames(int64_t ns)     /* to the nearest */
{
	int64_t n = ns * AAF_FRAMES;
	return (n >= 0 ? n + AAF_PDU_NS / 2 : n - AAF_PDU_NS / 2) / AAF_PDU_NS;
}

void avb_rx_init(struct avb_rx_stream *s, uint64_t id, enum aaf_format f,
		 unsigned int channels, unsigned int first)
{
	memset(s, 0, sizeof *s);
	s->id = id;
	s->format = f;
	s->channels = channels;
	s->first = first;
	s->quiet = AVB_RING_FRAMES;             /* nothing in the ring to play out */
	s->spare = AVB_SPARE_NONE;
	aaf_header(s->want, id, f, channels);
}

static void store(struct avb_rx_stream *s, const uint8_t *audio, int64_t at, int64_t from)
{
	const unsigned int ch = s->channels;
	unsigned int pos = at & (AVB_RING_FRAMES - 1);

	if (at + AAF_FRAMES > from + AVB_RING_FRAMES) {
		s->early++;
		return;
	}
	if (at >= from && pos + AAF_FRAMES <= AVB_RING_FRAMES) {
		aaf_unpack(s->ring + pos * ch, audio, ch, AAF_FRAMES, s->format);
		return;
	}
	if (at < from)
		s->late++;
	for (int f = 0; f < AAF_FRAMES; f++, audio += ch * aaf_sample_bytes(s->format))
		if (at + f >= from)
			aaf_unpack(s->ring + ((at + f) & (AVB_RING_FRAMES - 1)) * ch,
				   audio, ch, 1, s->format);
}

void avb_rx_packet(struct avb_rx_stream *s, const uint8_t *pdu, size_t len,
		   int64_t frame, int64_t t_ns)
{
	const uint8_t seq = aaf_seq(pdu);
	const int timed = aaf_ptime_ok(pdu);
	/* only the low 32 bits travel: the nearest such time, +-2.1 s */
	const int64_t d = (int32_t)(aaf_ptime(pdu) - (uint32_t)t_ns);
	const int step = (int8_t)(seq - s->seq);
	int64_t at, err;

	if (!aaf_matches(pdu, len, s->want)) {
		s->bad_format++;
		return;
	}
	if (!s->locked) {
		if (!timed)
			return;
		goto by_time;
	}

	/* Where its number puts it, and how far off its timestamp is. */
	at = s->frame + (int64_t)step * AAF_FRAMES;
	err = d - s->phase / 256 - frames_ns(at - frame);
	if (timed && (err > NEAR_NS || err < -NEAR_NS)) {
		if (++s->misfits >= MISFITS) {
			s->resyncs++;
			goto by_time;
		}
	} else if (timed) {
		s->misfits = 0;
		s->phase += err * 4;            /* 1/64 of the error */
		if (s->phase > frames_ns(AVB_SLIP_FRAMES) * 256 ||
		    s->phase < -frames_ns(AVB_SLIP_FRAMES) * 256) {
			s->resyncs++;
			s->slips++;
			goto by_time;
		}
	}
	if (step > 1)
		s->lost += step - 1;
	goto place;

by_time:
	at = frame + ns_frames(d);
	s->phase = 0;                   /* the rest, under half a frame, is found below */
	s->locked = 1;
	s->misfits = 0;
	s->frame = at;
	s->seq = seq;
place:
	s->packets++;
	s->fresh = 1;
	if ((int8_t)(seq - s->seq) > 0) {       /* not a late or repeated one */
		s->seq = seq;
		s->frame = at;
	}
	if (at - frame < s->spare)
		s->spare = at - frame;
	store(s, pdu + AAF_HDR, at, frame);
}

void avb_rx_read(struct avb_rx_stream *s, int64_t frame, unsigned int frames,
		 int32_t *out, unsigned int stride)
{
	const unsigned int ch = s->channels;
	const size_t bytes = ch * sizeof(int32_t);

	if (s->fresh) {
		s->fresh = 0;
		s->quiet = 0;
	} else if (s->quiet < AVB_RING_FRAMES && ++s->quiet == QUIET && s->locked) {
		s->locked = 0;
		s->stops++;
	}
	out += s->first;
	/* stopped, and the ring has played out */
	if (!s->locked && s->quiet * frames >= AVB_RING_FRAMES) {
		for (; frames--; out += stride)
			memset(out, 0, bytes);
		return;
	}
	/* What is read is cleared, so what doesn't arrive is silence. */
	for (; frames; ) {
		unsigned int pos = frame & (AVB_RING_FRAMES - 1);
		unsigned int n = AVB_RING_FRAMES - pos < frames ? AVB_RING_FRAMES - pos : frames;
		int32_t *in = s->ring + pos * ch;

		for (unsigned int f = 0; f < n; f++, out += stride)
			memcpy(out, in + f * ch, bytes);
		memset(in, 0, n * bytes);
		frame += n;
		frames -= n;
	}
}

/* ----- send ----- */

void avb_tx_init(struct avb_tx_stream *s, uint64_t id, const uint8_t dst[6],
		 enum aaf_format f, unsigned int channels, unsigned int first)
{
	memset(s, 0, sizeof *s);
	s->id = id;
	memcpy(s->dst, dst, 6);
	aaf_header(s->hdr, id, f, channels);
	s->format = f;
	s->channels = channels;
	s->first = first;
	s->bytes = aaf_pdu_bytes(f, channels);
}

void avb_tx_packet(struct avb_tx_stream *s, uint8_t *pdu, const int32_t *in,
		   unsigned int stride, int64_t ptime_ns)
{
	memcpy(pdu, s->hdr, AAF_HDR);
	aaf_stamp(pdu, s->seq++, (uint32_t)ptime_ns);
	aaf_pack(pdu + AAF_HDR, in + s->first, stride, s->channels, AAF_FRAMES, s->format);
}
