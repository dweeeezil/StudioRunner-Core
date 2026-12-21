// SPDX-License-Identifier: MIT
/*
 * table.h: the file that tells fpgamixer-avb-engine what to do
 * (/run/fpgamixer/avb-streams, written by avb_net.py). The engine looks at it
 * ten times a second and changes only what differs, so nobody has to signal
 * or restart it.
 *
 *   audio 96 4 2 500           frames per block, blocks per buffer, blocks
 *                              queued towards the core (2 or more: one plays
 *                              while the next is made), margin for late
 *                              packets (us)
 *   net end0 end0.2 2 3 hardware
 *                              interface, its stream VLAN's interface, VLAN,
 *                              priority; who spaces the packets: hardware, or
 *                              software (the kernel's queueing)
 *   rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 0 some name
 *                              place, stream ID, address, format, channels,
 *                              its first channel on the link; the rest of the
 *                              line names it in the log
 *   tx 0 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0 1151
 *                              the same; presented this many us after it is
 *                              sent. No tx line: nothing is sent
 *   end                        the file is complete
 */
#ifndef TABLE_H
#define TABLE_H

#include "avb_engine.h"

#define TABLE_NAME 48

struct table {
	unsigned int period, periods, queue, margin_us;
	char parent[16], vlan_if[16];
	int vlan, prio, hardware;
	unsigned int rx_n, tx_n;        /* places in use, up to the highest */
	struct avb_conf rx[AVB_MAX_STREAMS], tx[AVB_MAX_STREAMS];
	char rx_name[AVB_MAX_STREAMS][TABLE_NAME];
};

/* `channels`: the link's. 0, or -1 with the reason in err. */
int table_parse(struct table *t, const char *text, unsigned int channels,
		char *err, size_t err_size);
int table_read(struct table *t, const char *path, unsigned int channels,
	       char *err, size_t err_size);

/* The audio and net lines are the same: the engine can go on with `b`. */
int table_same_setup(const struct table *a, const struct table *b);

/* "00:23:A4:0D:54:94:0000" */
void table_id(uint64_t id, char out[24]);

#endif
