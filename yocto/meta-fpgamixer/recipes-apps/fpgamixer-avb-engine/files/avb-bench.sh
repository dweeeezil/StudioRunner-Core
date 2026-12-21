#!/bin/sh
# Steps E2 and E2b (docs/avb_engine_proposal_2026-12-21.md): measures the AVB
# engine on the board. AVB audio stops meanwhile and comes back at the end,
# also after Ctrl-C. fpgamixer-avb-bench has to be in the same folder.
#   sudo sh avb-bench.sh            today's bridge, sending, receiving: ~75 s
#   sudo sh avb-bench.sh receive    many packets from the network: ~60 s;
#                                   started by tools/avb_load.py on the PC
B="$(dirname "$0")/fpgamixer-avb-bench"
NET=end0
VLAN=end0.2
# what carries the audio on this image: the engine, or the bridge before it
UNIT=fpgamixer-avb-engine.service
systemctl is-active -q $UNIT || UNIT=fpgamixer-avb-bridge.service
CONF=/etc/alsa/conf.d/50-fpgamixer-avb.conf

[ "$(id -u)" = 0 ] || { echo "needs root: sudo sh $0"; exit 1; }
chmod +x "$B" || exit 1

# the kernel's shaper as it is now: "cbs 200: parent 100:2 hicredit H ..."
cbs="$(tc qdisc show dev $NET | grep '^qdisc cbs')"
word() { echo "$cbs" | awk -v k="$1" '{for (i = 1; i < NF; i++) if ($i == k) print $(i + 1)}'; }
at="$(word parent)"
[ -n "$at" ] || { echo "no shaper on $NET: is fpgamixer-avb-net running?"; exit 1; }

# "48000 frames/s" from the bridge's last log line on audio from the network
arriving() {
	journalctl -b -u $UNIT -n 60 --no-pager -o cat | sed -n 's/^A net->core: \([0-9]* frames.s\).*/\1/p' | tail -1
}
before="$(arriving)"
if [ "$1" = receive ] && [ "${before%% *}" -lt 40000 ] 2>/dev/null; then
	echo "The Mac's audio isn't arriving ($before), so this can't be measured."
	echo "Reconnect the board on the Mac, play for 20 s, and start again. Nothing was changed."
	exit 1
fi

sys=/sys/class/net/$NET
defer="$(cat $sys/napi_defer_hard_irqs)"
flush="$(cat $sys/gro_flush_timeout)"

restore() {
	trap - EXIT INT TERM
	echo "$defer" >$sys/napi_defer_hard_irqs
	echo "$flush" >$sys/gro_flush_timeout
	"$B" off $NET
	tc qdisc change dev $NET parent "$at" cbs idleslope "$(word idleslope)" \
		sendslope "$(word sendslope)" hicredit "$(word hicredit)" \
		locredit "$(word locredit)" offload "$(word offload)"
	ip link del avbt0 2>/dev/null
	systemctl start $UNIT
	echo
	echo "Bridge started again; waiting 25 s to see whether audio is back ..."
	sleep 25
	after="$(arriving)"
	echo "AVB audio from the network: before the test ${before:-unknown}, now ${after:-unknown}"
	[ "${before%% *}" = "${after%% *}" ] ||
		echo "!! NOT AS BEFORE. Reconnect the board on the Mac, or restart the board."
	echo "Put back: bridge $(systemctl is-active $UNIT);" \
		"$(tc qdisc show dev $NET | grep '^qdisc cbs' | sed 's/.*idleslope/idleslope/')"
	exit
}
trap restore EXIT INT TERM

# the stream the bridge listens to: addr and streamid of pcm.avb_rx
rx="$(awk '/^pcm\.avb_rx/ {on = 1} on && $1 == "addr" {a = $2} on && $1 == "streamid" {s = $2}
	/^}/ {on = 0} END {gsub(/"/, "", a); gsub(/"/, "", s); print s, a}' $CONF)"

if [ "$1" = receive ]; then
	systemctl stop $UNIT
	sleep 1
	# shellcheck disable=SC2086
	"$B" receive $NET $VLAN "$at" $rx
	"$B" wire $NET $VLAN "$at" exact
	echo
	echo "gPTP meanwhile (one line per 16 s; the test is the last few):"
	journalctl -b -u fpgamixer-ptp4l -n 9 --no-pager -o cat
	exit
fi

echo "Board $(cat /etc/hostname), $(uname -r), $(date -u +%H:%M:%S)"
with="$("$B" busy 5 | tail -1)"
systemctl stop $UNIT
sleep 1
without="$("$B" busy 5 | tail -1)"
echo "$with $without" | awk '{printf "Everything running: %.1f %% of one core. Without the AVB bridge: %.1f. Today'"'"'s bridge: %.1f\n", $1, $2, $1 - $2}'

"$B" stages
"$B" tx $NET $VLAN "$at" 1
"$B" wire $NET $VLAN "$at"

ip link add avbt0 type veth peer name avbt1 &&
for i in 0 1; do
	ip link add link avbt$i name avbt$i.2 type vlan id 2 egress-qos-map 3:3
	ip link set avbt$i up
	ip link set avbt$i.2 up
done
"$B" rx avbt0.2 avbt1.2 1
