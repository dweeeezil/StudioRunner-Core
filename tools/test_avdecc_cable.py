#!/usr/bin/env python3
"""
The board's AVDECC controller over a real virtual cable (D2 stage 1,
discovery proposal sec. 14.6): raw sockets as avb_entityd opens them (the
same filter and multicast membership), in a private network of its own
(`unshare -Urn`: no root, the machine's own network isn't touched).

    vc0   the board: its entity + the controller, through avb_entityd.Host
    vc1   a remote entity (our own code, another model)

What the made-up network of test_avdecc_controller can't show: that the
board's socket never gets the board's own frames (one bound to an ethertype
isn't shown what its host sends; entityd also drops PACKET_OUTGOING), so the
loopback is what reaches the board's own entity, and that entityd's filter
passes what the controller needs. Linux only, with `unshare` and `ip`; skipped elsewhere.

    python3 -m unittest -v test_avdecc_cable          (from tools/)
"""

import json
import os
import select
import shutil
import struct
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REMOTE = 0x02000000000000C1


def inside():
    """The two ends, in the private network. Prints one JSON line."""
    sys.path.insert(0, HERE)
    import avb_entityd as E
    import avdecc_controller as C
    import avdecc_model as M
    import avdecc_pdu as P
    from avdecc_entity import Entity

    def mac_of(ifname):
        """SIOCGIFHWADDR: /sys/class/net shows the namespace it was mounted in."""
        import fcntl
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            r = fcntl.ioctl(s.fileno(), 0x8927, struct.pack("256s", ifname.encode()))
        return r[18:24]

    out = {}
    bmac, rmac = mac_of("vc0"), mac_of("vc1")
    bid = int.from_bytes(bmac[:3] + b"\xff\xfe" + bmac[3:], "big")
    bs = E.open_socket("vc0", P.AVTP_ETHERTYPE, [P.ADP_ACMP_MAC], bpf=E.AVTP_CONTROL_ONLY)
    rs = E.open_socket("vc1", P.AVTP_ETHERTYPE, [P.ADP_ACMP_MAC], bpf=E.AVTP_CONTROL_ONLY)
    quiet = lambda s: None                                     # noqa: E731

    host = E.Host(bmac, lambda dst, pdu: bs.send(P.eth_frame(dst, bmac, pdu)), log=quiet)
    bound = []
    host.entity = Entity(M.Model(bid, bid | 1, bmac, entity_name="Board"),
                         tx_stream_id=int.from_bytes(bmac, "big") << 16,
                         tx_dest_mac=bytes.fromhex("91e0f000fe01"), vlan_id=2,
                         send=host.entity_send, on_listener=bound.append, log=quiet)
    ctl = host.controller = C.Controller(bid, send=host.controller_send, log=quiet)
    rbound = []
    remote = Entity(M.Model(REMOTE, REMOTE | 1, rmac, entity_name="Cable remote"),
                    tx_stream_id=int.from_bytes(rmac, "big") << 16,
                    tx_dest_mac=bytes.fromhex("91e0f000fe02"), vlan_id=2,
                    send=lambda dst, pdu: rs.send(P.eth_frame(dst, rmac, pdu)),
                    on_listener=rbound.append, log=quiet)

    def pump(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            r, _, _ = select.select([bs, rs], [], [], 0.02)
            now = time.monotonic()
            for s in r:
                while True:
                    try:
                        data, addr = s.recvfrom(2048)
                    except BlockingIOError:
                        break
                    if addr[2] == E.PACKET_OUTGOING:
                        continue
                    if s is bs and data[6:12] == bmac:
                        out["own_heard"] = out.get("own_heard", 0) + 1
                    (host.receive if s is bs else remote.handle)(data[6:12], data[14:], now)
            host.tick(now)
            remote.tick(now)

    now = time.monotonic()
    host.entity.start(now)
    remote.start(now)
    pump(1.5)
    rep = ctl.report()
    out["names"] = [d["name"] for d in rep["devices"]]
    out["board_read"] = ctl.board() is not None
    res = []
    out["connect_out"] = ctl.connect(C.device_id(REMOTE), "out", 0, time.monotonic(), done=res.append)
    pump(2.0)
    out["connect_out_done"] = res[:]
    out["board_bound_to"] = f"{bound[-1]['talker']:016x}" if bound and bound[-1] else None
    res.clear()
    out["connect_in"] = ctl.connect(C.device_id(REMOTE), "in", 0, time.monotonic(), done=res.append)
    pump(2.0)
    out["connect_in_done"] = res[:]
    out["remote_bound_to"] = f"{rbound[-1]['talker']:016x}" if rbound and rbound[-1] else None
    out["board_id"] = f"{bid:016x}"
    rep = ctl.report()
    out["sink"] = rep["board"]["sink"]
    out["streams"] = [(s["direction"], s["connected"]) for s in rep["devices"][0]["streams"]] \
        if rep["devices"] else []
    print(json.dumps(out))


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("unshare")
                     and shutil.which("ip"), "Linux with unshare and ip")
class Cable(unittest.TestCase):
    def test_two_entities_over_a_virtual_cable(self):
        script = ("ip link add vc0 type veth peer name vc1 && ip link set vc0 up && "
                  "ip link set vc1 up && sleep 0.5 && "
                  f"exec {sys.executable} {os.path.abspath(__file__)} inside")
        p = subprocess.run(["unshare", "-Urn", "sh", "-c", script], capture_output=True,
                           text=True, timeout=60)
        if p.returncode != 0 and "Operation not permitted" in p.stderr:
            self.skipTest("no user namespaces here")
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertEqual(r["names"], ["Cable remote"])
        self.assertTrue(r["board_read"])                  # through the loopback, not the wire
        self.assertEqual(r.get("own_heard", 0), 0)       # the board never hears itself
        self.assertEqual((r["connect_out"], r["connect_out_done"]), (None, [None]))
        self.assertEqual(r["board_bound_to"], f"{REMOTE:016x}")
        self.assertEqual((r["connect_in"], r["connect_in_done"]), (None, [None]))
        self.assertEqual(r["remote_bound_to"], r["board_id"])
        self.assertEqual(r["sink"]["talker"], f"{REMOTE:016x}")
        self.assertEqual(sorted(r["streams"]), [["in", "board"], ["out", "board"]])


if __name__ == "__main__":
    if sys.argv[1:] == ["inside"]:
        inside()
    else:
        unittest.main()
