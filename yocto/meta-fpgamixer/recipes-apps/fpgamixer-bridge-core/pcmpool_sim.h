// SPDX-License-Identifier: MIT
/* pcmpool_sim: the simulated port pool, for the tests (see pcmpool_sim.c). */
#ifndef PCMPOOL_SIM_H
#define PCMPOOL_SIM_H

#include <stdint.h>

struct pool_sim_loop { unsigned int from, to, n; };   /* out[to + c] = in[from + c] */
struct pool_sim_gen  { unsigned int first, n; };       /* out[first + c] = the pattern */
struct pool_sim_counts { long good, silent, wrong, jumps, gaps; };

struct pool_sim_opts {
	unsigned int ports, ring_log2;     /* 0: 192, 10 */
	double ppm;                        /* the simulated PL's clock error */
	int64_t start;                     /* the frame counter's first value */
	int start_mono;                    /* instead: the machine's clock x 48 kHz when it starts */
	const struct pool_sim_loop *loops;
	unsigned int n_loops;
	const struct pool_sim_gen *gens;
	unsigned int n_gens;
	struct pool_sim_gen check;         /* n 0: none */
	const char *report;                /* NULL: none */
	struct pool_sim_counts *counts;    /* the checker's, at the end (NULL: none) */
};

/* Creates PATH and plays the PL over it until *stop. 0, or -1. */
int pool_sim_run(const char *path, const struct pool_sim_opts *o, volatile int *stop);
/* A port range outside the pool: 1. */
int pool_sim_bad(const struct pool_sim_opts *o);
/* The pattern of frame f, channel c (never 0). */
int32_t pool_sim_sample(int64_t f, unsigned int c);

#endif
