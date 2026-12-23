#!/usr/bin/env python3
"""
devd_pool: the port pool and who has which ports (D1, discovery proposal
sec. 13.1 and 13.4). Used by fpgamixer-devd.

The pool is a table of segments: a run of ports that one kind of bridge
serves. A port is an I/O port as the patch numbers it (patch entry, from 1);
the same numbers are used for inputs and outputs, and each direction is
given out on its own.

    TODAY   the tc1 bitstream's three links, fixed by the FPGA (each link is
            opened by one program): ports 1-4 the USB host link (one
            interface at a time), 5-12 the computer, 13-20 the network.
            (Before D3; the tests that use it still do.)
    D3      one segment of 192 ports each way, for every kind of device.

The rules (sec. 13.4, PQ1 and PQ2 decided 2026-12-21):

 1. First come, first served.
 2. A device gets a contiguous block of its channel count, each way, in a
    segment that takes its kind; both directions in the same segment.
 3. Sticky: its last block again if that is free. A missing device's block
    is held for it until a newcomer needs the room; the newcomer then takes
    it, and the missing device gets another block on its return.
 4. A device that doesn't fit gets the channels that fit, in order (PQ1);
    with no room at all, none (it is listed, "no room").
 5. A device short of ports grows when room is freed only if it isn't in
    use: none of its channels routed, or it has no ports yet (PQ2).
 6. A device's block never changes otherwise: moving it would restart its
    bridge, a dropout on audio that may be playing.
"""

from dataclasses import dataclass, field

KINDS = ("usbHost", "usbDevice", "avb")


@dataclass(frozen=True)
class Segment:
    name: str
    kinds: tuple                 # the device kinds it takes
    first: int                   # its first port
    count: int                   # ports each way
    max_devices: int = None      # None: any number
    link: str = ""               # the link card that carries it (TODAY's); "" in D3

    def ports(self):
        return range(self.first, self.first + self.count)


TODAY = (Segment("usbhost", ("usbHost",), 1, 4, 1, "hw:FPGAmixerLink3"),
         Segment("computer", ("usbDevice",), 5, 8, 1, "hw:FPGAmixerLink"),
         Segment("network", ("avb",), 13, 8, 1, "hw:FPGAmixerLink2"))

D3 = (Segment("pool", KINDS, 1, 192),)


@dataclass
class Block:
    """Ports start .. start + n - 1 of one direction; n 0: none."""
    start: int = 0
    n: int = 0

    def ports(self):
        return range(self.start, self.start + self.n)

    def as_list(self):
        return [self.start, self.n]


@dataclass
class Allocation:
    """One present device's ports."""
    id: str
    kind: str
    want_in: int
    want_out: int
    segment: str = None          # None: no room
    inp: Block = field(default_factory=Block)
    out: Block = field(default_factory=Block)

    @property
    def short(self):
        return self.inp.n < self.want_in or self.out.n < self.want_out

    @property
    def total(self):
        return self.inp.n + self.out.n

    def port(self, direction, channel):
        """The port of channel (from 0) of 'in' or 'out'; None if it has none."""
        b = self.inp if direction == "in" else self.out
        return b.start + channel if channel < b.n else None


def _runs(free):
    """Sorted free ports -> [(start, length)] of consecutive runs."""
    runs = []
    for p in free:
        if runs and runs[-1][0] + runs[-1][1] == p:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((p, 1))
    return runs


def _place(seg, want, taken, held, mine):
    """One direction's block in seg: want ports, avoiding taken (present
    devices'), preferring not to take held ones (missing devices'), its own
    last block (mine, a start) first."""
    if want <= 0:
        return Block()
    ports = list(seg.ports())
    free = [p for p in ports if p not in taken]
    if mine is not None and all(p in free for p in range(mine, mine + want)):
        return Block(mine, want)
    for avoid in (held, set()):
        for start, n in _runs([p for p in free if p not in avoid]):
            if n >= want:
                return Block(start, want)
    runs = _runs(free)
    if not runs:
        return Block()
    start, n = max(runs, key=lambda r: (r[1], -r[0]))
    return Block(start, n)             # n < want: no run of want was free


class Pool:
    """Who has which ports. memory: {id: {"segment": name, "in": [start, n],
    "out": [start, n]}}, each device's last blocks, kept across restarts by
    devd (a direction is absent when the device had none, or lost it)."""

    def __init__(self, segments, memory=None):
        self.segments = tuple(segments)
        names = {s.name for s in self.segments}
        # a block in a segment this table hasn't (TODAY's, after D3) is gone
        self.memory = {k: dict(v) for k, v in (memory or {}).items()
                       if "segment" not in v or v["segment"] in names}
        self.present = {}        # id -> Allocation, in arrival order

    def segment(self, name):
        return next((s for s in self.segments if s.name == name), None)

    def _taken(self, seg, direction, but=None):
        out = set()
        for a in self.present.values():
            if a.segment == seg.name and a.id != but:
                out.update((a.inp if direction == "in" else a.out).ports())
        return out

    def _held(self, seg, direction, but):
        out = set()
        for i, m in self.memory.items():
            if i != but and i not in self.present and m.get("segment") == seg.name and direction in m:
                start, n = m[direction]
                out.update(range(start, start + n))
        return out

    def _candidates(self, kind, but=None):
        segs = [s for s in self.segments if kind in s.kinds]
        last = self.memory.get(but, {}).get("segment")
        segs.sort(key=lambda s: s.name != last)
        return [s for s in segs
                if s.max_devices is None
                or sum(1 for a in self.present.values() if a.segment == s.name and a.id != but) < s.max_devices]

    def _allocate(self, a):
        """a's best allocation now, leaving every other present device as it is."""
        best = Allocation(a.id, a.kind, a.want_in, a.want_out)
        mem = self.memory.get(a.id, {})
        for seg in self._candidates(a.kind, a.id):
            same = mem.get("segment") == seg.name
            got = Allocation(a.id, a.kind, a.want_in, a.want_out, seg.name)
            for direction, want in (("in", a.want_in), ("out", a.want_out)):
                mine = mem[direction][0] if same and direction in mem else None
                b = _place(seg, want, self._taken(seg, direction, a.id), self._held(seg, direction, a.id), mine)
                setattr(got, "inp" if direction == "in" else "out", b)
            if best.segment is None or got.total > best.total:
                best = got
            if not best.short:
                break
        return best

    def _apply(self, a):
        """Make a present; take its ports from missing devices' holds."""
        self.present[a.id] = a
        if a.segment is None or a.total == 0:
            return
        m = {"segment": a.segment}
        for direction, b in (("in", a.inp), ("out", a.out)):
            if b.n:
                m[direction] = b.as_list()
                for i, other in self.memory.items():
                    if i == a.id or other.get("segment") != a.segment or direction not in other:
                        continue
                    s, n = other[direction]
                    if set(range(s, s + n)) & set(b.ports()):
                        del other[direction]
        self.memory[a.id] = m

    def arrive(self, id, kind, want_in, want_out):
        """A device appears: its allocation (unchanged if it is present)."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if id in self.present:
            return self.present[id]
        a = self._allocate(Allocation(id, kind, max(0, want_in), max(0, want_out)))
        self._apply(a)
        return a

    def leave(self, id):
        """A device goes away: its ports are free, and held for it (rule 3)."""
        self.present.pop(id, None)

    def forget(self, id):
        """Drop a missing device's hold. A present device can't be forgotten."""
        if id in self.present:
            raise ValueError(f"{id} is connected")
        self.memory.pop(id, None)

    def grow(self, in_use=lambda id: False):
        """Room may have been freed: give short devices more, in arrival
        order, unless in use (rule 5). -> the ids whose allocation changed."""
        changed = []
        for a in list(self.present.values()):
            if not a.short or (a.total and in_use(a.id)):
                continue
            b = self._allocate(a)          # counts a's own ports as free
            if b.total > a.total:
                self._apply(b)             # the same key: the arrival order stays
                changed.append(a.id)
        return changed

    def state(self):
        """The memory, for devd to keep (JSON)."""
        return {k: dict(v) for k, v in self.memory.items()}
