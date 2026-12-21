// SPDX-License-Identifier: MIT
/* avb_engine.c: see avb_engine.h. */
#include "avb_engine.h"

#include <errno.h>

/* ----- receive ----- */

#define RING_MS 32              /* a wake-up may be this late before packets are lost */

int avb_receiver_open(struct avb_receiver *r, const char *ifname,
		      unsigned int period, int64_t margin_ns)
{
	memset(r, 0, sizeof *r);
	avb_timeline_init(&r->time, period);
	r->margin_ns = margin_ns;
	return pkt_rx_open(&r->net, ifname, AVB_MAX_STREAMS * 8 * RING_MS);
}

int avb_receiver_add(struct avb_receiver *r, uint64_t id, const uint8_t mac[6],
		     enum aaf_format f, unsigned int channels, unsigned int first)
{
	int err;

	if (r->n == AVB_MAX_STREAMS || !channels || channels > AAF_MAX_CH)
		return -EINVAL;
	err = pkt_rx_join(&r->net, mac, 1);
	if (err)
		return err;
	avb_rx_init(&r->s[r->n], id, f, channels, first);
	r->n++;
	return 0;
}

void avb_receiver_table(struct avb_receiver *r, const struct avb_conf *c, unsigned int n)
{
	for (unsigned int i = 0; i < n; i++) {
		struct avb_rx_stream *s = &r->s[i];
		if (i < r->n && s->id == c[i].id && s->format == c[i].format &&
		    s->channels == c[i].channels && s->first == c[i].first)
			continue;
		avb_rx_init(s, c[i].id, c[i].format, c[i].channels, c[i].first);
	}
	r->n = n;
	r->last = 0;
}

static struct avb_rx_stream *find(struct avb_receiver *r, uint64_t id)
{
	unsigned int i = r->last;

	for (unsigned int k = 0; k < r->n; k++) {
		if (++i >= r->n)                /* usually the one after the last */
			i = 0;
		if (r->s[i].id == id) {
			r->last = i;
			return &r->s[i];
		}
	}
	return NULL;
}

void avb_receiver_block(struct avb_receiver *r, int64_t now_ns, int32_t *out,
			unsigned int stride)
{
	const uint8_t *p;
	size_t len;
	int64_t t;

	avb_timeline_tick(&r->time, now_ns);
	/* the block that is complete by now: it started a block ago */
	t = r->time.t_ns - r->time.period_ns - r->margin_ns;
	/* no more than the ring holds, so a flood can't keep us here */
	for (unsigned int k = 0; k < r->net.slots && (p = pkt_rx_next(&r->net, &len)); k++) {
		if (len >= AAF_HDR) {
			const uint64_t id = aaf_stream_id(p);   /* 0: an unused place */
			struct avb_rx_stream *s = id ? find(r, id) : NULL;
			if (s)
				avb_rx_packet(s, p, len, r->time.frame, t);
			else
				r->unknown++;
		}
		pkt_rx_done(&r->net);
	}
	for (unsigned int i = 0; i < r->n; i++)
		if (r->s[i].id)
			avb_rx_read(&r->s[i], r->time.frame, r->time.period, out, stride);
}

void avb_receiver_close(struct avb_receiver *r)
{
	pkt_rx_close(&r->net);
}

/* ----- send ----- */

int avb_sender_open(struct avb_sender *t, const char *ifname, enum pkt_path path,
		    int prio, int vlan, unsigned int period, int64_t transit_ns)
{
	memset(t, 0, sizeof *t);
	avb_timeline_init(&t->time, period);
	t->transit_ns = transit_ns;
	return pkt_tx_open(&t->net, ifname, path,
			   period / AAF_FRAMES * AVB_MAX_STREAMS, prio, vlan);
}

static void address(struct avb_sender *t)
{
	/* slot = turn * streams + stream, so every slot moves with the count */
	for (unsigned int k = 0; k < avb_sender_turns(t) * t->n; k++)
		pkt_tx_address(&t->net, k, t->s[k % t->n].dst, t->s[k % t->n].bytes);
}

int avb_sender_add(struct avb_sender *t, uint64_t id, const uint8_t dst[6],
		   enum aaf_format f, unsigned int channels, unsigned int first)
{
	if (t->n == AVB_MAX_STREAMS || !channels || channels > AAF_MAX_CH)
		return -EINVAL;
	avb_tx_init(&t->s[t->n], id, dst, f, channels, first);
	t->s[t->n++].transit_ns = t->transit_ns;
	address(t);
	return 0;
}

void avb_sender_table(struct avb_sender *t, const struct avb_conf *c, unsigned int n)
{
	for (unsigned int i = 0; i < n; i++) {
		struct avb_tx_stream *s = &t->s[i];
		const uint8_t seq = i < t->n && s->id == c[i].id ? s->seq : 0;

		avb_tx_init(s, c[i].id, c[i].mac, c[i].format, c[i].channels, c[i].first);
		s->seq = seq;
		s->transit_ns = c[i].transit_ns;
	}
	t->n = n;
	address(t);
}

void avb_sender_build(struct avb_sender *t, int64_t now_ns, const int32_t *in,
		      unsigned int stride)
{
	int64_t ptime;
	unsigned int slot = 0;

	avb_timeline_tick(&t->time, now_ns);
	ptime = t->time.t_ns;
	for (unsigned int k = 0; k < avb_sender_turns(t); k++) {
		for (unsigned int i = 0; i < t->n; i++)
			avb_tx_packet(&t->s[i], pkt_tx_pdu(&t->net, slot++), in, stride,
				      ptime + t->s[i].transit_ns);
		in += AAF_FRAMES * stride;
		ptime += AAF_PDU_NS;
	}
}

int avb_sender_send(struct avb_sender *t, unsigned int turn, unsigned int turns)
{
	return pkt_tx_send(&t->net, turn * t->n, turns * t->n);
}

void avb_sender_close(struct avb_sender *t)
{
	pkt_tx_close(&t->net);
}
