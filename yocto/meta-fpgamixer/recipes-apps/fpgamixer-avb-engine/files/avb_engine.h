// SPDX-License-Identifier: MIT
/*
 * avb_engine.h: the AVB engine's two halves, receive and send, one block (a
 * few ms of audio) at a time (docs/avb_engine_proposal_2026-12-21.md sec. 2).
 * Each half is used by one thread; they share nothing.
 *
 * The caller owns the audio side (link #2 today, the port pool after D3) and
 * its interrupt: once per block it reads the network's time and calls the
 * half with the block's audio, int32_t holding 24 bits, interleaved.
 */
#ifndef AVB_ENGINE_H
#define AVB_ENGINE_H

#include "avb_stream.h"
#include "pkt_io.h"

#define AVB_MAX_STREAMS 16

/* One stream of the table the engine is given. id 0: an unused place. */
struct avb_conf {
	uint64_t id;
	uint8_t mac[6];                 /* destination address */
	enum aaf_format format;
	unsigned int channels, first;
	int64_t transit_ns;             /* sent ones: see avb_sender_open */
};

struct avb_receiver {
	struct avb_timeline time;
	struct pkt_rx net;
	unsigned int n;                 /* streams */
	unsigned int last;              /* the last packet's: a hint for the next */
	int64_t margin_ns;
	long unknown;                   /* packets of streams we don't take */
	struct avb_rx_stream s[AVB_MAX_STREAMS];
};

/*
 * margin_ns: how long after its presentation time audio may still arrive (the
 * kernel's delay, our wake-up). A sample leaves here between margin and
 * margin + 1 block after its presentation time.
 */
int avb_receiver_open(struct avb_receiver *r, const char *ifname,
		      unsigned int period, int64_t margin_ns);
int avb_receiver_add(struct avb_receiver *r, uint64_t id, const uint8_t mac[6],
		     enum aaf_format f, unsigned int channels, unsigned int first);
/*
 * The whole table, streams at their places; joining and leaving the addresses
 * is the caller's (pkt_rx_join). A stream whose entry didn't change isn't
 * touched. Between two blocks, by the thread that calls them.
 */
void avb_receiver_table(struct avb_receiver *r, const struct avb_conf *c, unsigned int n);
/* One block: takes in what arrived, writes the streams' channels of `out`. */
void avb_receiver_block(struct avb_receiver *r, int64_t now_ns, int32_t *out,
			unsigned int stride);
void avb_receiver_close(struct avb_receiver *r);

struct avb_sender {
	struct avb_timeline time;
	struct pkt_tx net;
	unsigned int n;                 /* streams */
	int64_t transit_ns;
	struct avb_tx_stream s[AVB_MAX_STREAMS];
};

/* transit_ns: the presentation time of a packet's audio, counted from its
 * turn on the wire (class A: 2 ms, plus our own delay). */
int avb_sender_open(struct avb_sender *t, const char *ifname, enum pkt_path path,
		    int prio, int vlan, unsigned int period, int64_t transit_ns);
/* All streams are added before the first block. */
int avb_sender_add(struct avb_sender *t, uint64_t id, const uint8_t dst[6],
		   enum aaf_format f, unsigned int channels, unsigned int first);
/* The whole table, as for the receiver. A stream that keeps its ID keeps
 * counting its packets, whatever else changes. */
void avb_sender_table(struct avb_sender *t, const struct avb_conf *c, unsigned int n);
/* One block: the packets are built, one per stream per 125 us turn, in the
 * order they should leave. */
void avb_sender_build(struct avb_sender *t, int64_t now_ns, const int32_t *in,
		      unsigned int stride);
static inline unsigned int avb_sender_turns(const struct avb_sender *t)
{
	return t->time.period / AAF_FRAMES;
}
/* ... and sent: `turns` turns from `turn` on. Returns the packets taken. */
int avb_sender_send(struct avb_sender *t, unsigned int turn, unsigned int turns);
void avb_sender_close(struct avb_sender *t);

#endif
