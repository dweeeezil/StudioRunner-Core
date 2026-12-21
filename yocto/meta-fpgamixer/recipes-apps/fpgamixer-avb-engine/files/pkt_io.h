// SPDX-License-Identifier: MIT
/*
 * pkt_io.h: AVTP packets in and out of a network interface in batches
 * (docs/avb_engine_proposal_2026-12-21.md sec. 2). Linux AF_PACKET; needs
 * CAP_NET_RAW.
 *
 * Receive: a memory area shared with the kernel (TPACKET_V2). The kernel
 * fills it as packets arrive; nobody is woken and no system call is made: the
 * caller looks once per block.
 *
 * Send: one sendmmsg for many packets, either
 *   PKT_VLAN    through the VLAN interface and the kernel's queueing (tc), or
 *   PKT_DIRECT  straight to the network driver, the VLAN tag written by us:
 *               for a shaper in the hardware.
 */
#ifndef PKT_IO_H
#define PKT_IO_H

#include <stddef.h>
#include <stdint.h>
#include <sys/socket.h>
#include <linux/if_packet.h>

struct pkt_rx {
	int fd, ifindex;
	uint8_t *map;
	unsigned int slots, next;
	long dropped;           /* the ring was full; see pkt_rx_dropped */
};

/* All of these return 0 (or a count), or -errno. */
int pkt_rx_open(struct pkt_rx *rx, const char *ifname, unsigned int slots);
int pkt_rx_join(struct pkt_rx *rx, const uint8_t mac[6], int join);
long pkt_rx_dropped(struct pkt_rx *rx);
void pkt_rx_close(struct pkt_rx *rx);

#define PKT_RX_SLOT 512

/* The next AVTP packet, or NULL. Valid until pkt_rx_done. */
static inline const uint8_t *pkt_rx_next(struct pkt_rx *rx, size_t *len)
{
	struct tpacket2_hdr *h = (void *)(rx->map + (size_t)rx->next * PKT_RX_SLOT);

	if (!(__atomic_load_n(&h->tp_status, __ATOMIC_ACQUIRE) & TP_STATUS_USER))
		return NULL;
	*len = h->tp_snaplen;
	return (const uint8_t *)h + h->tp_net;
}

static inline void pkt_rx_done(struct pkt_rx *rx)
{
	struct tpacket2_hdr *h = (void *)(rx->map + (size_t)rx->next * PKT_RX_SLOT);

	__atomic_store_n(&h->tp_status, TP_STATUS_KERNEL, __ATOMIC_RELEASE);
	if (++rx->next == rx->slots)
		rx->next = 0;
}

enum pkt_path { PKT_VLAN, PKT_DIRECT };

struct pkt_tx {
	int fd;
	enum pkt_path path;
	unsigned int slots;
	uint8_t *buf;
	struct mmsghdr *msg;
	struct iovec *iov;
	struct sockaddr_ll *to;
	uint8_t src[6];
	uint16_t tci;
	long refused;           /* packets the kernel didn't take */
	int err;                /* and the last reason */
};

#define PKT_TX_SLOT 256
#define PKT_TX_PDU  24          /* the packet's place in its slot: 8-byte aligned */

/* ifname: the VLAN interface (PKT_VLAN) or its parent (PKT_DIRECT, which uses
 * vlan). prio: the socket priority, and the tag's PCP. */
int pkt_tx_open(struct pkt_tx *tx, const char *ifname, enum pkt_path path,
		unsigned int slots, int prio, int vlan);
void pkt_tx_close(struct pkt_tx *tx);

static inline uint8_t *pkt_tx_pdu(struct pkt_tx *tx, unsigned int slot)
{
	return tx->buf + (size_t)slot * PKT_TX_SLOT + PKT_TX_PDU;
}

/* Where a slot's packets go and how long they are: once per stream set-up. */
void pkt_tx_address(struct pkt_tx *tx, unsigned int slot, const uint8_t dst[6],
		    size_t pdu_len);

/* Slots first .. first + n - 1, in order. Returns how many were taken. */
int pkt_tx_send(struct pkt_tx *tx, unsigned int first, unsigned int n);

#endif
