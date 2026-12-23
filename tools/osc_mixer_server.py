#!/usr/bin/env python3
"""
Reference / simulator server for the FPGA mixer's OSC control protocol.

The goal: from a controller's perspective (your Swift app, or the
osc_mixer_test.py suite), this should look and behave exactly like the real
mixer will — same TCP set/get/echo semantics, same UDP write-only path, same
multi-controller broadcast sync, and the same save-on-change/restore-on-boot
persistence described in your other project docs. Point your control
software at this instead of hardware and develop against it.

The OSC codec and the TCP framers are osc_codec.py, shared with every other
tool in tools/, so they all speak identically.

DESIGN DECISIONS (the standard doc leaves these open; documenting the calls
made here so you can compare against the real firmware once it exists):

  - get replies: sent as a '.../set/...' message (mirrors the echo format,
    since 'set' is described as the one sync vehicle every controller
    already parses), to the requesting TCP client ONLY — not broadcast,
    since nothing changed.
  - set broadcast: every successful set — from ANY TCP client, or from
    UDP — is broadcast to ALL connected TCP clients, including whichever
    one sent it. That single broadcast IS the echo/confirmation; there's no
    separate "echo the sender, sync everyone else" split.
  - Address root (standard: "Mixer name and the /mixer/ alias"): the server
    answers to its current name AND to the reserved alias 'mixer', on TCP
    and UDP; any other root is logged and ignored. Everything it sends is
    under its current name. A mixer never named is called 'mixer'.
  - deviceName: the address root genuinely changes. The confirmation of an
    accepted rename is broadcast under the OLD name, and every message after
    that uses the NEW one; messages still addressed to the old name are
    ignored (the alias keeps working). Name rules (name_problem): letters,
    digits, '-', '_', '.', 1-63 bytes, not 'mixer'. A refused rename (or a
    non-string value) is answered to the sender only with the name that
    stands, then /<name>/error (D38); over UDP it's only logged. A stored
    name that breaks the rules (older state files) loads as it is.
  - TCP framing (--tcp-framing, one per port, rules in osc_codec.py):
      * len32 (default): OSC 1.0 stream framing, a 4-byte big-endian size
        before each packet; packets may be bundles, whose messages are
        handled in order. A packet that doesn't decode (truncated, bad type
        tag) is dropped on its own and the stream stays in step. An
        impossible size (> 4 MB) loses the stream position, so the
        connection is closed.
      * none: the older unframed stream, messages back to back. A message
        left truncated mid-argument (as osc_mixer_test.py's
        truncated_argument_then_recovery test does) corrupts the parse of
        whatever arrives after it; there is deliberately no timeout-based
        reset. A malformed message (bad type tag, bad address) clears the
        buffer, since more bytes can never fix it.
    Every reply, echo and broadcast is framed the same way.
  - UDP: one packet per datagram (a message or a bundle), never framed.
  - Only what the mixer has is accepted (controller decision C2). The
    parameter model (mixer_params.Model, built from each backend's
    describe() plus SYSTEM_SETTINGS) decides; a set or get of anything else
    -- unknown zone, index out of range, module not implemented there,
    unknown setting -- is refused with an error reply. Values for such paths
    already in an old state file stay in the file, untouched and unreachable.
  - Error reply (amendment G): /<name>/error <path> <reason>, to the TCP
    requester only, for every refused request: unknown path, a set without
    a value, a value of the wrong kind, a read-only setting, an enum value
    outside its options, an invalid deviceName. path is the request's tail,
    normalised (no trailing slash; canonical index once it resolves).
    Requests over UDP are never answered; refusals are logged.
  - Values (mixer_params.ModuleSpec.apply, D37): numbers are clamped to the
    module's range, bools snapped, ints rounded, non-finite numbers remapped
    first (NaN, -inf -> -99.9; +inf -> +99.9); the echo carries the applied
    value, rounded to float32. Clamping is not an error.
  - Levels (Phase 5; the bus layer since Phase 12): the signal flow is
    inputChannel -> inputMatrix -> busChannel -> busMatrix -> outputChannel.
    '/<root>/set/inputMatrix/<in>_<bus>/level <dB>' sets the gain from
    input <in> to bus <bus>; busMatrix/<bus>_<out> from bus to output;
    inputChannel/<n>/level (and busChannel, outputChannel) a channel's
    level. One 'level' module everywhere (level_module): -90 dB (off, hard
    zero) to the gain ceiling read from the windows (+6.02 dB for Q2.16),
    default off. The rules are the same with or without --hw, so the
    simulator behaves like the board. At startup every parameter without a
    stored level gets the reset state the bitstream has: matrices 0 dB on
    the diagonal and off elsewhere (bus k -> output k, so a state file from
    before Phase 12, whose inputMatrix was input -> output, sounds the same:
    decision L3), channel levels 0 dB; stored levels outside the range are
    brought inside it. With --hw every bank is written to the PL on startup
    (restored state included), then each set is applied as it arrives. On a
    bitstream without the bus-layer windows only inputMatrix is served, as
    input -> output (build_backends).
  - Zones and backends: each OSC zone is served by one backend (a Backend
    subclass), listed in BACKENDS; one backend drives one register window
    (mixer_hw.WINDOWS) and describes its own zone. A new core block = a new
    window in mixer_hw + a new Backend + one BACKENDS entry; its description
    comes with it.
  - system: deviceName (string) and sampleRate (enum 48000, read-only).
  - Config (amendment B, F1): '/<root>/get/system/config' is answered, to
    the requester only, with '/<name>/set/system/config "<json>"' built by
    mixer_params.Model.config from the backends' own descriptions:
    schemaVersion 1, deviceName, firmware (firmware_version: VERSION from
    the image, else git, else 'dev'), sampleRate, zones, modules, system,
    and values (sparse: non-defaults, plus system/deviceName).
  - Discovery (amendment E, F5): --advertise dnssd publishes
    _studiorunner._tcp (instance = the mixer name; TXT name, v=1, framing)
    through systemd-resolved (osc_discovery.py), at startup and after every
    rename. The board service uses it; the default is none.
  - Ping (amendment H, F7): '/<root>/ping <int>' -> '/<name>/pong <int>',
    same token, to the sender (TCP only; UDP never replies).
  - Metering (standard "Metering", F4; Phase 13): '/<root>/meter/subscribe
    <port> <rateHz> <zoneMask>' over TCP (handle_meter_subscribe validates;
    malformed -> error reply); the subscriptions, the 5 s lease and the UDP
    stream to the TCP peer's address are mixer_meters.MeterHub's. The source
    is the PL's three peak-meter windows with --hw (all or none: none on a
    bitstream from before Phase 13), or with --meter-source synthetic a
    simulated one that follows each channel's level (never with --hw). No
    source: a subscribe is answered with an error reply. Meter sends never
    take the control lock.
  - Snapshots (standard "Snapshots", Phase 14): '/<root>/snapshot/<request>'
    over TCP (handle_snapshot): list, save, load, delete, fetch, apply,
    store. The store and the format are mixer_snapshots.py (files in
    --snapshot-dir, default 'snapshots' next to the state file). A recall
    checks every entry first (fit_snapshot: a refused value refuses the
    whole recall; entries the mixer lacks are skipped), saves the live state
    as 'Before load', pushes each changed zone with one COMMIT
    (Backend.apply_many), stores, broadcasts a set per changed value, then
    snapshot/loaded; all under the ordering lock. save/store/delete are
    confirmed by a broadcast snapshot/list. The config lists
    "capabilities": ["snapshots"].
  - Timecode (standard "Timecode", 2026-11-18): 'system/timecodeSource' picks
    the input endpoint (D1) whose port the PL's LTC decoder listens to; '/<name>/timecode/subscribe
    <port>' starts the UDP stream (mixer_timecode.TimecodeHub). The config
    lists "timecode" in its capabilities. A bitstream without the window has
    none of this.
  - I/O patch (standard "I/O patch", Phase 15; endpoints since D1): 'source'
    on inputChannel and 'destination' on outputChannel, enums 0 = None, else
    an endpoint number: one channel of one device (mixer_devices), labelled
    "Device · channel". Each is served by its own window (PatchPart inside
    the channel's GainBackend), which gets the port the endpoint has now (0,
    silent, while its device is missing or has no room for it).
  - Devices (standard "Devices", D1): the config's 'devices' block, from
    devd's report (mixer_devices.FileDevices; the simulator's made-up
    devices, SimDevices, plugged with '/<name>/sim/plug "<id>"' and unplugged
    with '/<name>/sim/unplug'), read every DEVICE_POLL_S; a change of what
    the config shows sends config/changed. '/<name>/device/alias',
    '/device/label' and '/device/forget' are echoed like a set.
    Nothing is patched until someone patches it (decision CS5: no seeding).
    A destination another output channel holds moves to the new one: one
    COMMIT, echoed requested first, then '<other>/destination 0'; a recall
    resolves its destinations the same way, in index order. Never linked.
  - Channel counts (standard "Channel counts", Phase 15): system/inputCount,
    busCount, outputCount (int 1..the hardware's), only with the patch. The
    model shows the first N / Y / Z channels (apply_topology); hidden
    channels keep their stored values but are silent at the hardware
    (GainBackend.hide: source / destination None, bus level off). A change
    is echoed, then '/<name>/config/changed' goes to every controller.
    Meter blobs carry the counts. --no-patch simulates an older bitstream.
  - Inserts (standard "Inserts", LF8, 2026-10-31; the controller's spec:
    docs/inserts_controller_spec_2026-10-31.md): 'inserts' on the three
    channel zones (a string: the chain, "<type>:<slot> ..."; a set replaces
    the whole chain, a bare type is a new insert, set_inserts), one pool zone
    per processor type ("kind": "pool", PoolBackend; today 'gain' with
    'gain_level', default 0 dB = identity), the config's "inserts" object
    and capability. The logic is mixer_inserts.py (allocation, groups, the
    router's tables, edit plans). Virtual groups link the structure, each
    member its own slots. A free slot's parameters are refused. The
    hardware follows outside the ordering lock (InsertWorker): bit-exact
    front edits, a dip for the others. --no-inserts simulates an older
    bitstream; with --hw the insert router's window decides.
  - Ordering (F3): ClientRegistry.lock is held while a change is applied,
    stored and echoed, while any packet is sent, and while the config
    snapshot is read and sent. Echoes therefore follow the store order, two
    threads never write into one socket, and no broadcast falls between a
    snapshot's read and its send. A controller that stops reading is dropped
    after ClientRegistry.SEND_TIMEOUT (5 s) and its connection closed.

Usage:
    python3 osc_mixer_server.py --tcp-port 8000 --udp-port 8001 --mixer-name mixer
    # older controllers that send unframed TCP:
    python3 osc_mixer_server.py --tcp-port 8000 --udp-port 8001 --tcp-framing none
    # on the board (root), driving the PL matrix; mixer_hw.py must sit
    # next to this script:
    python3 osc_mixer_server.py --tcp-port 8000 --udp-port 8001 --hw

STATE: the parameter tree and its file are mixer_state.py (format,
durability, recovery rules are in its docstring). In short: the file mirrors
the OSC address tree, saves are batched (<= SAVE_DELAY after a change) and
crash-safe (fsync + atomic rename + a .bak), a corrupt file is moved aside
rather than overwritten, and SIGTERM writes anything pending before exiting.
Default file: mixer_state.json in the working directory; the board service
uses /var/lib/fpgamixer/mixer_state.json. --state-file '' disables it.

Every stored path is canonical and every stored value has passed its
module's rules, so it is finite. A set whose path can't fit the tree (only
possible with a hand-edited state file: a value where a branch is) is
refused with an error reply.
--mixer-name is only the default for a state file without a name.
"""

import argparse
import json
import math
import os
import re
import signal
import socket
import sys
import threading
import time

from osc_codec import (FRAMINGS, DEFAULT_FRAMING, OSCMalformed, FramingLost,
                       encode_message, decode_packet, make_framer)


# ---------------------------------------------------------------------------
# Logging + the parameter store (mixer_state.py)
# ---------------------------------------------------------------------------

from mixer_state import MixerState, split_path, is_device_name  # noqa: E402
from mixer_params import SYSTEM_ZONE, Model, ModuleSpec, Param, Refused, ZoneSpec, float32  # noqa: E402
from osc_discovery import DNSSD_FILE, DNSSD_RELOAD, NoAdvertiser, make_advertiser  # noqa: E402
import mixer_meters  # noqa: E402
import mixer_snapshots  # noqa: E402
import mixer_inserts  # noqa: E402
from mixer_inserts import INSERTS_MODULE, InsertRefused  # noqa: E402
import mixer_eq  # noqa: E402
import mixer_dyn  # noqa: E402
import mixer_timecode  # noqa: E402
import mixer_devices  # noqa: E402

DEVICE_NAME_KEY = "system/deviceName"  # as sent; requests may add a trailing slash

VERBOSE = False

_log_lock = threading.Lock()


def log(msg):
    """print() calls from different threads can interleave mid-line; this
    serializes them so the server's log stays readable."""
    with _log_lock:
        print(msg, flush=True)


class ClientRegistry:
    """Connected TCP controller sockets, and the server's ORDERING LOCK.

    Every TCP send goes through here (send() or broadcast()), framed with the
    port's framing (--tcp-framing), and happens while holding self.lock. Every
    change (apply, store, broadcast: apply_set, the rename) and every config
    snapshot (reply_config) also runs under it. So:
      - the echoes of two changes go out in the order the changes were stored,
        never the reverse;
      - two threads never write into one socket at once;
      - no broadcast can fall between reading the state for a snapshot and
        sending it (contract F3: everything after the snapshot is newer).
    The lock is re-entrant, so code holding it can call send/broadcast.

    The price: a controller that stops reading holds everyone up, for at most
    SEND_TIMEOUT; then it is dropped and its connection closed (it reconnects
    and resyncs from a new snapshot)."""

    SEND_TIMEOUT = 5.0

    def __init__(self, framing=DEFAULT_FRAMING):
        self.lock = threading.RLock()
        self.clients = set()
        self.framing = framing
        self.frame = make_framer(framing).frame

    def send(self, sock, packet: bytes):
        """One packet to one controller (get replies, errors, the snapshot).
        A failure drops and closes that controller, then raises."""
        with self.lock:
            try:
                sock.sendall(self.frame(packet))
            except OSError:
                self._drop(sock)
                raise

    def add(self, sock):
        sock.settimeout(self.SEND_TIMEOUT)   # bounds a stalled send (and paces the reader's recv)
        with self.lock:
            self.clients.add(sock)

    def remove(self, sock):
        with self.lock:
            self.clients.discard(sock)

    def _drop(self, sock):
        """Forget a controller whose send failed and close its connection, so
        its reader thread ends instead of serving a client that no longer
        gets broadcasts (a timed-out sendall may have left half a packet)."""
        self.clients.discard(sock)
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def broadcast(self, packet: bytes):
        data = self.frame(packet)
        with self.lock:
            for sock in list(self.clients):
                try:
                    sock.sendall(data)
                except OSError:
                    self._drop(sock)


# ---------------------------------------------------------------------------
# Protocol handling (shared by TCP and UDP paths)
# ---------------------------------------------------------------------------

ALIAS = "mixer"            # the reserved address root every mixer answers to
NAME_MAX_BYTES = 63         # a Bonjour label
_NAME_CHARS = re.compile(r"[A-Za-z0-9._-]+")


def split_after_mixer_name(address, mixer_name):
    """(kind, tail) for '/<root>/<kind>/<tail>' when <root> is the current
    name or the alias; (None, None) for any other root. kind is 'set',
    'get', ...; tail is everything after it (may be empty)."""
    root, sep, rest = address[1:].partition("/") if address.startswith("/") else ("", "", "")
    if not sep or root not in (mixer_name, ALIAS):
        return None, None
    kind, _, tail = rest.partition("/")
    return kind, tail


def name_problem(name):
    """Why `name` can't be the mixer name (standard: "Mixer name and the
    /mixer/ alias"), or None if it can. 'mixer' is the factory name, which a
    mixer may have but can't be renamed to."""
    if not isinstance(name, str):
        return "the name must be a string"
    if not name:
        return "the name can't be empty"
    if len(name.encode("utf-8")) > NAME_MAX_BYTES:
        return f"the name can be at most {NAME_MAX_BYTES} bytes"
    if name == ALIAS:
        return f"'{ALIAS}' is reserved"
    if not _NAME_CHARS.fullmatch(name):
        return "use only letters, digits, '-', '_' and '.'"
    return None


def send_error(reply, state, path, reason, via):
    """Amendment G: tell the requester why its request was refused. reply is
    the requester's send function (TCP), or None (UDP: logged only, since UDP
    never replies)."""
    log(f"    [{via}] refused {path}: {reason}")
    if reply is not None:
        reply(encode_message(f"/{state.mixer_name}/error", [path, reason]))


# ---------------------------------------------------------------------------
# Levels -> matrices and gain stages (hardware, or simulated with the same rules)
# ---------------------------------------------------------------------------

MATRIX_ZONE = "inputMatrix"
BUS_MATRIX_ZONE = "busMatrix"
LEVEL_ZONES = ("inputChannel", "busChannel", "outputChannel")
OFF_DB = -90.0            # mirrors mixer_hw.OFF_DB
SIM_MAX_DB = 20.0 * math.log10(((1 << 17) - 1) / (1 << 16))  # Q2.16 ceiling


def level_module(max_db):
    """The one 'level' module (controller D77): float dB, -90 (off) to the
    hardware ceiling, default off. Every zone describes it through this, so
    matrices and channels can't drift apart (the model refuses a module two
    zones describe differently)."""
    return ModuleSpec("float", unit="dB", min=OFF_DB, max=float32(max_db),
                      default=OFF_DB, group="level", linked=True)


# Virtual groups (standard "Virtual groups", Phase 14): a channel's group
# number, 0 = none. Fixed range rather than the zone's count: module
# metadata is one description for every zone, and a number is only a label.
VGROUP_MAX = 64
VGROUP_MODULE = ModuleSpec("int", min=0, max=VGROUP_MAX, default=0, group="link")

# Channel names (Phase 14): a nickname per channel, stored and synced like
# any parameter; "" = none (the app shows "Input 1" etc.). Never linked.
CHANNEL_NAME_MAX_BYTES = 32
NAME_MODULE = ModuleSpec("string", default="", max_length=CHANNEL_NAME_MAX_BYTES)

# Channel colours (D1, proposal sec. 13.3a, the user 2026-12-21): a colour per
# channel from a fixed, named palette, stored and synced like the name; 0 =
# None (the controller's own look). Names, not RGB: each controller draws them
# in its own shades. Append only, never renumber. Never linked.
CHANNEL_COLORS = ("None", "Red", "Orange", "Yellow", "Green", "Cyan", "Blue", "Purple", "Pink", "White")
COLOR_MODULE = ModuleSpec("enum", options=tuple(float(v) for v in range(len(CHANNEL_COLORS))),
                          option_labels=CHANNEL_COLORS, default=0.0)

# The I/O patch (standard "I/O patch", Phase 15): which I/O port a channel
# uses. One module per side, on its channel zone, served by its own window.
PATCH_MODULES = {"inputChannel": "source", "outputChannel": "destination"}


def patch_module(options):
    """'source' / 'destination': enum 0 = None, else one of `options`
    [(endpoint, label)] (D1: the endpoints of every device seen, grouped by
    device), a label per option (optionLabels); default None, so nothing is
    patched until someone patches it (decision CS5); never linked."""
    return ModuleSpec("enum", options=(0.0,) + tuple(float(n) for n, _l in options),
                      option_labels=("None",) + tuple(l for _n, l in options), default=0.0, group="patch")


def device_port(endpoint):
    """The port endpoint `endpoint` has now (D1), 0 if none."""
    return DEVICES.port(endpoint) if DEVICES is not None else 0


def one_channel_per_port(entries, port):
    """{output channel: endpoint} with every port written once: a later
    channel whose endpoint is on a port an earlier one has is silent. The
    move rule keeps this true when a destination is set; it can stop being
    true only when ports change under the patch (D2: a second AVB listener
    connected to the board's talker, DQ1), and then the lower channel keeps
    the output until the user routes it again."""
    seen, out = set(), {}
    for c in sorted(entries, key=int):
        v = entries[c]
        p = port(v) if v else 0
        if p and p in seen:
            log(f"Output channel {c}: its destination's port {p} is another channel's: silent")
            out[c] = 0.0
            continue
        seen.add(p)
        out[c] = v
    return out


class PatchPart:
    """One patch window (mixer_hw.PatchHW) serving one module of a channel
    zone: 'source' on inputChannel, 'destination' on outputChannel. With hw
    None the same rules run without hardware (simulator). The module's values
    are endpoints; the window gets port(endpoint), the port each has now
    (default: the device table's)."""

    def __init__(self, module, hw, options=(), port=None):
        self.module = module
        self.hw = hw
        self.port = port if port is not None else device_port
        self.set_options(options)
        self.written = {}            # {channel: port} last written (diagnostics, tests)

    def set_options(self, options):
        self.spec = patch_module(options)

    def write(self, entries):
        """{channel: endpoint (float)} -> {channel: endpoint applied}, one
        COMMIT of each endpoint's port now (0: none, silent)."""
        ports = {c: (self.port(v) if v else 0) for c, v in entries.items()}
        if self.hw is not None:
            self.hw.set_entries(ports)
        self.written.update(ports)
        return {c: float(v) for c, v in entries.items()}


# Inserts (LF8, 2026-10-31; docs/inserts_controller_spec_2026-10-31.md): the
# `inserts` module on the three channel zones, a string: the chain in signal
# order, "<type>:<slot> ...". Linked (virtual groups: the structure, each
# member its own slots; mixer_inserts). Never reaches a backend directly:
# set_inserts handles it.
INSERTS_SPEC = ModuleSpec("string", default="", max_length=mixer_inserts.INSERTS_MAX_BYTES,
                          group="inserts", linked=True)
INSERT_K = 8                 # the simulator's K and slots (the hardware: the router's CONFIG)
INSERT_SLOTS = 32
# The fade an edit waits for (the coefficient smoothers, K = 8: tau 5.3 ms,
# within -60 dB after ~37 ms, exact after ~70 ms): a level stage going off
# before a dip, a slot going to identity before a bit-exact front edit.
FADE_S = 0.080


def gain_pool_type(slots, max_db, index=0):
    """The gain pool (the library's template block): one module, gain_level,
    dB, default 0 = identity (unity, bit-exact). Its own name: module
    metadata is global and 'level' defaults to off."""
    level = ModuleSpec("float", unit="dB", min=OFF_DB, max=float32(max_db), default=0.0,
                       group="gain", linked=True)
    return mixer_inserts.PoolType("gain", slots, {"gain_level": level}, {"gain_level": 0.0}, index)


class GainPoolDriver:
    """Writes a gain pool's slots to its window (mixer_hw.GainPoolHW)."""

    def __init__(self, hw):
        self.hw = hw

    def write(self, params, direct=False):
        """{slot: {module: value}} -> {slot: {module: applied}}, one COMMIT
        (a gain glides safely on its own: direct changes nothing)."""
        got = self.hw.set_bank_db({s: m["gain_level"] for s, m in params.items()})
        return {s: {"gain_level": float32(v)} for s, v in got.items()}


def eq_pool_type(slots, index=1):
    """The parametric EQ (docs/eq_proposal_2026-11-17.md): 41 modules per
    slot (mixer_eq), whose defaults are the identity (8 Peaks at 0 dB)."""
    specs = mixer_eq.module_specs(ModuleSpec)
    return mixer_inserts.PoolType("eq", slots, specs,
                                  {name: spec.default_value() for name, spec in specs.items()}, index)


class StagedWriter:
    """The waits of a pool driver whose changes go through steps (the EQ's
    bands through flat, the dynamics' modes through identity; the user,
    2026-11-22, Q-C1: one scheduler for both). A key (an EQ band, a
    dynamics slot) with steps left is busy: it takes no other write until
    its plan is done. After each wait, middle(words, key, step) writes the
    next step; at the last, last(words, key) plans again from the store, so
    a change that arrived meanwhile isn't lost. flush(words) writes them, one
    COMMIT. A scheduler thread (start) runs the waits; tests call run_due."""

    def __init__(self, wait_s, now=None, name="staged"):
        import heapq
        import time as _t
        self._heapq = heapq
        self.now = now or _t.monotonic
        self.wait_s = wait_s
        self.name = name
        self.busy = {}                           # key -> the steps still to write
        self.heap = []
        self.cv = threading.Condition()

    def start(self):
        threading.Thread(target=self._loop, name=self.name, daemon=True).start()

    def schedule(self, key, rest, wait_s=None):
        """key has steps left: the next one after the wait (wait_s, or the
        driver's own)."""
        self.busy[key] = rest
        self._heapq.heappush(self.heap, (self.now() + (self.wait_s if wait_s is None else wait_s), key))

    def run_due(self, now):
        """Every wait that is over: the key's next write, or (its last) a new
        plan from the store's values. Called by the thread; tests call it."""
        words = {}
        with self.cv:
            while self.heap and self.heap[0][0] <= now:
                _t, key = self._heapq.heappop(self.heap)
                rest = self.busy.get(key)
                if not rest:
                    continue
                if len(rest) > 1:                    # a middle step
                    self.middle(words, key, rest[0])
                    self.busy[key] = rest[1:]
                    self._heapq.heappush(self.heap, (now + self.wait_s, key))
                    continue
                self.busy.pop(key)                   # the last: plan again from the store
                self.last(words, key)
            if words:
                self.flush(words)

    def _loop(self):
        while True:
            with self.cv:
                wait = (self.heap[0][0] - self.now()) if self.heap else None
                if wait is None or wait > 0:
                    self.cv.wait(timeout=wait)
            self.run_due(self.now())

    # the driver's
    def middle(self, words, key, step):
        raise NotImplementedError

    def last(self, words, key):
        raise NotImplementedError

    def flush(self, words):
        raise NotImplementedError


class EqPoolDriver(StagedWriter):
    """Writes EQ slots to their window (mixer_hw.EqPoolHW): a slot's
    parameters -> its 8 bands' coefficient words (mixer_eq), only the bands
    that changed, one COMMIT per write. A band's change follows
    mixer_eq.band_steps: the first write at once, each further one
    FLAT_WAIT_S later (StagedWriter). When a wait is over the band is
    planned again, from what the hardware holds to the slot's values in the
    store at that moment, so a change that arrived meanwhile isn't lost and
    still goes through flat if it needs to. A band being changed takes no
    other write until its plan is done. direct=True (a recall; the user,
    2026-11-17, Q2) writes the new words at once."""

    def __init__(self, hw, slots, now=None):
        super().__init__(mixer_eq.FLAT_WAIT_S, now, "eq-flat")
        self.hw = hw
        self.backend = None                      # the PoolBackend (set by build_inserts)
        self.cur = {(s, b): mixer_eq.FLAT for s in range(slots) for b in range(mixer_eq.BANDS)}
        self.akind = {key: 0 for key in self.cur}   # the type of the filter (a's) in the hardware

    def _put(self, words, s, b, w, kind_new, new):
        for j, x in enumerate(w):
            words[mixer_eq.word_index(s, b, j)] = x
        self.cur[(s, b)] = tuple(w)
        if tuple(w[:3]) == tuple(new[:3]):
            self.akind[(s, b)] = kind_new

    def _plan(self, words, s, b, new, kind):
        key = (s, b)
        steps = mixer_eq.band_steps(self.cur[key], self.akind[key], new, kind)
        while steps and tuple(steps[0]) == self.cur[key]:    # already there (a plan made after a wait)
            steps.pop(0)
        if not steps:
            self.busy.pop(key, None)
            return
        self._put(words, s, b, steps[0], kind, new)
        if len(steps) > 1:
            self.schedule(key, steps[1:])
        else:
            self.busy.pop(key, None)

    def write(self, params, direct=False):
        """{slot: {module: value}} -> the same (the values are the user's; the
        words are this driver's business)."""
        words = {}
        with self.cv:
            for s, p in params.items():
                for b, (new, kind) in enumerate(mixer_eq.bands_of(p)):
                    key = (s, b)
                    if direct:
                        self.busy.pop(key, None)
                        if tuple(new) != self.cur[key]:
                            self._put(words, s, b, new, kind, new)
                    elif key not in self.busy:
                        self._plan(words, s, b, new, kind)
            if words:
                self.hw.set_words(words)
            self.cv.notify()
        return params

    def middle(self, words, key, step):          # a middle step: the new filter, still flat
        s, b = key
        self._put(words, s, b, step, self.akind[key], step)

    def last(self, words, key):
        s, b = key
        p = self.backend.params_of(s, self.backend.state) if self.backend else {}
        new, kind = mixer_eq.bands_of(p)[b]
        self._plan(words, s, b, new, kind)

    def flush(self, words):
        self.hw.set_words(words)


def dyn_pool_type(slots, index, n_in, n_bus):
    """The dynamics (docs/dynamics_proposal_2026-11-22.md): 12 modules per
    slot (mixer_dyn), whose defaults are the identity (a compressor at 1:1).
    Keyed (the router's KEY table), linked through virtual groups, and a
    removal waits at least mixer_dyn.FADE_S (the smoother and the 20 ms
    release), a compressor's hold more (DynPoolDriver.settle_of)."""
    specs = mixer_dyn.module_specs(ModuleSpec, n_in, n_bus)
    return mixer_inserts.PoolType("dyn", slots, specs,
                                  {name: spec.default_value() for name, spec in specs.items()}, index,
                                  keyed=True, links=True, fade_s=mixer_dyn.FADE_S)


class DynPoolDriver(StagedWriter):
    """Writes dynamics slots to their window (mixer_hw.DynPoolHW): a slot's
    parameters and its link id -> its 14 words (mixer_dyn), only the slots
    that changed, one COMMIT per write. A mode change of a sounding slot
    goes through identity (mixer_dyn.steps): identity in the old mode at
    once, the new words settle_s(the old words) later (StagedWriter: a
    compressor's hold too). settle_of(slot): how long the slot's latest
    change from sounding to identity takes to be exact, for the removal's
    wait (InsertWorker.fade_of). direct=True (a
    recall) writes the new words at once. link_of(slot) -> the slot's link
    id (build_inserts sets it; 0 = its own detector)."""

    def __init__(self, hw, slots, now=None):
        super().__init__(mixer_dyn.STEP_WAIT_S, now, "dyn-steps")
        self.hw = hw
        self.backend = None
        self.link_of = lambda s: 0
        self.cur = {s: (0,) * 14 for s in range(slots)}   # the reset bank: all zero, identity
        self.settle = {}                                  # slot -> settle_s of its last sounding words

    def _put(self, words, s, w):
        words.update(mixer_dyn.bank(s, w))
        old = self.cur[s]
        if not mixer_dyn.is_identity(w):
            self.settle.pop(s, None)
        elif not mixer_dyn.is_identity(old):
            self.settle[s] = mixer_dyn.settle_s(old)
        self.cur[s] = tuple(w)

    def settle_of(self, s):
        return self.settle.get(s, mixer_dyn.BASE_WAIT_S)

    def _plan(self, words, s, new):
        steps = mixer_dyn.steps(self.cur[s], new)
        while steps and tuple(steps[0]) == self.cur[s]:
            steps.pop(0)
        if not steps:
            self.busy.pop(s, None)
            return
        wait = mixer_dyn.settle_s(self.cur[s])
        self._put(words, s, steps[0])
        if len(steps) > 1:
            self.schedule(s, steps[1:], wait)
        else:
            self.busy.pop(s, None)

    def write(self, params, direct=False):
        words = {}
        with self.cv:
            for s, p in params.items():
                new = mixer_dyn.words(p, self.link_of(s))
                if direct:
                    self.busy.pop(s, None)
                    if new != self.cur[s]:
                        self._put(words, s, new)
                elif s not in self.busy:
                    self._plan(words, s, new)
            if words:
                self.hw.set_words(words)
            self.cv.notify()
        return params

    def middle(self, words, key, step):
        self._put(words, key, step)

    def last(self, words, key):
        p = self.backend.params_of(key, self.backend.state) if self.backend else {}
        self._plan(words, key, mixer_dyn.words(p, self.link_of(key)))

    def flush(self, words):
        self.hw.set_words(words)


class PoolBackend:
    """One insert type's zone (kind 'pool'): <type>/<slot>/<module>, a slot's
    processor parameters. With a driver the values go to the pool's window;
    without (simulator) the same rules run without it. A slot the router
    doesn't feed yet (pending: newly inserted, not yet switched in) keeps its
    identity in the hardware until the insert worker writes its stored
    values, so a front add stays bit-exact."""

    def __init__(self, ptype, driver=None):
        self.zone = ptype.name
        self.ptype = ptype
        self.driver = driver
        self.pending = set()
        self.state = None        # the parameter store (seed_and_push): a write needs every module

    @property
    def n(self):                 # the slots (a meter zone's size: the dynamics' reductions)
        return self.ptype.slots

    def describe(self):
        return (ZoneSpec("pool", tuple(self.ptype.modules), count=self.ptype.slots),
                dict(self.ptype.modules))

    def apply(self, index, module, value):
        return self.apply_many({(index, module): value})[(index, module)]

    def apply_many(self, changes, direct=False):
        """The changed modules over each slot's stored others, one COMMIT;
        pending slots stay at identity in the hardware (the worker writes them).
        direct: a recall (no gliding through flat, for drivers that do)."""
        got = dict(changes)
        if self.driver is None:
            return got
        by_slot = {}
        for (index, module), v in changes.items():
            if int(index) not in self.pending:
                by_slot.setdefault(int(index), {})[module] = v
        if by_slot:
            full = {s: dict(self.params_of(s, self.state), **m) for s, m in by_slot.items()}
            applied = self.driver.write(full, direct=direct)
            for (index, module) in changes:
                if int(index) in applied:
                    got[(index, module)] = applied[int(index)][module]
        return got

    def params_of(self, slot, state):
        """A slot's stored parameters (absent or refused: the identity)."""
        out = {}
        for module, spec in self.ptype.modules.items():
            stored = state.get(f"{self.zone}/{slot}/{module}", default=None)
            v, why = spec.apply(stored) if stored is not None else (None, "missing")
            out[module] = self.ptype.identity[module] if why is not None else v
        return out

    def write_hw(self, params):
        """{slot: {module: value}} straight to the hardware (the worker)."""
        if self.driver is not None and params:
            self.driver.write(params)

    def seed_and_push(self, state):
        """Every slot to the hardware: in use, its stored parameters; free, identity."""
        self.state = state
        if self.driver is None or INSERTS is None:
            return
        params = {s: (self.params_of(s, state) if INSERTS.is_used(self.zone, s) else dict(self.ptype.identity))
                  for s in range(self.ptype.slots)}
        self.driver.write(params)
        log(f"Pushed {len(params)} {self.zone} slot(s) to the PL "
            f"({sum(1 for s in params if INSERTS.is_used(self.zone, s))} in use)")


INSERTS = None        # mixer_inserts.Inserts, when the mixer has inserts (main)
ROUTER = None         # mixer_hw.InsertRouterHW with --hw on an LF8 bitstream
WORKER = None         # InsertWorker, with ROUTER


class Backend:
    """Serves one OSC zone.

      describe()  -> (ZoneSpec, {module: ModuleSpec}): the zone's shape and
                     its modules' metadata. This is the only description of
                     the zone: the server validates against it and the config
                     reply is built from it (mixer_params).
      apply(index, module, value) -> the value actually applied. Called only
                     with a canonical index the zone has, a module it lists,
                     and a value the module's rules already accepted (clamped,
                     snapped); the backend drives its hardware and may report
                     a further-adjusted value.
      seed_and_push(state) runs once at startup, after the state file loaded.
    """

    def __init__(self, zone):
        self.zone = zone

    def describe(self):
        raise NotImplementedError

    def apply(self, index, module, value):
        return value

    def apply_many(self, changes):
        """Many values at once (a snapshot recall): changes is {(index,
        module): value}, each already through its module's rules. Returns
        {(index, module): applied}. A backend with a window overrides this to
        push the lot with one COMMIT."""
        return {(index, module): self.apply(index, module, value)
                for (index, module), value in changes.items()}

    def seed_and_push(self, state):
        pass


def q_ceiling_db(width, frac):
    """The largest gain a signed fixed-point Q<width-frac>.<frac> holds, in dB."""
    return 20.0 * math.log10(((1 << (width - 1)) - 1) / (1 << frac))


class MatrixBackend(Backend):
    """<zone>/<src>_<dst>/level -> one pcm_matrix (inputMatrix: input -> bus;
    busMatrix: bus -> output). With hw (a mixer_hw.MatrixHW) the level goes to
    the PL; with hw None the same rules run without it (simulator). Levels:
    -90 dB (off) to the gain ceiling, default off; at startup crosspoints
    without a stored level get the reset routing (0 dB on the diagonal from
    input identity_from on, the rest off: the PL's own reset, so a first
    boot and a restore agree)."""

    def __init__(self, zone, hw, n_in, n_out, max_db=SIM_MAX_DB, identity_from=0):
        super().__init__(zone)
        self.hw = hw
        self.n_in = n_in
        self.n_out = n_out
        self.rows, self.cols = n_in, n_out     # shown (Phase 15: the channel counts)
        self.level = level_module(max_db)
        self.identity_from = identity_from

    def describe(self):
        return (ZoneSpec("matrix", ("level",), rows=self.rows, cols=self.cols),
                {"level": self.level})

    def set_shape(self, rows, cols):
        """Phase 15: show the first rows x cols crosspoints. Nothing reaches
        the hardware: a crosspoint of a hidden channel is silent because the
        channel is (GainBackend.hide)."""
        self.rows, self.cols = min(rows, self.n_in), min(cols, self.n_out)

    def crosspoint_key(self, inp, out):
        return f"{self.zone}/{inp}_{out}/level"

    def apply(self, index, module, value):
        inp, out = (int(x) for x in index.split("_"))
        if self.hw is not None:
            return float32(self.hw.set_db(out, inp, value))
        return value

    def apply_many(self, changes):
        """One bank write and one COMMIT for all of them."""
        if self.hw is None:
            return dict(changes)
        where = {}
        for (index, module) in changes:
            inp, out = (int(x) for x in index.split("_"))
            where[(index, module)] = (out, inp)
        applied = self.hw.set_bank_db({where[k]: v for k, v in changes.items()})
        return {k: float32(applied[where[k]]) for k in changes}

    def seed_and_push(self, state):
        """Fill in missing crosspoints with the reset routing, bring stored
        levels inside the rules (e.g. -99.9 or -120 from older servers become
        -90), then (hw) push the whole bank in one commit."""
        levels = {}
        seeded = {}
        normalised = 0
        for inp in range(self.n_in):
            for out in range(self.n_out):
                key = self.crosspoint_key(inp, out)
                stored = state.get(key, default=None)
                db, why = self.level.apply(stored) if stored is not None else (None, "missing")
                if db is None:
                    db = 0.0 if inp == out and inp >= self.identity_from else OFF_DB
                    seeded[key] = db
                elif db != stored:
                    seeded[key] = db
                    normalised += 1
                levels[(out, inp)] = db
        if seeded:
            for tail, why in state.set_many(seeded).items():
                log(f"    could not seed {tail}: {why}")
        if normalised:
            log(f"    {normalised} stored {self.zone} level(s) brought inside "
                f"{self.level.min}..{self.level.max} dB")
        if self.hw is not None:
            self.hw.set_bank_db(levels)
            log(f"Pushed {len(levels)} {self.zone} level(s) to the PL "
                f"({self.hw.status()})")


class GainBackend(Backend):
    """<zone>/<channel>/level -> one pcm_gain (Phase 12: inputChannel,
    busChannel, outputChannel). With hw (a mixer_hw.GainHW) the level goes to
    the PL; with hw None the same rules run without it (simulator). The
    module is the shared 'level' (default off, D77), so at startup every
    channel without a stored level is seeded at 0 dB (unity, decision L7: the
    gain stage's reset), the way the matrix seeds its diagonal; the config
    then lists those levels explicitly. Phase 14: each channel also has a
    'vgroup' (VGROUP_MODULE) and a 'name' (NAME_MODULE), plain stored
    parameters that never reach the hardware; linking uses vgroup
    (link_targets).

    Phase 15: `patch` (a PatchPart) adds the zone's patch module ('source' /
    'destination'), served by its own window: the backend sends each module
    to the window that implements it. `count` is how many channels the zone
    shows (the runtime channel counts; n is the hardware's); a hidden channel
    keeps its stored values, but `hide` = (module, value) is what its
    hardware gets instead (a source or destination of None, a bus level off),
    so nothing reaches an output through it."""

    def __init__(self, zone, hw, n, max_db=SIM_MAX_DB, patch=None, hide=None):
        super().__init__(zone)
        self.hw = hw
        self.n = n
        self.count = n
        self.level = level_module(max_db)
        self.patch = patch
        self.hide = hide
        self.inserts = False     # LF8: the zone lists `inserts` (the mixer has an insert router)
        self.dipped = set()      # channels whose level stage the insert worker holds off

    def describe(self):
        modules = {"level": self.level, "vgroup": VGROUP_MODULE, "name": NAME_MODULE, "color": COLOR_MODULE}
        order = ["level"]
        if self.patch is not None:
            modules[self.patch.module] = self.patch.spec
            order.append(self.patch.module)
        if self.inserts:
            modules[INSERTS_MODULE] = INSERTS_SPEC
            order.append(INSERTS_MODULE)
        order += ["vgroup", "name", "color"]
        return ZoneSpec("channels", tuple(order), count=self.count), modules

    def level_key(self, ch):
        return f"{self.zone}/{ch}/level"

    def _hidden(self, ch, module):
        """Whether channel ch's `module` reaches the hardware as hide's value."""
        return self.hide is not None and module == self.hide[0] and ch >= self.count

    def apply(self, index, module, value):
        ch = int(index)
        if self.patch is not None and module == self.patch.module:
            return self.apply_many({(index, module): value})[(index, module)]
        if self.hw is not None and module == "level":
            if ch in self.dipped:        # the insert worker restores it from the store
                return value
            if self._hidden(ch, module):
                self.hw.set_db(ch, self.hide[1])
                return value
            return float32(self.hw.set_db(ch, value))
        return value

    def restore_level(self, ch, state):
        """The insert worker's end of a dip: the stored level (hidden: hide's) back to the hardware."""
        self.dipped.discard(ch)
        if self.hw is None:
            return
        db, why = self.level.apply(state.get(self.level_key(ch), default=0.0))
        db = 0.0 if why is not None else db
        self.hw.set_db(ch, self.hide[1] if self._hidden(ch, "level") else db)

    def apply_many(self, changes):
        """The levels in one bank write and one COMMIT, the patch entries in
        one more; other modules (vgroup, name) as given. A hidden channel's
        hardware gets hide's value; its stored value is what was asked."""
        got = dict(changes)
        levels = {int(index): v for (index, m), v in changes.items()
                  if m == "level" and int(index) not in self.dipped}
        if self.hw is not None and levels:
            applied = self.hw.set_bank_db({c: (self.hide[1] if self._hidden(c, "level") else v)
                                           for c, v in levels.items()})
            for (index, m) in changes:
                if m == "level" and int(index) in applied and not self._hidden(int(index), m):
                    got[(index, m)] = float32(applied[int(index)])
        if self.patch is not None:
            pm = self.patch.module
            entries = {int(index): v for (index, m), v in changes.items() if m == pm}
            if entries:
                applied = self.patch.write({c: (self.hide[1] if self._hidden(c, pm) else v)
                                            for c, v in entries.items()})
                for (index, m) in changes:
                    if m == pm and not self._hidden(int(index), m):
                        got[(index, m)] = applied[int(index)]
        return got

    def stored_entries(self, state):
        """Every channel's patch entry from the store (absent = None; a stored
        value the module refuses, e.g. a port this mixer lacks, = None too)."""
        entries = {}
        for ch in range(self.n):
            stored = state.get(f"{self.zone}/{ch}/{self.patch.module}", default=None)
            v, why = self.patch.spec.apply(stored) if stored is not None else (0.0, None)
            if why is not None:
                log(f"    {self.zone}/{ch}/{self.patch.module}: stored {stored!r} ignored ({why})")
                v = 0.0
            entries[ch] = v
        return entries

    def push_patch(self, state):
        """The whole patch table to the hardware (one COMMIT), hidden channels as hide says."""
        if self.patch is None:
            return
        pm = self.patch.module
        entries = {c: (self.hide[1] if self._hidden(c, pm) else v)
                   for c, v in self.stored_entries(state).items()}
        if self.zone == "outputChannel":
            entries = one_channel_per_port(entries, self.patch.port)
        self.patch.write(entries)
        if self.patch.hw is not None:
            log(f"Pushed {len(entries)} {self.zone} {pm}(s) to the PL "
                f"({sum(1 for v in entries.values() if v)} patched; {self.patch.hw.status()})")

    def push_levels(self, state):
        """Every level from the store to the hardware (one COMMIT), hidden channels as hide says."""
        if self.hw is None:
            return
        levels = {}
        for ch in range(self.n):
            db, why = self.level.apply(state.get(self.level_key(ch), default=0.0))
            db = 0.0 if why is not None else db
            levels[ch] = self.hide[1] if self._hidden(ch, "level") else db
        self.hw.set_bank_db(levels)

    def set_count(self, count, state, push=True):
        """Phase 15: show the first `count` channels; with push, the module
        that silences a hidden channel goes to the hardware again."""
        self.count = max(0, min(count, self.n))
        if push and self.hide is not None:
            if self.hide[0] == "level":
                self.push_levels(state)
            else:
                self.push_patch(state)

    def seed_and_push(self, state):
        """Fill in missing levels with 0 dB, bring stored ones inside the
        rules, then (hw) push the whole bank in one commit; then the patch
        table (Phase 15: nothing seeded, absent = None)."""
        levels, seeded, normalised = {}, {}, 0
        for ch in range(self.n):
            key = self.level_key(ch)
            stored = state.get(key, default=None)
            db, why = self.level.apply(stored) if stored is not None else (None, "missing")
            if db is None:
                db = 0.0
                seeded[key] = db
            elif db != stored:
                seeded[key] = db
                normalised += 1
            levels[ch] = db
        if seeded:
            for tail, why in state.set_many(seeded).items():
                log(f"    could not seed {tail}: {why}")
        if normalised:
            log(f"    {normalised} stored {self.zone} level(s) brought inside "
                f"{self.level.min}..{self.level.max} dB")
        if self.hw is not None:
            self.hw.set_bank_db({c: (self.hide[1] if self._hidden(c, "level") else db)
                                 for c, db in levels.items()})
            log(f"Pushed {len(levels)} {self.zone} level(s) to the PL ({self.hw.status()})")
        self.push_patch(state)


BACKENDS = {}  # zone -> Backend, filled in main()


# What a hidden channel's hardware gets (Phase 15, decision CS7): nothing
# reaches an output through it.
HIDE = {"inputChannel": ("source", 0.0), "busChannel": ("level", OFF_DB),
        "outputChannel": ("destination", 0.0)}


def add_patch(backends, in_hw=None, out_hw=None):
    """Phase 15: the patch modules on the input and output channels, and the
    hidden-channel rule on all three channel zones (counts need the patch).
    Their options are the device table's endpoints (refresh_device_model)."""
    backends["inputChannel"].patch = PatchPart("source", in_hw)
    backends["outputChannel"].patch = PatchPart("destination", out_hw)
    for zone in LEVEL_ZONES:
        backends[zone].hide = HIDE[zone]
    return backends


def build_backends(use_hw, matrix_size, bus_layer=True, identity_from=0, patch=True):
    """The zone -> backend table. With use_hw each backend opens its register
    window (mixer_hw.WINDOWS, checked by ID; the level windows also by TAP);
    without, the same backends run in simulation with the given size
    (bus_layer False: as a bitstream from before Phase 12). identity_from:
    the input matrix's first input seeded on the diagonal (Phase 11 H5: the
    USB host's inputs 0-3 start off, so the service passes 4); the bus
    matrix is always a full identity.

    The bus layer (Phase 12): inputChannel -> inputMatrix -> busChannel ->
    busMatrix -> outputChannel. Its four windows are present together or not
    at all; on an older bitstream (none present) only inputMatrix is served,
    and there it is still input -> output. A partial set, or sizes that don't
    chain, is refused: the hardware isn't what this server describes.

    The I/O patch (Phase 15): with the bus layer, the two patch windows
    (mixer_hw.PATCH) add 'source' / 'destination' and make the channel
    counts possible; both or neither (neither = a bitstream from before
    Phase 15); their channels must match the level stages, and their port
    counts each other and the port pool's (D3: mixer_hw.io_ports, from the
    bitstream; which device has which port is devd's). The simulator has
    them unless patch is False."""
    if not use_hw:
        n = matrix_size
        if not bus_layer:
            return {MATRIX_ZONE: MatrixBackend(MATRIX_ZONE, None, n, n, identity_from=identity_from)}
        backends = [GainBackend("inputChannel", None, n),
                    MatrixBackend(MATRIX_ZONE, None, n, n, identity_from=identity_from),
                    GainBackend("busChannel", None, n), MatrixBackend(BUS_MATRIX_ZONE, None, n, n),
                    GainBackend("outputChannel", None, n)]
        backends = {b.zone: b for b in backends}
        return add_patch(backends) if patch else backends

    import mixer_hw  # next to this script; needs /dev/mem
    m = mixer_hw.open_window("matrix")
    log(f"PL window 'matrix' at 0x{m.base:08x}: {m.describe()}")
    max_db = q_ceiling_db(m.gain_width, m.gain_frac)
    found = {}
    for name in mixer_hw.BUS_LAYER:
        try:
            found[name] = mixer_hw.open_window(name)
        except mixer_hw.WindowAbsent:
            continue
        log(f"PL window '{name}' at 0x{found[name].base:08x}: {found[name].describe()}")
    if not found:
        log("No bus-layer windows (a bitstream from before Phase 12): inputMatrix is input -> output")
        return {MATRIX_ZONE: MatrixBackend(MATRIX_ZONE, m, m.n_in, m.n_out, max_db=max_db,
                                           identity_from=identity_from)}
    missing = [name for name in mixer_hw.BUS_LAYER if name not in found]
    if missing:
        raise RuntimeError(f"bus layer incomplete: no window {', '.join(missing)}")
    bm, il, bl, ol = (found[name] for name in mixer_hw.BUS_LAYER)
    chain = ((il.n, m.n_in, "input levels / input matrix inputs"),
             (m.n_out, bm.n_in, "input matrix outputs / bus matrix inputs"),
             (bl.n, bm.n_in, "bus levels / buses"),
             (ol.n, bm.n_out, "output levels / bus matrix outputs"))
    for a, b, what in chain:
        if a != b:
            raise RuntimeError(f"bus layer doesn't chain: {what} = {a} / {b}")
    for w in (bm, il, bl, ol):
        if (w.gain_width, w.gain_frac) != (m.gain_width, m.gain_frac):
            raise RuntimeError(f"window at 0x{w.base:08x}: Q{w.gain_width - w.gain_frac}."
                               f"{w.gain_frac}, the input matrix is Q{m.gain_width - m.gain_frac}."
                               f"{m.gain_frac} ('level' is one module, D77)")
    backends = [GainBackend("inputChannel", il, il.n, max_db=max_db),
                MatrixBackend(MATRIX_ZONE, m, m.n_in, m.n_out, max_db=max_db,
                              identity_from=identity_from),
                GainBackend("busChannel", bl, bl.n, max_db=max_db),
                MatrixBackend(BUS_MATRIX_ZONE, bm, bm.n_in, bm.n_out, max_db=max_db),
                GainBackend("outputChannel", ol, ol.n, max_db=max_db)]
    backends = {b.zone: b for b in backends}
    patches = {}
    for name in mixer_hw.PATCH:
        try:
            patches[name] = mixer_hw.open_window(name)
        except mixer_hw.WindowAbsent:
            continue
        log(f"PL window '{name}' at 0x{patches[name].base:08x}: {patches[name].describe()}")
    if not patches:
        log("No patch windows (a bitstream from before Phase 15): no sources, "
            "destinations or channel counts; channel k is I/O port k")
        return backends
    if len(patches) != len(mixer_hw.PATCH):
        raise RuntimeError(f"patch incomplete: no window "
                           f"{', '.join(n for n in mixer_hw.PATCH if n not in patches)}")
    ip, op = (patches[name] for name in mixer_hw.PATCH)
    ports = mixer_hw.io_ports()
    if ports is not None:
        log(f"PL window 'poolstat': {mixer_hw.open_window('poolstat').describe()}")
    for w, levels in ((ip, il), (op, ol)):
        if w.n != levels.n:
            raise RuntimeError(f"{w.describe()}: {w.n} channels, the level stage {levels.n}")
        if w.ports != (ports if ports is not None else ip.ports):
            raise RuntimeError(f"{w.describe()}: {w.ports} I/O ports, the "
                               f"{'port pool' if ports is not None else 'input patch'} "
                               f"{ports if ports is not None else ip.ports} (a bitstream that doesn't agree with itself)")
    return add_patch(backends, ip, op)


def build_inserts(use_hw, backends, enabled=True):
    """LF8: the insert router and its pools, added to `backends` (one
    PoolBackend per insert type, in the router's pool order) and the channel
    zones' `inserts` module switched on. Returns the mixer_inserts.Inserts,
    or None (no inserts: --no-inserts, a bitstream from before LF8, or no
    bus layer). With use_hw: the router window and its pool windows
    together or not at all; the router's CONFIG gives K, the slots and the
    number of pools. The pools are mixer_hw.POOLS in that order, so a
    bitstream with fewer has the first ones: a pre-dynamics bitstream (eq2,
    tc1) has gain and eq, and the server offers those two."""
    global ROUTER, WORKER
    channel = [backends.get(z) for z in LEVEL_ZONES]
    if not enabled or not all(isinstance(b, GainBackend) for b in channel):
        return None
    n = {z: backends[z].n for z in LEVEL_ZONES}
    n_in, n_bus = n["inputChannel"], n["busChannel"]
    if not use_hw:
        pools = {"gain": gain_pool_type(INSERT_SLOTS, SIM_MAX_DB, 0),
                 "eq": eq_pool_type(INSERT_SLOTS, 1),
                 "dyn": dyn_pool_type(INSERT_SLOTS, 2, n_in, n_bus)}
        drivers = {"gain": None, "eq": None, "dyn": None}
        k = INSERT_K
    else:
        import mixer_hw
        try:
            router = mixer_hw.open_window("insert")
        except mixer_hw.WindowAbsent:
            log("No insert router (a bitstream from before LF8): no inserts")
            return None
        log(f"PL window 'insert' at 0x{router.base:08x}: {router.describe()}")
        if not 1 <= router.pools <= len(mixer_hw.POOLS):
            raise RuntimeError(f"{router.describe()}: mixer_hw.POOLS lists {len(mixer_hw.POOLS)} "
                               f"(the pool order and the bitstream disagree)")
        present = mixer_hw.POOLS[:router.pools]
        if router.pools < len(mixer_hw.POOLS):
            log(f"This bitstream has {router.pools} insert pool(s): no "
                f"{', '.join(t for t, _ in mixer_hw.POOLS[router.pools:])} inserts")
        pools, drivers = {}, {}
        for index, (typ, name) in enumerate(present):
            w = mixer_hw.open_window(name)
            log(f"PL window '{name}' at 0x{w.base:08x}: {w.describe()}")
            if w.n != router.slots:
                raise RuntimeError(f"{w.describe()}: the router says {router.slots} slots")
            if typ == "gain":
                pools[typ] = gain_pool_type(w.n, q_ceiling_db(w.gain_width, w.gain_frac), index)
                drivers[typ] = GainPoolDriver(w)
            elif typ == "eq":
                if (w.bands, w.af, w.mf) != (mixer_eq.BANDS, mixer_eq.AF, mixer_eq.MF):
                    raise RuntimeError(f"{w.describe()}: mixer_eq is {mixer_eq.BANDS} bands, "
                                       f"Q.{mixer_eq.AF} / Q.{mixer_eq.MF}")
                pools[typ] = eq_pool_type(w.n, index)
                drivers[typ] = EqPoolDriver(w, w.n)
            elif typ == "dyn":
                if w.lanes != mixer_dyn.NL or (w.lf, w.sf) != (mixer_dyn.LF, mixer_dyn.SF):
                    raise RuntimeError(f"{w.describe()}: mixer_dyn is {mixer_dyn.NL} lanes, "
                                       f"LF {mixer_dyn.LF}, SF {mixer_dyn.SF}")
                pools[typ] = dyn_pool_type(w.n, index, n_in, n_bus)
                drivers[typ] = DynPoolDriver(w, w.n)
            else:
                raise RuntimeError(f"no driver for insert type {typ!r}")
            if bool((router.keyed >> index) & 1) != pools[typ].keyed:
                raise RuntimeError(f"{router.describe()}: pool {index} ({typ}) "
                                   f"{'has' if pools[typ].keyed else 'lacks'} a key in mixer_hw.POOLS")
        k = router.k
        ROUTER = router
    for typ, ptype in pools.items():
        backends[typ] = PoolBackend(ptype, drivers[typ])
        if isinstance(drivers[typ], StagedWriter):
            drivers[typ].backend = backends[typ]
            drivers[typ].start()
    for b in channel:
        b.inserts = True
    ins = mixer_inserts.Inserts(k, pools, n)
    # keys and linked detectors (docs/dynamics_proposal_2026-11-22.md sec. 11.2),
    # from the store at the moment they are needed
    def key_of(t, s):
        b = backends[t]
        return mixer_dyn.key_of(b.params_of(s, b.state), n_in, n_bus) if b.state is not None else None

    def vgroup_of(zone, ch):                 # the store every backend shares (seed_and_push)
        st = next((b.state for b in backends.values()
                   if isinstance(b, PoolBackend) and b.state is not None), None)
        return st.get(f"{zone}/{ch}/vgroup", default=0) if st is not None else 0
    ins.key_of = key_of
    for typ, ptype in pools.items():
        if ptype.links and isinstance(drivers[typ], DynPoolDriver):
            drivers[typ].link_of = lambda s, typ=typ: ins.links(typ, vgroup_of)[s]
    if ROUTER is not None:
        WORKER = InsertWorker(ROUTER, backends)
        WORKER.start()
    return ins


class InsertWorker(threading.Thread):
    """Runs edit plans (mixer_inserts.Inserts.plan) against the hardware, one
    after the other, never under the ordering lock: the waits (FADE_S) don't
    hold up other controllers. Values come from the store when a step runs,
    not when the plan was made, so a set that arrived meanwhile isn't undone."""

    SETTLE_TIMEOUT = 0.5

    def __init__(self, router, backends):
        super().__init__(name="insert-worker", daemon=True)
        import queue
        self.queue = queue.Queue()
        self.router = router
        self.backends = backends
        self.freed_at = {}           # (type, slot) -> when it went to identity
        self.state = None

    def submit(self, plan, state):
        self.state = state
        self.queue.put(plan)

    def run(self):
        while True:
            plan = self.queue.get()
            try:
                self.execute(plan)
            except Exception as e:    # a hardware fault must not kill the worker
                log(f"    insert worker: plan failed: {e!r}")

    def pool_identity(self, slots):
        by_type = {}
        for t, s in slots:
            by_type.setdefault(t, {})[s] = dict(self.backends[t].ptype.identity)
        for t, params in by_type.items():
            self.backends[t].write_hw(params)

    def fade_of(self, slots):
        """How long these slots take to reach exact identity, from the write
        of their identity: their types' fade_s (the dynamics: its release
        too), else FADE_S (the smoother); a driver that knows better
        (settle_of: a compressor's hold) more."""
        out = [FADE_S]
        for t, s in slots:
            b = self.backends[t]
            out.append(b.ptype.fade_s)
            drv = getattr(b, "driver", None)
            if drv is not None and hasattr(drv, "settle_of"):
                out.append(drv.settle_of(s))
        return max(out)

    def execute(self, plan):
        import time as _t
        fade_until = 0.0
        later = [s for step in plan if step[0] == "params" for s in step[1]]
        for step in plan:
            kind = step[0]
            if kind == "identity":
                self.pool_identity(step[1])
                fade_until = max(fade_until, _t.monotonic() + self.fade_of(step[1]))
            elif kind == "dip":
                for zone, ch in step[1]:
                    b = self.backends[zone]
                    b.dipped.add(ch)
                    if b.hw is not None:
                        b.hw.set_db(ch, OFF_DB)
                fade_until = _t.monotonic() + FADE_S
            elif kind == "wait_fade":
                ready = max([fade_until] + [self.freed_at.get(s, 0.0) + self.fade_of([s]) for s in later])
                delay = ready - _t.monotonic()
                if delay > 0:
                    _t.sleep(delay)
            elif kind == "tables":
                before = self.router.commits()
                self.router.set_tables(step[1])
            elif kind == "settle":
                end = _t.monotonic() + self.SETTLE_TIMEOUT
                while self.router.commits() == before and _t.monotonic() < end:
                    _t.sleep(0.001)
                _t.sleep(0.001)          # the swap's own frame
            elif kind == "params":
                by_type = {}
                for t, s in step[1]:
                    pb = self.backends[t]
                    pb.pending.discard(s)
                    if INSERTS is not None and INSERTS.is_used(t, s):
                        by_type.setdefault(t, {})[s] = pb.params_of(s, self.state)
                for t, params in by_type.items():
                    self.backends[t].write_hw(params)
            elif kind == "restore":
                for zone, ch in step[1]:
                    self.backends[zone].restore_level(ch, self.state)
            elif kind == "freed":
                # a slot a later edit has already taken is still pending (not
                # switched in yet), and identity is what it needs then too
                free = [x for x in step[1] if INSERTS is None or not INSERTS.is_used(*x)
                        or x[1] in self.backends[x[0]].pending]
                self.pool_identity(free)
                now = _t.monotonic()
                for x in free:
                    self.freed_at[x] = now
        if INSERTS is not None and self.state is not None:
            refresh_links(self.state)        # chains changed: linked detectors follow them


# The system zone's settings (standard: "The system zone"). deviceName is
# handled by the rename path; a read-only setting's value is its default.
# 'config' is a request, not a setting (handle_get -> reply_config).
SAMPLE_RATE = 48000      # nominal; the core runs on mclk (roadmap section 4)
SYSTEM_SETTINGS = {
    "deviceName": ModuleSpec("string", default=ALIAS),
    "sampleRate": ModuleSpec("enum", unit="Hz", options=(SAMPLE_RATE,), default=SAMPLE_RATE,
                             read_only=True),
}
CONFIG_PATH = "system/config"

# Channel counts (standard "Channel counts", Phase 15, decision CS6): how many
# input channels, buses and output channels the mixer shows, up to the
# hardware's. Only with the I/O patch (a hidden channel needs it to go
# silent). Each count sets the channel zone and the matrix sides it shapes.
COUNT_SETTINGS = {"inputCount": "inputChannel", "busCount": "busChannel",
                  "outputCount": "outputChannel"}
CONFIG_CHANGED = "config/changed"

# The timecode display (standard "Timecode", 2026-11-18): which I/O port the
# LTC decoder listens to, 0 = off, p + 1 = port p (the patch's convention).
TIMECODE_SETTING = "timecodeSource"
TIMECODE_PATH = "timecode/subscribe"
TIMECODE = None   # mixer_timecode.TimecodeHub, or None: this mixer has no timecode (main)


def system_settings(backends):
    """SYSTEM_SETTINGS, plus the channel counts when the mixer can have them:
    the five bus-layer zones and the patch."""
    settings = dict(SYSTEM_SETTINGS)
    channel = [backends.get(z) for z in LEVEL_ZONES]
    if all(isinstance(b, GainBackend) for b in channel) and channel[0].patch is not None:
        for name, zone in COUNT_SETTINGS.items():
            n = backends[zone].n
            settings[name] = ModuleSpec("int", min=1, max=n, default=n)
    if TIMECODE is not None:
        settings[TIMECODE_SETTING] = timecode_spec()
    return settings


def timecode_spec():
    """system/timecodeSource: 0 = off, else an input endpoint (D1)."""
    opts = DEVICES.options("inputs") if DEVICES is not None else []
    return ModuleSpec("enum", options=(0.0,) + tuple(float(n) for n, _l in opts),
                      option_labels=("Off",) + tuple(l for _n, l in opts), default=0.0)


def counts_of(state, system):
    """{zone: count} from the store (absent or refused: the default, all)."""
    counts = {}
    for name, zone in COUNT_SETTINGS.items():
        spec = system.get(name)
        if spec is None:
            continue
        stored = state.get(f"{SYSTEM_ZONE}/{name}", default=None)
        v, why = spec.apply(stored) if stored is not None else (spec.default, None)
        if why is not None:
            log(f"    {SYSTEM_ZONE}/{name}: stored {stored!r} ignored ({why})")
            v = spec.default
        counts[zone] = int(v)
    return counts


def apply_topology(counts, state, push=True):
    """Phase 15: every backend shows what the counts say (the matrices take
    their sides from the channel zones), hidden channels go silent in the
    hardware (push), and the model is rebuilt from the new descriptions.
    Called under the ordering lock (or before the server runs)."""
    global MODEL
    if not counts:
        return
    for zone, n in counts.items():
        BACKENDS[zone].set_count(n, state, push=push)
    ni, nb, no = (counts[z] for z in LEVEL_ZONES)
    BACKENDS[MATRIX_ZONE].set_shape(ni, nb)
    BACKENDS[BUS_MATRIX_ZONE].set_shape(nb, no)
    dyn = BACKENDS.get("dyn")             # dyn_key offers the channels shown (hardware numbers)
    if isinstance(dyn, PoolBackend) and "dyn_key" in dyn.ptype.modules:
        dyn.ptype.modules["dyn_key"] = mixer_dyn.key_spec(
            ModuleSpec, BACKENDS["inputChannel"].n, BACKENDS["busChannel"].n, ni, nb)
    MODEL = build_model(BACKENDS, MODEL.system)
    if METER_HUB is not None:
        METER_HUB.set_visible(counts)


def firmware_version(here=os.path.dirname(os.path.abspath(__file__))):
    """The config's 'firmware': the commit this server was built from.
    On the board: VERSION next to this file, installed by the fpgamixer-osc
    recipe from the .synced-from that scripts/sync_buildhost.sh writes (the
    commit, '-dirty' if the tree had changes). In a checkout: git. Else 'dev'."""
    try:
        with open(os.path.join(here, "VERSION")) as f:
            version = f.read().strip()
        if version:
            return version
    except OSError:
        pass
    try:
        import subprocess    # here, not at the top: only a checkout needs it
        rev = subprocess.run(["git", "describe", "--always", "--dirty"], cwd=here,
                             capture_output=True, text=True, timeout=5)
        if rev.returncode == 0 and rev.stdout.strip():
            return rev.stdout.strip()
    except Exception:        # no git, no subprocess module, a timeout: a version is never fatal
        pass
    return "dev"


FIRMWARE = "dev"     # set once in main()
ADVERTISER = NoAdvertiser()   # discovery (osc_discovery); set in main() from --advertise


def reply_config(state, registry, reply_sock, via):
    """The config reply (amendment B), to the requester only. The state is
    read and the reply sent while holding the ordering lock, so no broadcast
    falls between them (contract F3): any set the controller receives after
    the snapshot is newer than it."""
    with registry.lock:
        body = MODEL.config(state.mixer_name, FIRMWARE, SAMPLE_RATE,
                            lambda p: current_value(p, state))
        if SNAPSHOTS is not None:
            body["capabilities"] = ["snapshots"]
        if INSERTS is not None:           # LF8 (spec: inserts_controller_spec_2026-10-31.md)
            body.setdefault("capabilities", []).append("inserts")
            body["inserts"] = {"maxPerChannel": INSERTS.k,
                               "types": list(INSERTS.pools),
                               "delayFrames": INSERTS.k + 1}
        if TIMECODE is not None:          # spec: timecode_controller_spec_2026-11-18.md
            body.setdefault("capabilities", []).append("timecode")
        if DEVICES is not None:           # D1 (standard "Devices")
            body.setdefault("capabilities", []).append("devices")
            body["devices"] = DEVICES.config()
        text = json.dumps(body, separators=(",", ":"), allow_nan=False)
        registry.send(reply_sock, encode_message(f"/{state.mixer_name}/set/{CONFIG_PATH}", [text]))
    log(f"    [{via}] config sent ({len(text)} bytes, {len(body['values'])} value(s))")

MODEL = Model()  # what the mixer has: filled from BACKENDS in main() (build_model)


def build_model(backends, system_settings):
    """The parameter model from each backend's own description."""
    model = Model(system=dict(system_settings))
    for backend in backends.values():
        zone_spec, modules = backend.describe()
        model.add_zone(backend.zone, zone_spec, modules)
    return model


def current_value(param, state):
    """A parameter's value: stored, else its module's default (state is
    sparse: never-set parameters of a new zone aren't in the file). A
    read-only setting is never stored, so its value is its default."""
    if param.path == "system/deviceName":
        return state.mixer_name
    value = state.get(param.path, default=None)
    return param.spec.default_value() if value is None else value


def group_members(zone, index, state):
    """The channels of `zone` in the same virtual group as channel `index`
    (str), in index order, itself included; [index] when it isn't grouped
    or the zone has no vgroup (the matrices: crosspoints never link)."""
    spec = MODEL.zones.get(zone)
    if spec is None or "vgroup" not in spec.modules:
        return [index]
    group = state.get(f"{zone}/{index}/vgroup", default=0)
    if not group:
        return [index]
    return [i for i in spec.indices() if state.get(f"{zone}/{i}/vgroup", default=0) == group]


def link_targets(param, state):
    """Every parameter a set of `param` applies to (standard "Virtual
    groups"): `param` first, then the same module on the other members of
    its channel's group, in index order. Only modules marked linked, only on
    channels: matrix crosspoints never link, so grouped channels can still
    be routed independently (user, 2026-10-08)."""
    if not param.spec.linked:
        return [param]
    if is_pool(param.zone):
        return [param] + [Param(param.zone, s, param.module, param.spec)
                          for s in pool_link_slots(param.zone, param.index, state)]
    others = [ix for ix in group_members(param.zone, param.index, state) if ix != param.index]
    return [param] + [Param(param.zone, ix, param.module, param.spec) for ix in others]


def is_pool(zone):
    return isinstance(BACKENDS.get(zone), PoolBackend)


def pool_link_slots(typ, slot, state):
    """Inserts and virtual groups (proposal 12.6, rule 3): a processor's
    parameter on a slot that a grouped channel holds at position p also goes
    to the slot at position p of every other member with the same type there
    (member index order). [] otherwise."""
    owner = INSERTS.owner.get((typ, int(slot))) if INSERTS is not None else None
    if owner is None:
        return []
    zone, ch, pos = owner
    out = []
    for m in group_members(zone, str(ch), state):
        if int(m) == ch:
            continue
        chain = INSERTS.chain(zone, m)
        if pos < len(chain) and chain[pos][0] == typ:
            out.append(str(chain[pos][1]))
    return out


def free_slot_refusal(param):
    """A pool zone's parameter on a slot no channel holds (the user's Q3,
    2026-10-31): the reason, else None."""
    if is_pool(param.zone) and INSERTS is not None and not INSERTS.is_used(param.zone, param.index):
        return f"{param.zone}:{param.index} isn't inserted on any channel"
    return None


def apply_set(tail, value, state, registry, reply, via):
    """The one path every set takes (TCP and UDP): resolve the path against
    the model, apply the module's value rules, hand the value to its zone's
    backend, store, then broadcast the confirmation (the echo). Any refusal
    goes back to the requester as an error reply (amendment G); clamping is
    not a refusal. All of it under the ordering lock (re-entrant), so the
    model it resolves against can't change midway (Phase 15: the channel
    counts replace it)."""
    with registry.lock:          # resolve, apply, store and echo as one step (ClientRegistry)
        try:
            param = MODEL.resolve(tail)
        except Refused as r:
            return send_error(reply, state, r.path, r.reason, via)
        if param.spec.read_only:
            return send_error(reply, state, param.path, f"{param.path} is read-only", via)
        applied, why = param.spec.apply(value)
        if why is not None:
            return send_error(reply, state, param.path, why, via)
        conflict = state.check(param.path)
        if conflict is not None:     # only an old, hand-edited state file can do this
            return send_error(reply, state, param.path, f"can't store: {conflict}", via)
        if param.zone == SYSTEM_ZONE and param.index in COUNT_SETTINGS:
            return set_count(param, applied, state, registry, via)
        if param.zone == SYSTEM_ZONE and param.index == TIMECODE_SETTING:
            return set_timecode_source(param, applied, state, registry, via)
        if param.module == INSERTS_MODULE:
            return set_inserts(param, applied, state, registry, reply, via)
        why = free_slot_refusal(param)
        if why is not None:
            return send_error(reply, state, param.path, why, via)
        backend = BACKENDS.get(param.zone)
        # a virtual group's members (Phase 14), then a destination's previous holder (Phase 15)
        targets = [(t, applied) for t in link_targets(param, state)]
        targets += [(Param(param.zone, ix, param.module, param.spec), 0.0)
                    for ix in destination_holders(param, applied, state)]
        if len(targets) == 1:
            if backend is not None:
                applied = backend.apply(param.index, param.module, applied)
            state.set(param.path, applied)
            registry.broadcast(encode_message(f"/{state.mixer_name}/set/{param.path}", [applied]))
        else:                    # one push (one COMMIT) for every target
            changes = {(t.index, t.module): v for t, v in targets}
            got = backend.apply_many(changes) if backend is not None else changes
            stored = {t.path: got[(t.index, t.module)] for t, _v in targets}
            rejected = state.set_many(stored)
            for t, _v in targets:    # the requested parameter first (app D44), then the others
                if t.path in rejected:
                    log(f"    [{via}] could not store {t.path}: {rejected[t.path]}")
                    continue
                if MODEL.zones[t.zone].index(t.index) is None:
                    continue     # a hidden channel (Phase 15): no controller has it
                registry.broadcast(encode_message(f"/{state.mixer_name}/set/{t.path}",
                                                  [stored[t.path]]))
            applied = stored[param.path]
        after_set(param, state)
    if VERBOSE:
        log(f"    [{via}] SET {param.path} = {applied!r}"
            + (f" (+{len(targets) - 1} more)" if len(targets) > 1 else ""))


def after_set(param, state):
    """What a stored set changes beyond its own parameter
    (docs/dynamics_proposal_2026-11-22.md sec. 11.2): a key (dyn_key) is an
    entry of the router's KEY table (a COMMIT, no dip); a channel's virtual
    group decides which linked slots share a detector."""
    if INSERTS is None:
        return
    if param.module == "dyn_key":
        if WORKER is not None:
            WORKER.submit([("tables", INSERTS.tables()), ("settle",)], state)
    elif param.module == "vgroup":
        refresh_links(state)


def refresh_links(state):
    """Every slot in use of a linked pool type gets its link id again (a
    driver writes only what changed)."""
    for t, ptype in INSERTS.pools.items():
        b = BACKENDS.get(t)
        if ptype.links and isinstance(b, PoolBackend) and b.driver is not None:
            used = [s for s in range(ptype.slots) if INSERTS.is_used(t, s) and s not in b.pending]
            b.write_hw({s: b.params_of(s, state) for s in used})


def set_inserts(param, text, state, registry, reply, via):
    """A set of <channel zone>/<ch>/inserts (LF8; spec: docs/
    inserts_controller_spec_2026-10-31.md), under the ordering lock:
    resolve it for the channel's virtual group (mixer_inserts: all members
    or nothing; a refusal is an error reply and changes nothing), store the
    new chains and the slots' parameters (new slots: the requester's at that
    position, or the identity; freed slots: back to the identity), echo, and
    hand the hardware an edit plan (the worker runs it outside the lock)."""
    zone, ch = param.zone, int(param.index)
    members = group_members(zone, param.index, state)
    try:
        res = INSERTS.resolve(zone, ch, text, members)
    except InsertRefused as e:
        return send_error(reply, state, param.path, str(e), via)
    INSERTS.commit(res)

    stored = {}
    for (z, m), chain in res.chains.items():
        stored[f"{z}/{m}/{INSERTS_MODULE}"] = mixer_inserts.fmt(chain)
    param_paths = []                     # echo order: new slots, then changed kept ones
    for t, s in res.added:
        src = res.copies.get((t, s))
        values = (BACKENDS[t].params_of(src[1], state) if src is not None and src not in res.added
                  else dict(BACKENDS[t].ptype.identity))
        for module, v in values.items():
            stored[f"{t}/{s}/{module}"] = v
            param_paths.append(f"{t}/{s}/{module}")
    for target, src in res.copies.items():
        if target in res.added:
            continue
        t = target[0]
        values = BACKENDS[t].params_of(src[1], state)
        old = BACKENDS[t].params_of(target[1], state)
        for module, v in values.items():
            if v != old[module]:
                stored[f"{t}/{target[1]}/{module}"] = v
                param_paths.append(f"{t}/{target[1]}/{module}")
    for t, s in res.freed:
        for module, v in BACKENDS[t].ptype.identity.items():
            stored.setdefault(f"{t}/{s}/{module}", v)
    if WORKER is not None:
        for t, s in res.added:
            BACKENDS[t].pending.add(s)
    for p, why in state.set_many(stored).items():
        log(f"    [{via}] could not store {p}: {why}")

    def echo(path):
        registry.broadcast(encode_message(f"/{state.mixer_name}/set/{path}", [state.get(path, default="")]))

    echo(param.path)                     # the requested channel first (always: the confirmation)
    for (z, m), chain in res.chains.items():
        if m != ch and chain != res.old[(z, m)] and MODEL.zones[z].index(str(m)) is not None:
            echo(f"{z}/{m}/{INSERTS_MODULE}")
    for p in param_paths:
        echo(p)
    plan = INSERTS.plan(res)
    if WORKER is not None:
        WORKER.submit(plan, state)
    if VERBOSE:
        log(f"    [{via}] SET {param.path} = {mixer_inserts.fmt(res.chains[(zone, ch)])!r}"
            f" ({len(res.chains)} channel(s), +{len(res.added)} -{len(res.freed)} slot(s); "
            f"plan {[s[0] for s in plan]})")


def destination_holders(param, value, state):
    """Standard "I/O patch": an I/O output belongs to at most one output
    channel. The channels (indices, hidden ones included) that hold the
    destination `param` is being set to, and so lose it; [] for anything
    else, or None (0)."""
    if param.zone != "outputChannel" or param.module != PATCH_MODULES["outputChannel"] or not value:
        return []
    backend = BACKENDS.get(param.zone)
    return [str(ch) for ch in range(backend.n)
            if str(ch) != param.index
            and same_output(state.get(f"{param.zone}/{ch}/{param.module}", default=0.0), value)]


def same_output(a, b):
    """Two destinations that are one I/O output: the same endpoint, or two
    endpoints on the same port now (D2, DQ1: every listener of the board's
    one AVB talker stream hears the same 8 ports, so "Mac · In 3" and
    "Speaker · In 3" are one output)."""
    if not a or not b:
        return False
    if a == b:
        return True
    pa = device_port(a)
    return pa != 0 and pa == device_port(b)


def set_count(param, applied, state, registry, via):
    """A channel count (standard "Channel counts"), under the ordering lock:
    store it; if it changed, show the new topology (hidden channels silent,
    the model rebuilt); echo the set to every controller; then, if it
    changed, config/changed (standard "Config changed")."""
    old = current_value(param, state)
    state.set(param.path, applied)
    changed = applied != old
    if changed:
        apply_topology(counts_of(state, MODEL.system), state)
    registry.broadcast(encode_message(f"/{state.mixer_name}/set/{param.path}", [applied]))
    if changed:
        registry.broadcast(encode_message(f"/{state.mixer_name}/{CONFIG_CHANGED}", []))
        log(f"    [{via}] {param.path} = {int(applied)}: topology "
            + ", ".join(f"{z} {s.count if s.kind == 'channels' else f'{s.rows}x{s.cols}'}"
                        for z, s in MODEL.zones.items()))


def set_timecode_source(param, applied, state, registry, via):
    """The timecode source (standard "Timecode"), under the ordering lock:
    store it, point the decoder at it if it changed, echo to every controller."""
    old = current_value(param, state)
    state.set(param.path, applied)
    if applied != old:
        TIMECODE.select(device_port(applied))
        log(f"    [{via}] timecode source = endpoint {int(applied)} (port {device_port(applied)})")
    registry.broadcast(encode_message(f"/{state.mixer_name}/set/{param.path}", [applied]))


def handle_devicename_change(new_name, state, registry, reply, via):
    """A rename. Accepted: broadcast under the old name, then the new name
    applies (the alias keeps working). Refused (D33 rules): the sender alone
    gets the name that stands, then an error reply (D38); nobody else hears
    anything."""
    with registry.lock:          # the name read, the confirmation and the rename are one step
        old_name = state.mixer_name
        why = name_problem(new_name)
        if why is not None:
            if reply is not None:
                reply(encode_message(f"/{old_name}/set/{DEVICE_NAME_KEY}", [old_name]))
            send_error(reply, state, DEVICE_NAME_KEY, why, via)
            return
        registry.broadcast(encode_message(f"/{old_name}/set/{DEVICE_NAME_KEY}", [new_name]))
        state.rename(new_name)
    ADVERTISER.advertise(new_name)   # outside the lock: may write a file and restart a service
    log(f"    *** [{via}] device name changed: {old_name!r} -> {new_name!r}. "
          f"Address root is now /{new_name}/ (and /{ALIAS}/); /{old_name}/ is ignored. ***")


def handle_set(tail, args, state, registry, reply, via):
    """Every set, TCP and UDP. reply sends to the requester (TCP), or is None
    (UDP, which never replies)."""
    if not args:
        path = "/".join(split_path(tail) or ())
        return send_error(reply, state, path, "set needs a value", via)
    if len(args) > 1:
        log(f"    [{via}] set for {tail!r} carried {len(args)} args, using the first")
    value = args[0]

    if is_device_name(tail):
        handle_devicename_change(value, state, registry, reply, via)
        return

    apply_set(tail, value, state, registry, reply, via)


def handle_get(tail, state, reply, via):
    """A get: the value as a set, to the requester only; an unknown path is
    an error reply (no more 0.0 for a parameter the mixer doesn't have)."""
    try:
        param = MODEL.resolve(tail)
    except Refused as r:
        return send_error(reply, state, r.path, r.reason, via)
    why = free_slot_refusal(param)
    if why is not None:
        return send_error(reply, state, param.path, why, via)
    value = current_value(param, state)
    if VERBOSE:
        log(f"    [{via}] GET {param.path} -> {value!r}")
    reply(encode_message(f"/{state.mixer_name}/set/{param.path}", [value]))


def handle_tcp_message(msg, state, registry, reply_sock, via):
    kind, tail = split_after_mixer_name(msg.address, state.mixer_name)
    if kind is None:
        log(f"    [{via}] ignoring message under unknown root: {msg.address!r} "
              f"(currently listening as {state.mixer_name!r})")
        return
    reply = lambda packet: registry.send(reply_sock, packet)  # noqa: E731
    if kind == "set":
        handle_set(tail, msg.args, state, registry, reply, via)
    elif kind == "get" and "/".join(split_path(tail) or ()) == CONFIG_PATH:
        reply_config(state, registry, reply_sock, via)
    elif kind == "get":
        handle_get(tail, state, reply, via)
    elif kind == "ping" and not tail:
        handle_ping(msg.args, state, reply, via)
    elif kind == "meter" and "/".join(split_path(tail) or ()) == "subscribe":
        handle_meter_subscribe(msg.args, state, reply, reply_sock, via)
    elif kind == "timecode" and TIMECODE is not None and "/".join(split_path(tail) or ()) == "subscribe":
        handle_timecode_subscribe(msg.args, state, reply, reply_sock, via)
    elif kind == "snapshot":
        handle_snapshot(tail, msg.args, state, registry, reply, via)
    elif kind == "device":
        handle_device(tail, msg.args, state, registry, reply, via)
    elif kind == "sim" and isinstance(DEVICE_SOURCE, mixer_devices.SimDevices):
        handle_sim(tail, msg.args, state, registry, reply, via)
    else:
        log(f"    [{via}] ignoring unknown command kind {kind!r} in {msg.address!r}")


def handle_ping(args, state, reply, via):
    """Amendment H (F7): /<name>/ping <token:int> -> /<name>/pong <token:int>,
    the same token, to the sender. Anything but one int token is ignored, as
    the mock does (a ping is optional; no error reply)."""
    if len(args) != 1 or not isinstance(args[0], int) or isinstance(args[0], bool):
        log(f"    [{via}] ping without one int token {args!r}; ignored")
        return
    reply(encode_message(f"/{state.mixer_name}/pong", [args[0]]))


METER_PATH = "meter/subscribe"
METER_HUB = None   # mixer_meters.MeterHub, or None: this mixer has no meters (main)


def handle_meter_subscribe(args, state, reply, conn, via):
    """Standard "Metering" (F4): /<name>/meter/subscribe <port> <rateHz>
    <zoneMask>, three integers (OSC i, or f with an integral value); port
    1..65535; rate clamped 1..120; mask bits for zones the mixer doesn't meter
    are ignored; mask 0 unsubscribes. The stream goes to the TCP peer's address.
    Anything else is refused with an error reply (TCP only: UDP never gets
    here)."""
    def as_int(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, float) and math.isfinite(v) and v.is_integer():
            return int(v)
        return None

    if METER_HUB is None:
        return send_error(reply, state, METER_PATH, "this mixer has no meters", via)
    ints = [as_int(v) for v in args]
    if len(args) != 3 or any(v is None for v in ints):
        return send_error(reply, state, METER_PATH,
                          "needs three integers: port, rateHz, zoneMask", via)
    port, rate, mask = ints
    if not 1 <= port <= 65535:
        return send_error(reply, state, METER_PATH, f"port {port} outside 1..65535", via)
    rate = max(mixer_meters.RATE_MIN, min(mixer_meters.RATE_MAX, rate))
    try:
        ip = conn.getpeername()[0]
    except OSError:
        return
    METER_HUB.subscribe(conn, ip, port, rate, mixer_meters.zones_from_mask(mask, METER_HUB.available))


def handle_timecode_subscribe(args, state, reply, conn, via):
    """Standard "Timecode": /<name>/timecode/subscribe <port>, one integer (OSC
    i, or f with an integral value), 1..65535; 0 unsubscribes. The stream goes
    to the TCP peer's address. Anything else gets an error reply."""
    port = args[0] if len(args) == 1 else None
    if isinstance(port, float) and math.isfinite(port) and port.is_integer():
        port = int(port)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        return send_error(reply, state, TIMECODE_PATH, "needs one integer: the UDP port, 0 to unsubscribe", via)
    try:
        ip = conn.getpeername()[0]
    except OSError:
        return
    TIMECODE.subscribe(conn, ip, port)


SNAPSHOTS = None   # mixer_snapshots.SnapshotStore (main)


def live_values(state):
    """Every parameter but system/*, at its current value: what a snapshot
    holds. A free slot's parameters aren't parameters anyone has (LF8)."""
    return {p.path: current_value(p, state) for p in MODEL.params()
            if p.zone != SYSTEM_ZONE and free_slot_refusal(p) is None}


def recalled_chains(fitted, state):
    """LF8: every channel's chain after a recall (the snapshot's `inserts`,
    else the current one): ({(zone, ch): chain}, None), or (None, reason) if
    they can't all hold (an entry without a slot, a slot twice, too many)."""
    chains = {}
    for zone in LEVEL_ZONES:
        for ch in range(BACKENDS[zone].n):
            path = f"{zone}/{ch}/{INSERTS_MODULE}"
            text = fitted[path][1] if path in fitted else mixer_inserts.fmt(INSERTS.chain(zone, ch))
            try:
                entries = mixer_inserts.parse(text, INSERTS.pools, INSERTS.k)
            except InsertRefused as e:
                return None, f"{path}: {e}"
            if any(s is None for _t, s in entries):
                return None, f"{path}: a snapshot's inserts must name their slots"
            if entries:
                chains[(zone, ch)] = entries
    seen = {}
    for key, chain in chains.items():
        for x in chain:
            if x in seen:
                return None, (f"{x[0]}:{x[1]} is on both {seen[x][0]}/{seen[x][1]} and "
                              f"{key[0]}/{key[1]}")
            seen[x] = key
    return chains, None


def snapshot_of(state, name, auto=False):
    zones = {zone: spec.describe() for zone, spec in MODEL.zones.items()}
    return mixer_snapshots.make_snapshot(name, live_values(state), zones, state.mixer_name,
                                         FIRMWARE, auto=auto)


def snapshot_list_message(state):
    return encode_message(f"/{state.mixer_name}/snapshot/list",
                          [json.dumps(SNAPSHOTS.list(), separators=(",", ":"))])


def fit_snapshot(doc):
    """A snapshot's entries against this mixer: ({path: (Param, applied)},
    skipped, None), or (None, None, reason) if any entry the mixer has holds a
    value its module refuses (a wrong kind, an enum outside its options): then
    nothing may be applied. Entries the mixer doesn't have are skipped and
    counted; system/* entries are ignored (the name stays with the device)."""
    fitted, skipped = {}, 0
    for path, value in doc["values"].items():
        if path.split("/", 1)[0] == SYSTEM_ZONE:
            continue
        try:
            param = MODEL.resolve(path)
        except Refused:
            skipped += 1
            continue
        applied, why = param.spec.apply(value)
        if why is not None and param.module in PATCH_MODULES.values() and isinstance(value, (int, float)):
            applied, why = 0.0, None     # D1: an endpoint this mixer doesn't know (forgotten, another mixer's)
            skipped += 1
        if why is not None:
            return None, None, f"{param.path}: {why}"
        fitted[param.path] = (param, applied)
    if INSERTS is not None:          # LF8: the chains must hold together; free slots' values go
        chains, why = recalled_chains(fitted, state=None)
        if why is not None:
            return None, None, why
        used = {x for chain in chains.values() for x in chain}
        for path in [p for p, (prm, _v) in fitted.items() if is_pool(prm.zone)]:
            prm = fitted[path][0]
            if (prm.zone, int(prm.index)) not in used:
                del fitted[path]
    return fitted, skipped, None


def recall_snapshot(fitted, skipped, label, state, registry, via):
    """Standard "Snapshots", recall steps 3-6, under the ordering lock: save
    the live state as AUTO_NAME (the undo point), push every changed value
    with one COMMIT per window, store, broadcast a set per changed value, then
    snapshot/loaded. Parameters the snapshot doesn't mention are untouched."""
    with registry.lock:
        try:
            SNAPSHOTS.write(snapshot_of(state, mixer_snapshots.AUTO_NAME, auto=True))
        except (mixer_snapshots.SnapshotRefused, OSError) as e:
            log(f"    [{via}] could not save '{mixer_snapshots.AUTO_NAME}' ({e}); recalling anyway")
        by_zone = {}
        for param, value in fitted.values():
            if value != current_value(param, state):
                by_zone.setdefault(param.zone, {})[(param.index, param.module)] = value
        recall_destinations(by_zone, state)
        ins_plan, freed_fix = recall_inserts(fitted, state)
        stored = {}
        for zone, changes in by_zone.items():
            backend = BACKENDS.get(zone)
            if isinstance(backend, PoolBackend):     # a recall switches EQ types at once (Q2)
                applied = backend.apply_many(changes, direct=True)
            else:
                applied = backend.apply_many(changes) if backend is not None else dict(changes)
            for (index, module), value in applied.items():
                stored[f"{zone}/{index}/{module}"] = value
        rejected = state.set_many(stored) if stored else {}
        for path, why in rejected.items():
            log(f"    [{via}] could not store {path}: {why}")
        if freed_fix:
            state.set_many(freed_fix)    # slots no longer in use: back to identity, unannounced
        if ins_plan is not None and WORKER is not None:
            WORKER.submit(ins_plan, state)
        for path, value in stored.items():
            zone, index, _module = path.split("/")
            if path not in rejected and MODEL.zones[zone].index(index) is not None:
                registry.broadcast(encode_message(f"/{state.mixer_name}/set/{path}", [value]))
        registry.broadcast(encode_message(f"/{state.mixer_name}/snapshot/loaded",
                                          [label, len(fitted), skipped]))
    log(f"    [{via}] snapshot {label!r} recalled: {len(fitted)} applied, "
        f"{len(stored)} changed, {skipped} skipped")


def recall_inserts(fitted, state):
    """LF8: a recall's chains into INSERTS (fit_snapshot checked they hold).
    Returns (the hardware plan or None, {freed slot parameter: identity}).
    A recall changes the mix at once anyway, so no fades or dips: the tables
    in one COMMIT, then every slot in use gets its stored parameters."""
    if INSERTS is None:
        return None, {}
    chains, _why = recalled_chains(fitted, state)
    before = set(INSERTS.owner)
    for zone, ch in list(INSERTS.chains):
        INSERTS.set_chain(zone, ch, [])
    for (zone, ch), chain in chains.items():
        INSERTS.set_chain(zone, ch, chain)
    freed = sorted(before - set(INSERTS.owner))
    fix = {f"{t}/{s}/{m}": v for t, s in freed for m, v in BACKENDS[t].ptype.identity.items()}
    plan = [("tables", INSERTS.tables()), ("settle",), ("params", sorted(INSERTS.owner)),
            ("freed", freed)]
    return plan, fix


def recall_destinations(by_zone, state):
    """Phase 15 (standard "I/O patch"): a recall's destinations, taken in
    index order like a run of sets, so an I/O output still ends up with at
    most one output channel: the later channel keeps it, the others (hidden
    ones included) become None. Rewrites by_zone['outputChannel'] in place."""
    backend = BACKENDS.get("outputChannel")
    changes = by_zone.get("outputChannel")
    if backend is None or backend.patch is None or not changes:
        return
    pm = backend.patch.module
    current = {str(ch): state.get(f"outputChannel/{ch}/{pm}", default=0.0) for ch in range(backend.n)}
    final = dict(current)
    for (index, module), value in sorted(changes.items(), key=lambda kv: int(kv[0][0])):
        if module != pm:
            continue
        final[index] = value
        if value:
            for other, held in final.items():
                if other != index and same_output(held, value):
                    final[other] = 0.0
    for index, value in final.items():
        if value != current[index]:
            changes[(index, pm)] = value
        else:                        # e.g. set by the snapshot, then taken by a later channel
            changes.pop((index, pm), None)


def handle_snapshot(tail, args, state, registry, reply, via):
    """Standard "Snapshots" (TCP only): list, save, load, delete, fetch,
    apply, store. Every refusal is an error reply on snapshot/<request> and
    changes nothing."""
    request = "/".join(split_path(tail) or ())
    path = f"snapshot/{request}"

    def refuse(reason):
        send_error(reply, state, path, reason, via)

    def text_arg(v):   # a string, or a blob of UTF-8 (as the config may travel)
        if isinstance(v, str):
            return v
        if isinstance(v, (bytes, bytearray)):
            try:
                return bytes(v).decode("utf-8")
            except UnicodeDecodeError:
                return None
        return None

    texts = [text_arg(a) for a in args]
    if SNAPSHOTS is None:
        return refuse("this mixer has no snapshots")

    if request == "list":
        if args:
            return refuse("list takes no arguments")
        return reply(snapshot_list_message(state))

    if request == "fetch":
        if not args:
            with registry.lock:      # ordered with the broadcasts, like the config reply
                text = mixer_snapshots.encode(snapshot_of(state, ""))
                reply(encode_message(f"/{state.mixer_name}/snapshot/data", ["", text]))
            return
        if len(args) != 1 or texts[0] is None:
            return refuse("fetch takes nothing (the live state) or a snapshot name")
        try:
            text = SNAPSHOTS.read(texts[0])
        except KeyError:
            return refuse(f"no snapshot named {texts[0]!r}")
        return reply(encode_message(f"/{state.mixer_name}/snapshot/data", [texts[0], text]))

    if request in ("save", "load", "delete"):
        if len(args) != 1 or texts[0] is None:
            return refuse(f"{request} needs a snapshot name")
        name = texts[0]
        if request == "save":
            why = mixer_snapshots.name_problem(name)
            if why is not None:
                return refuse(why)
            with registry.lock:      # the values read, the file written and the list broadcast as one step
                try:
                    SNAPSHOTS.write(snapshot_of(state, name))
                except mixer_snapshots.SnapshotRefused as e:
                    return refuse(str(e))
                except OSError as e:
                    return refuse(f"could not write the snapshot ({e})")
                registry.broadcast(snapshot_list_message(state))
            log(f"    [{via}] snapshot {name!r} saved")
            return
        if request == "delete":
            with registry.lock:
                try:
                    SNAPSHOTS.delete(name)
                except KeyError:
                    return refuse(f"no snapshot named {name!r}")
                except OSError as e:
                    return refuse(f"could not delete the snapshot ({e})")
                registry.broadcast(snapshot_list_message(state))
            log(f"    [{via}] snapshot {name!r} deleted")
            return
        try:                         # load
            text = SNAPSHOTS.read(name)
        except KeyError:
            return refuse(f"no snapshot named {name!r}")
        except OSError as e:
            return refuse(f"could not read the snapshot ({e})")
        doc, why = mixer_snapshots.parse(text)
        if doc is None:
            return refuse(f"the stored snapshot is not valid: {why}")
        fitted, skipped, why = fit_snapshot(doc)
        if why is not None:
            return refuse(why)
        return recall_snapshot(fitted, skipped, name, state, registry, via)

    if request == "apply":
        if len(args) != 1 or texts[0] is None:
            return refuse("apply needs the snapshot JSON as a string")
        doc, why = mixer_snapshots.parse(texts[0])
        if doc is None:
            return refuse(why)
        fitted, skipped, why = fit_snapshot(doc)
        if why is not None:
            return refuse(why)
        label = doc.get("name") if isinstance(doc.get("name"), str) else ""
        return recall_snapshot(fitted, skipped, label, state, registry, via)

    if request == "store":
        if len(args) != 2 or None in texts:
            return refuse("store needs a snapshot name and the snapshot JSON as strings")
        name, text = texts
        why = mixer_snapshots.name_problem(name)
        if why is not None:
            return refuse(why)
        doc, why = mixer_snapshots.parse(text)
        if doc is None:
            return refuse(why)
        _fitted, _skipped, why = fit_snapshot(doc)    # the same checks a recall makes
        if why is not None:
            return refuse(why)
        doc = dict(doc, name=name)
        doc.pop("auto", None)
        if not isinstance(doc.get("savedAt"), str):
            doc["savedAt"] = mixer_snapshots.utc_now()
        with registry.lock:
            try:
                SNAPSHOTS.write(doc)
            except mixer_snapshots.SnapshotRefused as e:
                return refuse(str(e))
            except OSError as e:
                return refuse(f"could not write the snapshot ({e})")
            registry.broadcast(snapshot_list_message(state))
        log(f"    [{via}] snapshot {name!r} stored (uploaded)")
        return

    refuse(f"unknown snapshot request {request!r}")


# ----- devices and endpoints (D1: docs/discovery_proposal_2026-12-15.md 13.5) -----

DEVICES = None           # mixer_devices.DeviceTable, with the patch (main)
DEVICE_SOURCE = None     # where devd's reports come from: FileDevices (board), SimDevices
DEVICES_BRANCH = "devices"   # the table's place in the state tree
DEVICE_POLL_S = 0.5      # how often the report is looked at (as the AVB engine its table)
LAST_IN_USE = None       # what devd was last told is routed


def load_devices(state):
    """The device table from the state. A state without one is from before
    D1: its sources, destinations and timecode source were port numbers, and
    aren't converted (proposal sec. 5): they are cleared, so the mixer starts
    unpatched, as a new image always has."""
    stored = state.get_branch(DEVICES_BRANCH)
    table = mixer_devices.DeviceTable(stored, log=log)
    if stored is None:
        stale = {}
        for zone, module in PATCH_MODULES.items():
            for ch in range(BACKENDS[zone].n):
                path = f"{zone}/{ch}/{module}"
                if state.get(path, default=0.0) != 0.0:
                    stale[path] = 0.0
        if state.get(f"{SYSTEM_ZONE}/{TIMECODE_SETTING}", default=0.0) != 0.0:
            stale[f"{SYSTEM_ZONE}/{TIMECODE_SETTING}"] = 0.0
        if stale:
            state.set_many(stale)
            log(f"Devices: a state from before D1; its {len(stale)} patch entr{'y' if len(stale) == 1 else 'ies'} "
                f"(port numbers) cleared, not converted")
        state.set_branch(DEVICES_BRANCH, table.stored())
    return table


def refresh_device_model():
    """The patch modules' and the timecode source's options from the device
    table, and the model rebuilt from them. Under the ordering lock (or
    before the server runs)."""
    global MODEL
    for zone, key in (("inputChannel", "inputs"), ("outputChannel", "outputs")):
        b = BACKENDS.get(zone)
        if isinstance(b, GainBackend) and b.patch is not None:
            b.patch.set_options(DEVICES.options(key))
    system = dict(MODEL.system)
    if TIMECODE_SETTING in system:
        system[TIMECODE_SETTING] = timecode_spec()
    MODEL = build_model(BACKENDS, system)


def push_device_ports(state):
    """Every patch entry and the timecode source again, at the ports the endpoints have now."""
    for zone in PATCH_MODULES:
        BACKENDS[zone].push_patch(state)
    if TIMECODE is not None:
        TIMECODE.select(device_port(state.get(f"{SYSTEM_ZONE}/{TIMECODE_SETTING}", default=0.0)))


def device_changes(changed, state, registry):
    """After DEVICES changed: (config, ports, table) as DeviceTable.update
    gives them. Under the ordering lock."""
    config, ports, table = changed
    if table:
        state.set_branch(DEVICES_BRANCH, DEVICES.stored())
    if config:
        refresh_device_model()
    if ports:
        push_device_ports(state)
    if config:
        registry.broadcast(encode_message(f"/{state.mixer_name}/{CONFIG_CHANGED}", []))
        log("Devices: " + "; ".join(f"{d['id']} {d['state'] if d['supported'] else 'unsupported'}"
                                    + (f" ({d['room']})" if d.get("room", "ok") != "ok" else "")
                                    for d in DEVICES.config()))


def routed_endpoints(state):
    """The endpoints something routes: a shown channel's source or
    destination, the timecode source."""
    used = set()
    for zone, module in PATCH_MODULES.items():
        b = BACKENDS[zone]
        used |= {int(state.get(f"{zone}/{ch}/{module}", default=0.0)) for ch in range(b.count)}
    if TIMECODE is not None:
        used.add(int(state.get(f"{SYSTEM_ZONE}/{TIMECODE_SETTING}", default=0.0)))
    used.discard(0)
    return used


def tell_in_use(state, force=False):
    """devd's 'in-use' (the whole set: a device it may not move), when it
    changed or with force (a new report: devd may have restarted)."""
    global LAST_IN_USE
    ids = DEVICES.in_use(routed_endpoints(state))
    if force or ids != LAST_IN_USE:
        DEVICE_SOURCE.in_use(ids)
        LAST_IN_USE = ids


def poll_devices(state, registry):
    """One look at devd's report: the table, the patch and the config follow
    it; devd hears what is routed."""
    fresh, report = DEVICE_SOURCE.read()
    with registry.lock:
        if fresh:
            device_changes(DEVICES.update(report), state, registry)
        tell_in_use(state, force=fresh)


def device_loop(state, registry):
    while True:
        time.sleep(DEVICE_POLL_S)
        try:
            poll_devices(state, registry)
        except Exception as e:       # a bad report must never stop the mixer
            log(f"Devices: {e.__class__.__name__}: {e}")


def endpoint_arg(v):
    """An endpoint number from an OSC int or a whole float, else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int) or (isinstance(v, float) and math.isfinite(v) and v == int(v)):
        return int(v)
    return None


def handle_device(tail, args, state, registry, reply, via):
    """/<name>/device/alias "<id>" "<text>", /device/label <endpoint> "<text>",
    /device/forget "<id>" (standard "Devices"): echoed to every controller
    like a set, then config/changed; refused with an error reply."""
    verb = "/".join(split_path(tail) or ())
    path = f"device/{verb}"
    if DEVICES is None:
        return send_error(reply, state, path, "this mixer has no devices (no I/O patch)", via)
    with registry.lock:
        if verb == "alias" and len(args) == 2 and isinstance(args[0], str):
            why = DEVICES.alias(args[0], args[1])
            echo = [args[0], args[1]]
        elif verb == "label" and len(args) == 2 and endpoint_arg(args[0]) is not None:
            why = DEVICES.label(endpoint_arg(args[0]), args[1])
            echo = [endpoint_arg(args[0]), args[1]]
        elif verb == "forget" and len(args) == 1 and isinstance(args[0], str):
            return forget_device(args[0], state, registry, reply, via)
        elif verb in ("connect", "disconnect"):
            return connect_device(verb, args, state, registry, reply, via)
        elif verb in ("alias", "label", "forget"):
            return send_error(reply, state, path, "wrong arguments: alias \"<id>\" \"<text>\", "
                              "label <endpoint> \"<text>\", forget \"<id>\"", via)
        else:
            return send_error(reply, state, path, f"no device command {verb!r}", via)
        if why is not None:
            return send_error(reply, state, path, why, via)
        state.set_branch(DEVICES_BRANCH, DEVICES.stored())
        refresh_device_model()
        registry.broadcast(encode_message(f"/{state.mixer_name}/{path}", echo))
        registry.broadcast(encode_message(f"/{state.mixer_name}/{CONFIG_CHANGED}", []))
    log(f"    [{via}] {path} {echo[0]!r} = {echo[1]!r}")


def connect_device(verb, args, state, registry, reply, via):
    """device/connect "<id>" "input"|"output" <stream> ["take"] and
    device/disconnect "<id>" "input"|"output" <stream> (D2, standard
    "Devices"), under the ordering lock: an AVB stream to or from the
    board. Checked here (with the reason), echoed to every controller, then
    devd does it; the config/changed comes with devd's next report."""
    path = f"device/{verb}"
    take = verb == "connect" and len(args) == 4 and args[3] == "take"
    stream = endpoint_arg(args[2]) if len(args) >= 3 else None
    if len(args) != 3 + take or not isinstance(args[0], str) or args[1] not in ("input", "output") \
            or stream is None or stream < 0:
        return send_error(reply, state, path, f'wrong arguments: {verb} "<id>" "input"|"output" <stream>'
                          + (' ["take"]' if verb == "connect" else ""), via)
    ident, side = args[0], args[1]
    why = DEVICES.connect_refusal(verb, ident, side, stream, routed_endpoints(state), take=take)
    if why is None:
        why = DEVICE_SOURCE.connect(verb, ident, side, stream, take=take)
    if why is not None:
        return send_error(reply, state, path, why, via)
    echo = [ident, side, stream] + (["take"] if take else [])
    registry.broadcast(encode_message(f"/{state.mixer_name}/{path}", echo))
    log(f"    [{via}] {path} {' '.join(map(str, echo))}")
    if isinstance(DEVICE_SOURCE, mixer_devices.SimDevices):
        poll_devices(state, registry)               # done at once: the config/changed now


def forget_device(ident, state, registry, reply, via):
    """device/forget, under the ordering lock: drop a missing device and its
    endpoints; whatever routed them goes to None (echoed); devd forgets the
    ports it held for it."""
    dropped, why = DEVICES.forget(ident)
    if why is not None:
        return send_error(reply, state, "device/forget", why, via)
    registry.broadcast(encode_message(f"/{state.mixer_name}/device/forget", [ident]))
    for zone, module in PATCH_MODULES.items():
        b = BACKENDS[zone]
        cleared = {(str(ch), module): 0.0 for ch in range(b.n)
                   if int(state.get(f"{zone}/{ch}/{module}", default=0.0)) in dropped}
        if cleared:
            b.apply_many(cleared)
            state.set_many({f"{zone}/{ix}/{m}": 0.0 for ix, m in cleared})
            for ix, m in sorted(cleared, key=lambda k: int(k[0])):
                if MODEL.zones[zone].index(ix) is not None:
                    registry.broadcast(encode_message(f"/{state.mixer_name}/set/{zone}/{ix}/{m}", [0.0]))
    tc = f"{SYSTEM_ZONE}/{TIMECODE_SETTING}"
    if TIMECODE is not None and int(state.get(tc, default=0.0)) in dropped:
        state.set(tc, 0.0)
        TIMECODE.select(0)
        registry.broadcast(encode_message(f"/{state.mixer_name}/set/{tc}", [0.0]))
    DEVICE_SOURCE.forget(ident)
    state.set_branch(DEVICES_BRANCH, DEVICES.stored())
    refresh_device_model()
    registry.broadcast(encode_message(f"/{state.mixer_name}/{CONFIG_CHANGED}", []))
    log(f"    [{via}] device/forget {ident!r}: {len(dropped)} endpoint(s)")


def handle_sim(tail, args, state, registry, reply, via):
    """The simulator only (not the standard): /<name>/sim/plug "<id>" and
    /<name>/sim/unplug "<id>", a made-up device (SimDevices.CATALOG) coming
    and going. No echo: the device's arrival is the config/changed."""
    verb = "/".join(split_path(tail) or ())
    path = f"sim/{verb}"
    if verb not in ("plug", "unplug") or len(args) != 1 or not isinstance(args[0], str):
        return send_error(reply, state, path, 'sim/plug "<id>" or sim/unplug "<id>"', via)
    with registry.lock:
        why = (DEVICE_SOURCE.plug if verb == "plug" else DEVICE_SOURCE.unplug)(args[0])
        if why is not None:
            return send_error(reply, state, path, why, via)
        poll_devices(state, registry)
    log(f"    [{via}] {path} {args[0]!r}")


def handle_packet(packet, state, registry, reply_sock, via):
    """One TCP packet: a message, or a bundle whose messages run in order.
    A packet that doesn't decode is dropped whole; nothing in it runs."""
    try:
        messages = decode_packet(packet)
    except OSCMalformed as e:
        log(f"    [{via}] malformed OSC packet ({e}); dropped {len(packet)} byte(s)")
        return
    for msg in messages:
        handle_tcp_message(msg, state, registry, reply_sock, via)


# ---------------------------------------------------------------------------
# TCP server
# ---------------------------------------------------------------------------

def handle_tcp_client(conn, addr, state, registry):
    via = f"TCP {addr[0]}:{addr[1]}"
    log(f"[+] {via} connected")   # already in the registry (tcp_accept_loop)
    framer = make_framer(registry.framing)
    # The socket's timeout is the registry's send bound (ClientRegistry.add);
    # a recv that times out just waits again: an idle controller is fine.
    try:
        while True:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break  # client closed
            unframed_error = None
            try:
                packets = framer.push(chunk)
            except OSCMalformed as e:   # unframed only: the buffer was cleared
                packets, unframed_error = e.packets, e
            except FramingLost as e:    # len32 only: stream position lost
                log(f"    [{via}] {e}; closing the connection")
                break
            for packet in packets:
                handle_packet(packet, state, registry, conn, via)
            if unframed_error is not None:
                log(f"    [{via}] malformed OSC ({unframed_error}); dropped the buffered bytes")
    except (ConnectionResetError, OSError) as e:
        log(f"    [{via}] connection error: {e}")
    finally:
        registry.remove(conn)
        if METER_HUB is not None:
            METER_HUB.drop(conn)     # "Closing the TCP connection ends the subscription"
        if TIMECODE is not None:
            TIMECODE.drop(conn)
        try:
            conn.close()
        except OSError:
            pass
        log(f"[-] {via} disconnected")


def tcp_accept_loop(host, port, state, registry):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(32)
    log(f"TCP OSC server listening on {host}:{port}")
    while True:
        conn, addr = srv.accept()
        # Register for broadcasts HERE, before the handler thread exists, so a
        # change made by another client right after this accept reaches this
        # one too. (Registering inside the thread left a window of thread
        # start-up time in which broadcasts were missed.) A connection still
        # waiting in the listen backlog can't be reached by any server; a
        # controller that needs to be sure it is live does a round trip first.
        registry.add(conn)
        threading.Thread(target=handle_tcp_client, args=(conn, addr, state, registry), daemon=True).start()


# ---------------------------------------------------------------------------
# UDP server (write-only, no reply — per the roadmap doc)
# ---------------------------------------------------------------------------

def udp_serve(host, port, state, registry):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, port))
    log(f"UDP OSC server listening on {host}:{port}")
    while True:
        try:
            data, addr = sock.recvfrom(65535)
        except OSError:
            break
        via = f"UDP {addr[0]}:{addr[1]}"
        try:
            messages = decode_packet(data)   # a message or a bundle; nothing else
        except OSCMalformed as e:
            log(f"    [{via}] malformed datagram, ignoring: {e}")
            continue
        for msg in messages:
            handle_udp_message(msg, state, registry, via)


def handle_udp_message(msg, state, registry, via):
    kind, tail = split_after_mixer_name(msg.address, state.mixer_name)
    if kind is None:
        log(f"    [{via}] ignoring message under unknown root: {msg.address!r}")
        return
    if kind != "set":
        log(f"    [{via}] ignoring non-set command over UDP (write-only): {msg.address!r}")
        return
    handle_set(tail, msg.args, state, registry, None, via)   # None: UDP never replies


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_meter_source(use_hw, kind, backends, state):
    """The meters (Phase 13), or None. With use_hw the PL's three peak-meter
    windows, all or none (none = a bitstream from before Phase 13: no meters),
    each matching its channel zone's size; without, the synthetic source if
    asked for (decision M8: never on hardware)."""
    sizes = {z: b.n for z, b in backends.items() if z in mixer_meters.METER_ZONES}
    if use_hw:
        import mixer_hw
        found = {}
        for name, zone in zip(mixer_hw.METERS, mixer_meters.METER_ZONES):
            try:
                found[zone] = mixer_hw.open_window(name)
            except mixer_hw.WindowAbsent:
                continue
            log(f"PL window '{name}' at 0x{found[zone].base:08x}: {found[zone].describe()}")
        if not found:
            log("No meter windows (a bitstream from before Phase 13): no meters")
            return None
        channel_zones = mixer_meters.METER_ZONES[:len(mixer_hw.METERS)]
        if len(found) != len(channel_zones):
            missing = [z for z in channel_zones if z not in found]
            raise RuntimeError(f"meters incomplete: none for {', '.join(missing)}")
        # 2026-11-22: the dynamics' reductions, with the dynamics pool only
        if isinstance(backends.get("dyn"), PoolBackend):
            try:
                found["dyn"] = mixer_hw.open_window("dynmeter")
                log(f"PL window 'dynmeter' at 0x{found['dyn'].base:08x}: {found['dyn'].describe()}")
            except mixer_hw.WindowAbsent:
                raise RuntimeError("the dynamics pool has no meter window 'dynmeter'")
        for zone, w in found.items():
            if sizes.get(zone) != w.n:
                raise RuntimeError(f"{zone} meter has {w.n} channels, the zone {sizes.get(zone)}")
        return mixer_meters.HardwareMeterSource(found)
    if kind == "synthetic" and sizes:
        def level_of(zone, ch):
            v = state.get(f"{zone}/{ch}/level", default=None)
            return v if isinstance(v, (int, float)) else None
        log("Meters: SYNTHETIC source (--meter-source synthetic; for tests, never on hardware)")
        return mixer_meters.SyntheticMeterSource(sizes, level_of)
    return None


def build_timecode_source(use_hw, kind):
    """The timecode display's source, or None. With use_hw the PL's window; a
    bitstream without it, or one that doesn't match, simply has no timecode: a
    display must never stop the mixer from starting. Without, the synthetic
    source if asked for (never on hardware)."""
    if use_hw:
        import mixer_hw
        try:
            w = mixer_hw.open_window("timecode")
        except (RuntimeError, OSError) as e:
            log(f"No timecode ({e.__class__.__name__}: a bitstream without the window)")
            return None
        ports = mixer_hw.io_ports()
        if ports is not None and w.ports != ports:
            log(f"No timecode: the window has {w.ports} ports, the port pool {ports}")
            return None
        log(f"PL window 'timecode' at 0x{w.base:08x}: {w.describe()}")
        return mixer_timecode.HardwareTimecodeSource(w)
    if kind == "synthetic":
        log("Timecode: SYNTHETIC source (--timecode-source synthetic; for tests, never on hardware)")
        return mixer_timecode.SyntheticTimecodeSource()
    return None


def restore_timecode_source(state):
    """At startup: the stored source into the decoder (absent or refused: off)."""
    spec = MODEL.system[TIMECODE_SETTING]
    stored = state.get(f"{SYSTEM_ZONE}/{TIMECODE_SETTING}", default=None)
    value, why = spec.apply(stored) if stored is not None else (spec.default_value(), None)
    if why is not None:
        log(f"    {SYSTEM_ZONE}/{TIMECODE_SETTING}: stored {stored!r} ignored ({why})")
        value = spec.default_value()
    TIMECODE.select(device_port(value))
    log(f"Timecode: source endpoint {int(value)} (port {device_port(value)})")


def seed_inserts(state):
    """At startup: every channel's stored chain into INSERTS (entries that
    can't be honoured are dropped and the store brought into line), and the
    stored parameters of free slots back to the identity."""
    if INSERTS is None:
        return
    stored = {}
    for zone in LEVEL_ZONES:
        for ch in range(BACKENDS[zone].n):
            text = state.get(f"{zone}/{ch}/{INSERTS_MODULE}", default=None)
            if isinstance(text, str) and text.strip():
                stored[(zone, ch)] = text
    notes, canon = INSERTS.load(stored)
    for note in notes:
        log(f"    {note}")
    fix = {f"{z}/{c}/{INSERTS_MODULE}": t for (z, c), t in canon.items()}
    for typ in INSERTS.pools:
        pb = BACKENDS[typ]
        for s in INSERTS.free_slots(typ):
            for module, v in pb.ptype.identity.items():
                if state.get(f"{typ}/{s}/{module}", default=None) not in (None, v):
                    fix[f"{typ}/{s}/{module}"] = v
    if fix:
        state.set_many(fix)
    log(f"Inserts: K {INSERTS.k}, pools {', '.join(f'{t} ({p.slots})' for t, p in INSERTS.pools.items())}; "
        f"{len(INSERTS.chains)} channel(s) with inserts")


def main():
    global VERBOSE, MODEL, FIRMWARE, ADVERTISER, METER_HUB, SNAPSHOTS, INSERTS, TIMECODE
    global DEVICES, DEVICE_SOURCE
    p = argparse.ArgumentParser(description="Reference/simulator server for the FPGA mixer OSC protocol.")
    p.add_argument("--host", default="0.0.0.0", help="address to bind (default: all interfaces)")
    p.add_argument("--tcp-port", type=int, required=True)
    p.add_argument("--udp-port", type=int, required=True)
    p.add_argument("--mixer-name", default="mixer",
                   help="mixer name / address root if the state file has none (default: mixer)")
    p.add_argument("--state-file", default="mixer_state.json",
                    help="persistence file, restored on startup (default: mixer_state.json; "
                         "pass an empty string to disable persistence)")
    p.add_argument("--verbose", action="store_true", help="log every set/get, not just connects and notable events")
    p.add_argument("--hw", action="store_true",
                   help="drive the PL register windows (mixer_hw.WINDOWS) through /dev/mem "
                        "(on the board, as root; Phase 5+ bitstream only)")
    p.add_argument("--matrix-size", type=int, default=20,
                   help="simulated size N without --hw: N inputs, N buses, N outputs "
                        "(default: 20, the hardware: 4 link #3 (USB host) + 8 link #1 (USB) "
                        "+ 8 link #2 (AVB) channels)")
    p.add_argument("--identity-from", type=int, default=0,
                   help="input-matrix crosspoints with no stored level start at 0 dB on the "
                        "diagonal from this input on, the rest off (default 0: the whole "
                        "diagonal; the board's service passes 4, Phase 11 H5: the USB host's "
                        "inputs start off, matching the PL's reset)")
    p.add_argument("--no-bus-layer", action="store_true",
                   help="simulate a bitstream from before Phase 12: inputMatrix only, "
                        "input -> output (with --hw the windows decide)")
    p.add_argument("--no-patch", action="store_true",
                   help="simulate a bitstream from before Phase 15: no I/O patch (source, "
                        "destination) and no channel counts (with --hw the windows decide)")
    p.add_argument("--no-inserts", action="store_true",
                   help="simulate a bitstream from before LF8: no insert router, no pools, no "
                        "'inserts' module (with --hw the windows decide)")
    p.add_argument("--tcp-framing", choices=FRAMINGS, default=DEFAULT_FRAMING,
                   help="TCP stream framing: len32 = OSC 1.0 4-byte size prefix per packet "
                        "(default); none = unframed messages back to back (older controllers)")
    p.add_argument("--advertise", choices=("none", "dnssd"), default="none",
                   help="discovery: dnssd = publish _studiorunner._tcp through systemd-resolved "
                        "(the board service); none = don't (default)")
    p.add_argument("--dnssd-file", default=DNSSD_FILE, help=f"(dnssd) the file to write (default {DNSSD_FILE})")
    p.add_argument("--dnssd-reload", default=DNSSD_RELOAD,
                   help=f"(dnssd) command run after the file changes (default '{DNSSD_RELOAD}'; '' = none)")
    p.add_argument("--snapshot-dir", default=None,
                   help="where named snapshots are kept (default: 'snapshots' next to the "
                        "state file; in memory only when persistence is off). On the board: "
                        "/var/lib/fpgamixer/snapshots")
    p.add_argument("--meter-source", choices=("none", "synthetic"), default="none",
                   help="without --hw: synthetic = meters that follow each channel's level "
                        "(tests, the simulator); none = no meters (default). With --hw the "
                        "PL's meter windows are used if the bitstream has them")
    p.add_argument("--timecode-source", choices=("none", "synthetic"), default="none",
                   help="without --hw: synthetic = a different test timecode on each source "
                        "(tests, the simulator); none = no timecode (default). With --hw the "
                        "PL's decoder is used if the bitstream has it")
    p.add_argument("--devices-file", default=mixer_devices.DEVICES_FILE,
                   help=f"with --hw: devd's report (default {mixer_devices.DEVICES_FILE}); "
                        f"devd's commands go to {mixer_devices.DEVD_SOCKET}")
    p.add_argument("--devd-socket", default=mixer_devices.DEVD_SOCKET, help=argparse.SUPPRESS)
    p.add_argument("--sim-devices", default=",".join(mixer_devices.SimDevices.DEFAULT),
                   help="without --hw: the made-up devices plugged in at the start, comma-separated "
                        f"(default {','.join(mixer_devices.SimDevices.DEFAULT)}; '' = none; "
                        f"there are {', '.join(sorted(mixer_devices.SimDevices.CATALOG))})")
    args = p.parse_args()
    VERBOSE = args.verbose
    if args.hw and args.meter_source != "none":
        p.error("--meter-source is for the simulator; with --hw the meters are the PL's (decision M8)")
    if args.hw and args.timecode_source != "none":
        p.error("--timecode-source is for the simulator; with --hw the timecode is the PL's")

    state = MixerState(args.mixer_name, args.state_file or None, log=log)
    snapshot_dir = args.snapshot_dir
    if snapshot_dir is None and args.state_file:
        snapshot_dir = os.path.join(os.path.dirname(os.path.abspath(args.state_file)), "snapshots")
    SNAPSHOTS = mixer_snapshots.SnapshotStore(snapshot_dir, log=log)
    log(f"Snapshots: {snapshot_dir or 'in memory'} ({len(SNAPSHOTS.list())} stored)")
    BACKENDS.update(build_backends(args.hw, args.matrix_size, bus_layer=not args.no_bus_layer,
                                   identity_from=args.identity_from, patch=not args.no_patch))
    INSERTS = build_inserts(args.hw, BACKENDS, enabled=not args.no_inserts)
    if isinstance(BACKENDS.get("inputChannel"), GainBackend) and BACKENDS["inputChannel"].patch is not None:
        DEVICES = load_devices(state)               # D1: before the model, its options come from it
        if args.hw:
            DEVICE_SOURCE = mixer_devices.FileDevices(args.devices_file, args.devd_socket, log=log)
        else:
            plugged = [d for d in args.sim_devices.split(",") if d]
            DEVICE_SOURCE = mixer_devices.SimDevices(())
            for d in plugged:
                why = DEVICE_SOURCE.plug(d)
                if why is not None:
                    p.error(f"--sim-devices: {why}")
        _fresh, report = DEVICE_SOURCE.read()
        DEVICES.update(report)
        state.set_branch(DEVICES_BRANCH, DEVICES.stored())
        log(f"Devices: {len(DEVICES.devices)} known, {len(DEVICES.present)} present, "
            f"{len(DEVICES.ports)} endpoint(s) with a port"
            + ("" if args.hw else f" (simulated: {', '.join(plugged) or 'none plugged'})"))
    timecode_source = build_timecode_source(args.hw, args.timecode_source)
    if timecode_source is not None:             # before the model: it adds a system setting
        timecode_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        TIMECODE = mixer_timecode.TimecodeHub(timecode_source, timecode_sock.sendto,
                                              lambda: state.mixer_name, log=log)
    MODEL = build_model(BACKENDS, system_settings(BACKENDS))
    if DEVICES is not None:
        refresh_device_model()
    counts = counts_of(state, MODEL.system)
    apply_topology(counts, state, push=False)   # before the first push: hidden channels never sound
    FIRMWARE = firmware_version()
    log(f"Firmware {FIRMWARE}; zones: {', '.join(MODEL.zones) or 'none'}"
        + (f"; counts {', '.join(f'{z} {n}' for z, n in counts.items())}" if counts else ""))
    seed_inserts(state)                         # the chains first: the pools push by them
    for backend in BACKENDS.values():
        backend.seed_and_push(state)
    if ROUTER is not None:
        ROUTER.set_tables(INSERTS.tables())
        log(f"Pushed the insert tables to the PL ({len(INSERTS.chains)} channel(s) with inserts)")
    registry = ClientRegistry(args.tcp_framing)
    log(f"TCP framing: {args.tcp_framing}")
    ADVERTISER = make_advertiser(args.advertise, args.tcp_port, args.tcp_framing,
                                 args.dnssd_file, args.dnssd_reload, log)
    ADVERTISER.advertise(state.mixer_name)

    threading.Thread(target=udp_serve, args=(args.host, args.udp_port, state, registry), daemon=True).start()

    source = build_meter_source(args.hw, args.meter_source, BACKENDS, state)
    if source is not None:
        meter_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        METER_HUB = mixer_meters.MeterHub(source, meter_sock.sendto, lambda: state.mixer_name, log=log)
        if counts:
            METER_HUB.set_visible(counts)
        threading.Thread(target=METER_HUB.run, daemon=True).start()
        log(f"Meters: {', '.join(f'{z} ({n})' for z, n in source.zones().items())}")

    if TIMECODE is not None:
        restore_timecode_source(state)
        threading.Thread(target=TIMECODE.run, name="timecode", daemon=True).start()

    if DEVICES is not None:
        threading.Thread(target=device_loop, args=(state, registry), name="devices", daemon=True).start()

    # systemd stops the service with SIGTERM: turn it into a normal exit so
    # the finally-block writes any batched, not-yet-saved state.
    def on_sigterm(signum, frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, on_sigterm)

    try:
        tcp_accept_loop(args.host, args.tcp_port, state, registry)
    except KeyboardInterrupt:
        pass
    finally:
        saved = state.close()
        log(f"Shutting down; state {'saved' if saved else 'NOT saved (see above)'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
