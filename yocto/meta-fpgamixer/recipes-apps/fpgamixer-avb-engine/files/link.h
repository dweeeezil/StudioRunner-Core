// SPDX-License-Identifier: MIT
/*
 * link.h: the engine's audio side: blocks of audio to and from the core, at
 * the core's pace. link_pool.c is the port pool (D3, the image's);
 * link_alsa.c an FPGA link card (before D3); the tests have a made-up one
 * (link_sim.c).
 *
 * Samples are int32_t holding 24 bits, interleaved. Each direction is used by
 * one thread. A direction that breaks is restarted here and counted.
 */
#ifndef LINK_H
#define LINK_H

#include <stdint.h>

struct link;

/* Opened and running, or NULL (the reason is on stderr). queue: the blocks
 * waiting towards the core right after a write. */
struct link *link_open(const char *dev, int to_core, unsigned int channels,
		       unsigned int period, unsigned int periods, unsigned int queue);
void link_close(struct link *l);

/* All return 1; 0 after a restart, or when nothing happened for half a
 * second (time was lost: re-read the clock); -1 when it can't go on. */
int link_wait(struct link *l);                          /* to the core: wants a block */
int link_write(struct link *l, const int32_t *block);
int link_read(struct link *l, int32_t *block);          /* waits for one */

struct link_counts { long blocks, xruns, stalls; };
const struct link_counts *link_counts(const struct link *l);

#endif
