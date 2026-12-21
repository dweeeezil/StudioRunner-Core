#!/bin/sh
# The AVB engine over a virtual cable with VLAN 2, each case in a private
# network of its own: no root needed, the machine's own isn't touched.
#   sh test_avb_net.sh            (Linux, gcc; run in this folder)
if [ "$1" = inside ]; then
	shift
	ip link add vt0 type veth peer name vt1 || exit 1
	for i in 0 1; do
		ip link add link vt$i name vt$i.2 type vlan id 2 egress-qos-map 3:3
		ip link set vt$i up; ip link set vt$i.2 up
	done
	exec ./test_avb_net "$@"
fi
gcc -g -O2 -Wall -Wextra -fsanitize=address,undefined -o test_avb_net \
	test_avb_net.c avb_engine.c avb_stream.c aaf.c pkt_io.c || exit 1
pids=
for c in "vt0.2 vt1.2 vlan 1" "vt0.2 vt1.2 vlan 8" "vt0.2 vt1.2 vlan 16" "vt0 vt1.2 direct 8"; do
	# shellcheck disable=SC2086
	unshare -Urn sh "$0" inside $c &
	pids="$pids $!"
done
rc=0
for p in $pids; do wait "$p" || rc=1; done
exit $rc
