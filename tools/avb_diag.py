#!/usr/bin/env python3
"""
avb_diag: why is there no AVB audio? Read-only; ~15 s; on the board, as root:

    sudo python3 avb_diag.py

Prints when audio stopped and what happened around it (the bridge's and the
entity's logs, in seconds since boot), which stream the board listens for, what
really arrives on the network port, and what the switch says about the streams.
Changes nothing: it listens promiscuously for a second, then to MSRP.
"""
import re
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, "/usr/lib/fpgamixer")

NET = "end0"
SOL_PACKET, ADD_MEMBERSHIP, MR_PROMISC, OUTGOING = 263, 1, 1, 4
AVTP, MSRP = 0x22F0, 0x22EA
RATE = re.compile(r"\[ *([\d.]+)\].*?: ([AB]) \S+: (\d+) frames/s.*?xruns (\d+(?:/\d+)?)")


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.rstrip()


def rate_changes(log):
    """The bridge's 10 s lines, only where a direction starts, stops or is
    broken; its other lines as they are."""
    state, out = {}, []
    for line in log.splitlines():
        m = RATE.search(line)
        if not m:
            out.append(line)
            continue
        t, d, fps, xruns = m.groups()
        now = "runs" if abs(int(fps) - 48000) < 100 else "SILENT" if fps == "0" else "BROKEN"
        if state.get(d) != now:
            state[d] = now
            out.append(f"[{t}] {d} ({'network to board' if d == 'A' else 'board to network'}) "
                       f"{now}: {fps} frames/s, xruns {xruns}")
    return out


def key(frame):
    """(destination, what) of a frame."""
    dst = frame[0:6].hex(":")
    etype, off = struct.unpack_from(">H", frame, 12)[0], 14
    if etype == 0x8100:
        etype, off = struct.unpack_from(">H", frame, 16)[0], 18
    if etype != AVTP:
        return None
    if frame[off] == 0x02:
        return dst, "AAF stream " + frame[off + 4:off + 12].hex(":")
    return None


def arriving(seconds=1.0):
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
    s.bind((NET, 0))
    s.setsockopt(SOL_PACKET, ADD_MEMBERSHIP,
                 struct.pack("iHH8s", socket.if_nametoindex(NET), MR_PROMISC, 0, b""))
    s.settimeout(0.2)
    seen, end = {}, time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            data, addr = s.recvfrom(2048)
        except socket.timeout:
            continue
        k = key(data)
        if k:
            k = ("sent    " if addr[2] == OUTGOING else "ARRIVING",) + k
            seen[k] = seen.get(k, 0) + 1
    s.close()
    return seen


def name(t, value, event, four):
    """An MSRP attribute in words (802.1Q clause 35)."""
    ev = ("New", "JoinIn", "In", "JoinMt", "Mt", "Leave")[event] if event is not None else ""
    kind = {1: "talker advertise", 2: "talker FAILED", 3: "listener", 4: "domain"}.get(t, t)
    if t == 4:
        return f"{kind} {value.hex()} {ev}"
    text = f"{kind} {value[:8].hex(':')} {ev}"
    if t == 2 and len(value) >= 34:
        text += f" code {value[33]} at bridge {value[25:33].hex(':')}"
    if t == 3 and four is not None:
        text += " " + ("ignore", "ASKING FAILED", "ready", "READY FAILED")[four]
    return text


def declarations(seconds=12.0):
    import msrp
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(MSRP))
    s.bind((NET, MSRP))
    s.setsockopt(SOL_PACKET, ADD_MEMBERSHIP,
                 struct.pack("iHH8s", socket.if_nametoindex(NET), 0, 6, bytes(msrp.MSRP_MAC)))
    s.settimeout(0.5)
    seen, end = {}, time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            data, addr = s.recvfrom(2048)
        except socket.timeout:
            continue
        who = "board " if addr[2] == OUTGOING else "switch"
        try:
            for t, _lva, value, event, four in msrp.decode(data[14:]):
                seen[f"{who} {name(t, value, event, four)}"] = True
        except Exception as e:                      # noqa: BLE001
            seen[f"{who} undecodable: {e!r}"] = True
    s.close()
    return sorted(seen)


def main():
    print(f"up {open('/proc/uptime').read().split()[0]} s")
    print("\n== bridge or engine, since boot: starts, stops and changes")
    log = sh("journalctl -b -u fpgamixer-avb-bridge -u fpgamixer-avb-engine "
             "-o short-monotonic --no-pager")
    print("\n".join(l[:200] for l in rate_changes(log)[-60:]))
    print("\n== entity, last 40 lines")
    print(sh("journalctl -b -u fpgamixer-avb-entity -o short-monotonic --no-pager -n 40"))
    print("\n== what the board listens for")
    print(sh("cat /run/fpgamixer/avb-streams 2>/dev/null; "
             "cat /run/fpgamixer/avb-stream.json; echo; cat /run/fpgamixer/avb-bridge.env; "
             "sed -n '/pcm.avb_rx/,/^}/p' /etc/alsa/conf.d/50-fpgamixer-avb.conf | "
             "grep -E 'addr|streamid'; ip maddr show dev end0.2 | grep -i 91:e0; "
             f"tc qdisc show dev {NET} | grep cbs; "
             f"grep . /sys/class/net/{NET}/napi_defer_hard_irqs /sys/class/net/{NET}/gro_flush_timeout"))
    print("\n== streams on the network port, packets in 1 s (8000 = healthy)")
    for k, n in sorted(arriving().items()):
        print(f"{n:6} {' '.join(k)}")
    print("\n== reservations (MSRP), 12 s", flush=True)
    print("\n".join(declarations()))


if __name__ == "__main__":
    main()
