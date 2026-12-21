// SPDX-License-Identifier: MIT
/* pkt_io.c: see pkt_io.h. */
#define _GNU_SOURCE
#include "pkt_io.h"

#include <arpa/inet.h>
#include <errno.h>
#include <linux/filter.h>
#include <net/if.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#define ETHERTYPE_AVTP 0x22F0
#define ETHERTYPE_VLAN 0x8100
#define TAGGED_HEADER  18
#define BLOCK          32768

/* ----- receive ----- */

int pkt_rx_open(struct pkt_rx *rx, const char *ifname, unsigned int slots)
{
	/* the socket's data starts at the AVTP header: subtype AAF only */
	struct sock_filter aaf_only[] = {
		{ 0x30, 0, 0, 0 },              /* load byte 0 */
		{ 0x15, 0, 1, 0x02 },           /* AAF? */
		{ 0x06, 0, 0, 0xFFFF },         /* keep */
		{ 0x06, 0, 0, 0 },              /* drop */
	};
	struct sock_fprog prog = { 4, aaf_only };
	struct tpacket_req req = { .tp_block_size = BLOCK, .tp_frame_size = PKT_RX_SLOT };
	struct sockaddr_ll addr = { .sll_family = AF_PACKET,
				    .sll_protocol = htons(ETHERTYPE_AVTP) };
	int v = TPACKET_V2, err;

	memset(rx, 0, sizeof *rx);
	req.tp_block_nr = (slots * PKT_RX_SLOT + BLOCK - 1) / BLOCK;
	req.tp_frame_nr = req.tp_block_nr * (BLOCK / PKT_RX_SLOT);
	rx->slots = req.tp_frame_nr;
	rx->map = MAP_FAILED;
	/* protocol 0: nothing arrives until the filter and ring are in place */
	rx->fd = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
	if (rx->fd < 0)
		return -errno;
	rx->ifindex = addr.sll_ifindex = if_nametoindex(ifname);
	if (!addr.sll_ifindex ||
	    setsockopt(rx->fd, SOL_SOCKET, SO_ATTACH_FILTER, &prog, sizeof prog) ||
	    setsockopt(rx->fd, SOL_PACKET, PACKET_VERSION, &v, sizeof v) ||
	    setsockopt(rx->fd, SOL_PACKET, PACKET_RX_RING, &req, sizeof req))
		goto fail;
	rx->map = mmap(NULL, (size_t)rx->slots * PKT_RX_SLOT, PROT_READ | PROT_WRITE,
		       MAP_SHARED | MAP_POPULATE, rx->fd, 0);
	if (rx->map == MAP_FAILED ||
	    bind(rx->fd, (struct sockaddr *)&addr, sizeof addr))
		goto fail;
	return 0;
fail:
	err = errno ? errno : EINVAL;
	pkt_rx_close(rx);
	return -err;
}

int pkt_rx_join(struct pkt_rx *rx, const uint8_t mac[6], int join)
{
	struct packet_mreq m = { .mr_ifindex = rx->ifindex,
				 .mr_type = PACKET_MR_MULTICAST, .mr_alen = 6 };
	memcpy(m.mr_address, mac, 6);
	return setsockopt(rx->fd, SOL_PACKET, join ? PACKET_ADD_MEMBERSHIP :
			  PACKET_DROP_MEMBERSHIP, &m, sizeof m) ? -errno : 0;
}

long pkt_rx_dropped(struct pkt_rx *rx)
{
	struct tpacket_stats st;                /* reading it clears it */
	socklen_t l = sizeof st;

	if (!getsockopt(rx->fd, SOL_PACKET, PACKET_STATISTICS, &st, &l))
		rx->dropped += st.tp_drops;
	return rx->dropped;
}

void pkt_rx_close(struct pkt_rx *rx)
{
	if (rx->map != MAP_FAILED && rx->map)
		munmap(rx->map, (size_t)rx->slots * PKT_RX_SLOT);
	if (rx->fd >= 0)
		close(rx->fd);
	rx->map = NULL;
	rx->fd = -1;
}

/* ----- send ----- */

int pkt_tx_open(struct pkt_tx *tx, const char *ifname, enum pkt_path path,
		unsigned int slots, int prio, int vlan)
{
	struct ifreq ifr = { 0 };
	int one = 1, buf = 4 << 20, err;
	unsigned int idx;

	memset(tx, 0, sizeof *tx);
	tx->path = path;
	tx->slots = slots;
	tx->tci = prio << 13 | vlan;
	/* protocol 0: sends only */
	tx->fd = socket(AF_PACKET, (path == PKT_VLAN ? SOCK_DGRAM : SOCK_RAW) | SOCK_CLOEXEC, 0);
	if (tx->fd < 0)
		return -errno;
	idx = if_nametoindex(ifname);
	strncpy(ifr.ifr_name, ifname, IFNAMSIZ - 1);
	if (!idx || ioctl(tx->fd, SIOCGIFHWADDR, &ifr) ||
	    setsockopt(tx->fd, SOL_SOCKET, SO_PRIORITY, &prio, sizeof prio) ||
	    (path == PKT_DIRECT &&
	     setsockopt(tx->fd, SOL_PACKET, PACKET_QDISC_BYPASS, &one, sizeof one)))
		goto fail;
	/* packets waiting for the shaper count as unsent: room for all of them,
	 * so a send never blocks */
	if (setsockopt(tx->fd, SOL_SOCKET, SO_SNDBUFFORCE, &buf, sizeof buf))
		setsockopt(tx->fd, SOL_SOCKET, SO_SNDBUF, &buf, sizeof buf);
	memcpy(tx->src, ifr.ifr_hwaddr.sa_data, 6);
	tx->buf = calloc(slots, PKT_TX_SLOT);
	tx->msg = calloc(slots, sizeof *tx->msg);
	tx->iov = calloc(slots, sizeof *tx->iov);
	tx->to = calloc(slots, sizeof *tx->to);
	if (!tx->buf || !tx->msg || !tx->iov || !tx->to) {
		errno = ENOMEM;
		goto fail;
	}
	for (unsigned int i = 0; i < slots; i++) {
		tx->to[i].sll_family = AF_PACKET;
		tx->to[i].sll_protocol = htons(path == PKT_VLAN ? ETHERTYPE_AVTP : ETHERTYPE_VLAN);
		tx->to[i].sll_ifindex = idx;
		tx->to[i].sll_halen = 6;
		tx->msg[i].msg_hdr.msg_name = &tx->to[i];
		tx->msg[i].msg_hdr.msg_namelen = sizeof tx->to[i];
		tx->msg[i].msg_hdr.msg_iov = &tx->iov[i];
		tx->msg[i].msg_hdr.msg_iovlen = 1;
	}
	return 0;
fail:
	err = errno ? errno : EINVAL;
	pkt_tx_close(tx);
	return -err;
}

void pkt_tx_close(struct pkt_tx *tx)
{
	if (tx->fd >= 0)
		close(tx->fd);
	tx->fd = -1;
	free(tx->buf); free(tx->msg); free(tx->iov); free(tx->to);
	tx->buf = NULL; tx->msg = NULL; tx->iov = NULL; tx->to = NULL;
}

void pkt_tx_address(struct pkt_tx *tx, unsigned int slot, const uint8_t dst[6],
		    size_t pdu_len)
{
	uint8_t *p = pkt_tx_pdu(tx, slot);

	memcpy(tx->to[slot].sll_addr, dst, 6);
	if (tx->path == PKT_DIRECT) {
		const uint8_t tag[6] = { ETHERTYPE_VLAN >> 8, ETHERTYPE_VLAN & 0xFF,
					 tx->tci >> 8, tx->tci & 0xFF,
					 ETHERTYPE_AVTP >> 8, ETHERTYPE_AVTP & 0xFF };
		p -= TAGGED_HEADER;
		memcpy(p, dst, 6);
		memcpy(p + 6, tx->src, 6);
		memcpy(p + 12, tag, 6);
		pdu_len += TAGGED_HEADER;
	}
	tx->iov[slot].iov_base = p;
	tx->iov[slot].iov_len = pdu_len;
}

int pkt_tx_send(struct pkt_tx *tx, unsigned int first, unsigned int n)
{
	unsigned int done = 0, taken = 0;

	while (done < n) {
		int r = sendmmsg(tx->fd, tx->msg + first + done, n - done, MSG_DONTWAIT);
		if (r > 0) {
			done += r;
			taken += r;
		} else if (r < 0 && errno == EINTR) {
			continue;
		} else {                        /* this one was refused: on to the next */
			tx->err = errno;
			tx->refused++;
			done++;
		}
	}
	return taken;
}
