// SPDX-License-Identifier: MIT
/* table.c: see table.h. */
#include "table.h"

#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>

static int bad(char *err, size_t n, int line, const char *fmt, ...)
{
	va_list ap;
	int k = snprintf(err, n, "line %d: ", line);

	va_start(ap, fmt);
	if (k > 0 && (size_t)k < n)
		vsnprintf(err + k, n - k, fmt, ap);
	va_end(ap);
	return -1;
}

static int bytes(const char *s, unsigned int n, uint8_t *out)   /* "91:E0:.." */
{
	for (unsigned int i = 0; i < n; i++, s += 3) {
		char d[3] = { s[0], s[0] ? s[1] : 0, 0 }, *end;
		out[i] = strtoul(d, &end, 16);
		if (end != d + 2 || d[0] == '-' || d[0] == '+' || d[0] == ' ')
			return -1;
		if (i == n - 1)
			return s[2] ? -1 : 0;
		if (s[2] != ':')
			return -1;
	}
	return -1;
}

static int stream_id(const char *s, uint64_t *id)       /* MAC, then ":0000" */
{
	uint8_t b[8];
	char mac[18];

	if (strlen(s) != 22 || s[17] != ':')
		return -1;
	memcpy(mac, s, 17);
	mac[17] = 0;
	const char low[6] = { s[18], s[19], ':', s[20], s[21], 0 };
	if (bytes(mac, 6, b) || bytes(low, 2, b + 6))
		return -1;
	*id = 0;
	for (int i = 0; i < 8; i++)
		*id = *id << 8 | b[i];
	return *id ? 0 : -1;
}

static int stream(struct table *t, int is_tx, char *rest, unsigned int link_ch,
		  char *err, size_t en, int line)
{
	unsigned int place, ch, first, transit = 0;
	char id[32], mac[32], fmt[16];
	int used = 0;
	struct avb_conf *all = is_tx ? t->tx : t->rx, *c;
	unsigned int *n = is_tx ? &t->tx_n : &t->rx_n;

	if (sscanf(rest, "%u %31s %31s %15s %u %u%n", &place, id, mac, fmt, &ch, &first,
		   &used) != 6 || !used)
		return bad(err, en, line, "not a stream");
	rest += used;
	if (place >= AVB_MAX_STREAMS)
		return bad(err, en, line, "place %u: there are %d", place, AVB_MAX_STREAMS);
	c = &all[place];
	if (c->id)
		return bad(err, en, line, "place %u is taken", place);
	if (stream_id(id, &c->id))
		return bad(err, en, line, "stream ID %s", id);
	if (bytes(mac, 6, c->mac))
		return bad(err, en, line, "address %s", mac);
	if (!strcmp(fmt, "S24_3BE"))
		c->format = AAF_INT24;
	else if (!strcmp(fmt, "S32_BE"))
		c->format = AAF_INT32;
	else
		return bad(err, en, line, "format %s", fmt);
	if (!ch || ch > AAF_MAX_CH || first >= link_ch || ch > link_ch - first)
		return bad(err, en, line, "channels %u from %u: the link has %u", ch, first, link_ch);
	c->channels = ch;
	c->first = first;
	for (unsigned int i = 0; i < AVB_MAX_STREAMS; i++) {
		if (&all[i] == c || !all[i].id)
			continue;
		if (all[i].id == c->id)
			return bad(err, en, line, "stream %s twice", id);
		if (!is_tx && first < all[i].first + all[i].channels && all[i].first < first + ch)
			return bad(err, en, line, "channels used twice");
	}
	if (is_tx) {
		if (sscanf(rest, "%u", &transit) != 1 || !transit || transit > 1000000)
			return bad(err, en, line, "no transit time");
		c->transit_ns = transit * 1000LL;
	} else {
		snprintf(t->rx_name[place], TABLE_NAME, "%s", *rest ? rest + 1 : "");
	}
	if (place + 1 > *n)
		*n = place + 1;
	return 0;
}

int table_parse(struct table *t, const char *text, unsigned int channels,
		char *err, size_t en)
{
	char line[256], how[16];
	int no = 0, audio = 0, net = 0;

	memset(t, 0, sizeof *t);
	while (*text) {
		size_t len = strcspn(text, "\n");
		no++;
		if (len >= sizeof line)
			return bad(err, en, no, "too long");
		memcpy(line, text, len);
		line[len] = 0;
		text += len + (text[len] == '\n');
		if (!*line || *line == '#')
			continue;
		if (!strcmp(line, "end")) {
			if (!audio || !net)
				return bad(err, en, no, "no audio or net line before the end");
			for (unsigned int i = 0; i < t->tx_n; i++)
				if (!t->tx[i].id)
					return bad(err, en, no, "sent stream %u is missing", i);
			return 0;
		}
		if (!strncmp(line, "audio ", 6)) {
			if (sscanf(line + 6, "%u %u %u %u", &t->period, &t->periods,
				   &t->queue, &t->margin_us) != 4)
				return bad(err, en, no, "audio: four numbers");
			if (!t->period || t->period % AAF_FRAMES || t->period > AVB_RING_FRAMES / 4 ||
			    t->periods < 2 || t->periods > 64 || t->queue < 2 ||
			    t->queue >= t->periods || t->margin_us > 10000)
				return bad(err, en, no, "audio: out of range");
			audio = 1;
		} else if (!strncmp(line, "net ", 4)) {
			if (sscanf(line + 4, "%15s %15s %d %d %15s", t->parent, t->vlan_if,
				   &t->vlan, &t->prio, how) != 5 ||
			    t->vlan < 1 || t->vlan > 4094 || t->prio < 1 || t->prio > 7 ||
			    (strcmp(how, "hardware") && strcmp(how, "software")))
				return bad(err, en, no, "net");
			t->hardware = !strcmp(how, "hardware");
			net = 1;
		} else if (!strncmp(line, "rx ", 3) || !strncmp(line, "tx ", 3)) {
			if (stream(t, *line == 't', line + 3, channels, err, en, no))
				return -1;
		} else {
			return bad(err, en, no, "unknown: %.40s", line);
		}
	}
	return bad(err, en, no, "no end line");
}

int table_read(struct table *t, const char *path, unsigned int channels,
	       char *err, size_t en)
{
	char text[8192];
	FILE *f = fopen(path, "r");
	size_t n;

	if (!f) {
		snprintf(err, en, "%s", strerror(errno));
		return -1;
	}
	n = fread(text, 1, sizeof text - 1, f);
	fclose(f);
	text[n] = 0;
	if (n == sizeof text - 1) {
		snprintf(err, en, "too long");
		return -1;
	}
	return table_parse(t, text, channels, err, en);
}

int table_same_setup(const struct table *a, const struct table *b)
{
	return a->period == b->period && a->periods == b->periods && a->queue == b->queue &&
	       a->margin_us == b->margin_us && !strcmp(a->parent, b->parent) &&
	       !strcmp(a->vlan_if, b->vlan_if) && a->vlan == b->vlan && a->prio == b->prio &&
	       /* who spaces the packets is settled just before the first is sent */
	       (a->hardware == b->hardware || !a->tx_n);
}

void table_id(uint64_t id, char out[24])
{
	snprintf(out, 24, "%02X:%02X:%02X:%02X:%02X:%02X:%04X", (unsigned int)(id >> 56) & 255,
		 (unsigned int)(id >> 48) & 255, (unsigned int)(id >> 40) & 255,
		 (unsigned int)(id >> 32) & 255, (unsigned int)(id >> 24) & 255,
		 (unsigned int)(id >> 16) & 255, (unsigned int)id & 0xFFFF);
}
