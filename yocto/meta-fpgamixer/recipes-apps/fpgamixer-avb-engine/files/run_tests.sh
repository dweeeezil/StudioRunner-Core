#!/bin/sh
# All of the AVB engine's tests, side by side: ~15 s. Linux, gcc, no root.
#   sh run_tests.sh ALSA_HEADERS      (the folder that holds alsa/asoundlib.h)
cd "$(dirname "$0")" || exit 1
CC="gcc -g -O2 -Wall -Wextra -fsanitize=address,undefined"
out=$(mktemp -d)
unit() { name=$1; shift; { $CC -o "$out/$name" "$@" && "$out/$name"; } >"$out/$name.log" 2>&1 || touch "$out/bad"; }
unit test_avb test_avb.c avb_engine.c avb_stream.c aaf.c pkt_io.c &
unit test_table test_table.c table.c &
unit test_link -I"$1" test_link.c link_alsa.c &
BC=../../fpgamixer-bridge-core
unit test_link_pool -I$BC test_link_pool.c link_pool.c $BC/pcmpool.c $BC/pcmpool_sim.c -lpthread &
{ sh test_avb_net.sh >"$out/net.log" 2>&1 || touch "$out/bad"; } &
wait
python3 test_engine.py >"$out/engine.log" 2>&1 || touch "$out/bad"
POOL=1 python3 test_engine.py >"$out/engine_pool.log" 2>&1 || touch "$out/bad"
tail -n 60 "$out"/*.log
[ ! -e "$out/bad" ]; rc=$?
rm -rf "$out"
[ $rc = 0 ] && echo "ALL PASS" || echo "SOMETHING FAILED"
exit $rc
