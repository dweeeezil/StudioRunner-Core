// SPDX-License-Identifier: MIT
/*
 * test_avb_net.c: the engine's two halves over a virtual cable, 8 + 8
 * streams, every sample checked. The time is made up (2 ms per block), so a
 * busy machine can't fail it. test_avb_net.sh makes the cable and runs this.
 *   test_avb_net FROM TO vlan|direct [streams]
 */
#include "avb_engine.h"

#include <stdio.h>
#include <stdlib.h>

#define P  96
#define CH 128

static int32_t val(int64_t frame, unsigned int ch)      /* never 0 */
{
	return (int32_t)(((uint32_t)(frame * 131 + ch) * 2654435761u | 0x100u)) >> 8;
}

int main(int argc, char **argv)
{
	static struct avb_sender tx;
	static struct avb_receiver rx;
	static int32_t in[P * CH], out[P * CH];
	const int direct = argc > 3 && !strcmp(argv[3], "direct");
	const unsigned int n = argc > 4 ? atoi(argv[4]) : 8;
	int64_t now = 0xFFE00000LL, frame = 0, wrong = 0, silent = 0, good = 0;
	int err, blocks = 3000;

	if (argc < 4)
		return 2;
	/* presented 2.3125 ms after the block (111 frames): not a whole block, so
	 * packets straddle blocks */
	err = avb_sender_open(&tx, argv[1], direct ? PKT_DIRECT : PKT_VLAN, 3, 2, P, 2312500);
	if (!err)
		err = avb_receiver_open(&rx, argv[2], P, 125000);
	for (unsigned int i = 0; i < n && !err; i++) {
		uint8_t mac[6] = { 0x91, 0xE0, 0xF0, 0, 0xFE, i };
		enum aaf_format f = i & 1 ? AAF_INT24 : AAF_INT32;
		err = avb_sender_add(&tx, 0x1000 + i, mac, f, 8, i * 8);
		if (!err)       /* received in another order than sent */
			err = avb_receiver_add(&rx, 0x1000 + (i * 3 + 1) % n,
				(uint8_t[6]){ 0x91, 0xE0, 0xF0, 0, 0xFE, (i * 3 + 1) % n },
				(i * 3 + 1) % n & 1 ? AAF_INT24 : AAF_INT32, 8, i * 8);
	}
	if (err) {
		fprintf(stderr, "set-up: %s\n", strerror(-err));
		return 1;
	}
	for (unsigned int k = 0; k < 16 * n; k++) {     /* each slot's address */
		const uint8_t want[6] = { 0x91, 0xE0, 0xF0, 0, 0xFE, k % n };
		if (memcmp(tx.net.to[k].sll_addr, want, 6) ||
		    (direct && memcmp(pkt_tx_pdu(&tx.net, k) - 18, want, 6))) {
			printf("FAIL: slot %u's address\n", k);
			return 1;
		}
	}
	/* A frame captured in the block that ends at T is presented at
	 * T + 111 frames + its place; it comes out in the block that started at
	 * T' - 2 ms - 125 us (6 frames): 111 + 6 = 117 frames + 1 block later. */
	const int64_t delay = 111 + 6 + P;

	for (int b = 0; b < blocks; b++, frame += P, now += 2000000) {
		int64_t late = rand() % 100000;
		for (int i = 0; i < P * CH; i++)
			in[i] = val(frame + i / CH, i % CH);
		avb_sender_build(&tx, now + late, in, CH);
		if (avb_sender_send(&tx, 0, avb_sender_turns(&tx)) != (int)(16 * n))
			printf("block %d: not all taken (%s)\n", b, strerror(tx.net.err));
		memset(out, 0x55, sizeof out);
		avb_receiver_block(&rx, now + late, out, CH);
		for (unsigned int s = 0; s < n; s++)
			for (int f = 0; f < P; f++)
				for (int c = 0; c < 8; c++) {
					int32_t v = out[f * CH + s * 8 + c];
					int64_t src = frame + f - delay;
					if (v == 0 && src < 0)
						silent++;
					else if (src >= 0 && v == val(src, (s * 3 + 1) % n * 8 + c))
						good++;
					else if (wrong++ < 5)
						printf("block %d stream %u frame %d ch %d: %#x, "
						       "expected %#x\n", b, s, f, c, v,
						       val(src, (s * 3 + 1) % n * 8 + c));
				}
		for (unsigned int i = n * 8; i < CH; i++)
			if (out[i] != 0x55555555)
				wrong++;
	}
	long bad = tx.net.refused + pkt_rx_dropped(&rx.net) + rx.unknown;
	for (unsigned int i = 0; i < n; i++) {
		struct avb_rx_stream *s = &rx.s[i];
		bad += s->lost + s->late + s->early + s->bad_format + s->resyncs + s->stops;
		bad += s->packets != blocks * 16;
	}
	printf("%s: %s, %u streams, %lld samples right, %lld wrong, %lld of start-up "
	       "silence, %ld faults counted\n", wrong || bad ? "FAIL" : "PASS", argv[3], n,
	       (long long)good, (long long)wrong, (long long)silent, bad);
	avb_receiver_close(&rx);
	avb_sender_close(&tx);
	return wrong || bad;
}
