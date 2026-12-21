// SPDX-License-Identifier: MIT
/* test_table.c: the engine's table file (table.h). */
#include "table.h"

#include <stdio.h>
#include <stdlib.h>

static int checks, fails;
#define CHECK(x) do { checks++; if (!(x)) { fails++; \
	printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #x); } } while (0)

#define HEAD "# a comment\n\naudio 96 4 2 500\nnet end0 end0.2 2 3 hardware\n"
#define RX0  "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:a1 S32_BE 8 0 a name, with spaces\n"
#define TX0  "tx 0 00:18:3E:05:06:48:0001 91:E0:F0:00:FE:00 S24_3BE 8 0 1151\n"

static struct table t;
static char err[160];

static int parse(const char *s) { *err = 0; return table_parse(&t, s, 8, err, sizeof err); }

int main(void)
{
	char id[24];

	CHECK(!parse(HEAD RX0 TX0 "end\n"));
	CHECK(t.period == 96 && t.periods == 4 && t.queue == 2 && t.margin_us == 500);
	CHECK(!strcmp(t.parent, "end0") && !strcmp(t.vlan_if, "end0.2"));
	CHECK(t.vlan == 2 && t.prio == 3 && t.hardware);
	CHECK(t.rx_n == 1 && t.rx[0].id == 0x0023A40D54940000ULL && t.rx[0].format == AAF_INT32);
	CHECK(!memcmp(t.rx[0].mac, "\x91\xE0\xF0\x00\x30\xA1", 6));
	CHECK(t.rx[0].channels == 8 && t.rx[0].first == 0);
	CHECK(!strcmp(t.rx_name[0], "a name, with spaces"));
	CHECK(t.tx_n == 1 && t.tx[0].id == 0x00183E0506480001ULL && t.tx[0].format == AAF_INT24);
	CHECK(t.tx[0].transit_ns == 1151000);
	table_id(t.tx[0].id, id);
	CHECK(!strcmp(id, "00:18:3E:05:06:48:0001"));
	CHECK(!parse(HEAD "end\n") && !t.rx_n && !t.tx_n);
	/* places may be left out on the way in, not on the way out */
	CHECK(!parse(HEAD "rx 3 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 2 6\nend\n"));
	CHECK(t.rx_n == 4 && !t.rx[0].id && t.rx[3].id && !*t.rx_name[3]);
	CHECK(!parse(HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 4 0\n"
		     "rx 1 00:23:A4:0D:54:94:0001 91:E0:F0:00:30:A2 S32_BE 4 4\nend\n"));

	static const char *const wrong[] = {
		"", "end\n", HEAD, HEAD RX0, "audio 96 4 2 500\nend\n",
		"net end0 end0.2 2 3 hardware\nend\n", HEAD "nonsense\nend\n",
		HEAD RX0 RX0 "end\n",
		HEAD RX0 "rx 1 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 0 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 4 0\n"
		     "rx 1 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 4 4\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 4 0\n"
		     "rx 1 00:23:A4:0D:54:94:0001 91:E0:F0:00:30:A1 S32_BE 4 3\nend\n",
		HEAD "rx 16 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94 91:E0:F0:00:30:A1 S32_BE 8 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:00G0 91:E0:F0:00:30:A1 S32_BE 8 0\nend\n",
		HEAD "rx 0 00:00:00:00:00:00:0000 91:E0:F0:00:30:A1 S32_BE 8 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30 S32_BE 8 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S16_BE 8 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 9 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 0 0\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 1\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8\nend\n",
		HEAD "rx 0 00:23:A4:0D:54:94:0000 91:E0:F0:00:30:A1 S32_BE 8 -1\nend\n",
		HEAD "tx 0 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0\nend\n",
		HEAD "tx 0 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0 0\nend\n",
		HEAD "tx 1 00:18:3E:05:06:48:0000 91:E0:F0:00:FE:00 S32_BE 8 0 5\nend\n",
		"audio 95 4 2 500\nnet a b 2 3 hardware\nend\n",
		"audio 96 4 4 500\nnet a b 2 3 hardware\nend\n",
		"audio 96 4 1 500\nnet a b 2 3 hardware\nend\n",
		"audio 516 4 2 500\nnet a b 2 3 hardware\nend\n",
		"audio 96 4 2 500\nnet a b 2 3 magic\nend\n",
		"audio 96 4 2 500\nnet a b 0 3 hardware\nend\n",
		"audio 96 4 2 500\nnet a b 2 8 hardware\nend\n",
	};
	for (size_t i = 0; i < sizeof wrong / sizeof *wrong; i++) {
		int r = parse(wrong[i]);
		CHECK(r == -1 && *err);
		if (r != -1)
			printf("  accepted: %s\n", wrong[i]);
	}
	/* any beginning of a good file is refused, but the whole and the last
	 * newline: it can't be used half-written */
	const char *good = HEAD RX0 TX0 "end\n";
	for (size_t n = 0; n < strlen(good) - 1; n++) {
		char *part = strndup(good, n);
		CHECK(parse(part) == -1);
		free(part);
	}

	struct table a, b;
	CHECK(!parse(HEAD RX0 "end\n"));
	a = b = t;
	CHECK(table_same_setup(&a, &b));
	b.rx_n = 0;
	CHECK(table_same_setup(&a, &b));
	b.hardware = 0;                         /* nothing sent yet: allowed */
	CHECK(table_same_setup(&a, &b));
	a.tx_n = 1;
	CHECK(!table_same_setup(&a, &b));
	b = a; b.period = 48;    CHECK(!table_same_setup(&a, &b));
	b = a; b.periods = 5;    CHECK(!table_same_setup(&a, &b));
	b = a; b.queue = 3;      CHECK(!table_same_setup(&a, &b));
	b = a; b.margin_us = 1;  CHECK(!table_same_setup(&a, &b));
	b = a; b.vlan = 3;       CHECK(!table_same_setup(&a, &b));
	b = a; b.prio = 2;       CHECK(!table_same_setup(&a, &b));
	b = a; b.parent[0] = 'x';  CHECK(!table_same_setup(&a, &b));
	b = a; b.vlan_if[0] = 'x'; CHECK(!table_same_setup(&a, &b));
	CHECK(table_read(&t, "/nonexistent", 8, err, sizeof err) == -1 && *err);

	printf("%s: %d checks, %d failed\n", fails ? "FAIL" : "PASS", checks, fails);
	return fails != 0;
}
