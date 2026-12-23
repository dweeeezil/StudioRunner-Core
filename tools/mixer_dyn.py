#!/usr/bin/env python3
"""
The dynamics' server side (docs/dynamics_proposal_2026-11-22.md): the insert
type 'dyn' (the pool zone's 12 modules), and a slot's parameters -> the
dynamics window's words. No OSC, no hardware, standard library only (it runs
on the board).

The design formulas and the number format are a COPY of the library's
reference model (src/lib/model/dynamics.py: design, quantize, alpha,
alpha_word); test_mixer_dyn.py checks the copy against the model word for
word through the submodule, so the two can't drift. The block: lib_dynamics.

WORDS: 14 per slot (WORDS, as the model), in two entries of 11 lanes on the
window: register k = (2 * slot + entry) * 11 + lane (lib_dynamics_pkg):
  entry A (0): lane 7 ctl {link 5, hpf_on 1, mode 2}, 8 hpf_g, 9 hpf_a1, 10 hpf_k
  entry B (1): 0 t, 1 s, 2 hw, 3 inv2w, 4 rho, 5 hyst, 6 makeup, 7 a_inc,
               8 a_dec, 9 hold
Signed words are written as their two's complement in 23 bits.

IDENTITY (proposal sec. 2): dyn_on 0, a compressor at 1:1, an expander at
1:1 or with range 0, a gate with range 0 -- each with makeup 0 -- passes
the input exactly. At identity the slot's release is made at least as fast
as REMOVE_RELEASE_MS (the user's Q8, 2026-11-22) and its hold 0, so a
removal (fade to identity, then out of the chain) or a mode change reaches
exact identity in about 0.3 s (measured in the bit-true model: 283 ms for
a compressor, 291 ms for an expander or gate, at the slowest settings), not
after the user's own release. A compressor's HOLD delays its release, and a
hold already counting runs out whatever the new words say, so its wait is
BASE_WAIT_S plus its hold: settle_s() (the user, 2026-12-22).

MODE CHANGES (proposal sec. 2): from a sounding slot in one mode to another
mode, through identity: steps() gives [the old mode at identity, the new
words]; the server waits settle_s(the old words) between them. Anything
else at once.
"""

import math

FS = 48000.0
MODES = ("compressor", "expander", "gate")
MODE_LABELS = ("Compressor", "Expander", "Gate")
COMP, EXP, GATE = 0, 1, 2
LOG2DB = 20.0 * math.log10(2.0)

RATIO_INF = 100.0                     # a ratio this high is infinity (the controller sends 100)
EXP_RATIO_MAX = 20.0
KNEE_MIN_DB = 0.1
GATE_HYST_DB = 3.0
RANGE_MIN_DB = -80.0
RHO_NONE = 31.99
KEY_HPF_Q = math.sqrt(0.5)

REMOVE_RELEASE_MS = 20.0              # Q8: the release at identity (removal, mode change)
BASE_WAIT_S = 0.35                    # identity is exact after this (smoother + 20 ms release; 291 ms worst)
STEP_WAIT_S = BASE_WAIT_S             # a mode change's shortest wait at identity
FADE_S = BASE_WAIT_S                  # a removal's shortest wait before the slot leaves the chain

# the format (model/dynamics.py, lib_dynamics_pkg)
LF, SF = 16, 12
AMB = 17
HGF, HAF, HKF = 21, 16, 16
RHO_MAX = (32 << LF) - 1
NL, CW = 11, 23

WORDS = ("ctl", "t", "s", "hw", "inv2w", "rho", "hyst", "makeup",
         "a_inc", "a_dec", "hold", "hpf_g", "hpf_a1", "hpf_k")
(W_CTL, W_T, W_S, W_HW, W_INV2W, W_RHO, W_HYST, W_MAKEUP,
 W_AINC, W_ADEC, W_HOLD, W_HG, W_HA1, W_HK) = range(14)
# word -> (entry, lane)
LANE = {W_CTL: (0, 7), W_HG: (0, 8), W_HA1: (0, 9), W_HK: (0, 10),
        W_T: (1, 0), W_S: (1, 1), W_HW: (1, 2), W_INV2W: (1, 3), W_RHO: (1, 4),
        W_HYST: (1, 5), W_MAKEUP: (1, 6), W_AINC: (1, 7), W_ADEC: (1, 8), W_HOLD: (1, 9)}

THRESHOLD_MIN, THRESHOLD_MAX = -60.0, 0.0
RATIO_MIN, RATIO_MAX = 1.0, RATIO_INF
KNEE_MAX = 24.0
ATTACK_MIN, ATTACK_MAX = 0.05, 200.0
HOLD_MAX = 2000.0
RELEASE_MIN, RELEASE_MAX = 5.0, 5000.0
RANGE_MAX = 0.0
MAKEUP_MAX = 24.0
KEY_HPF_MAX = 500.0

DEFAULTS = {"dyn_on": 1.0, "dyn_mode": 0.0, "dyn_threshold": -20.0, "dyn_ratio": 1.0,
            "dyn_knee": 6.0, "dyn_attack": 10.0, "dyn_hold": 0.0, "dyn_release": 150.0,
            "dyn_range": -40.0, "dyn_makeup": 0.0, "dyn_key": 0.0, "dyn_key_hpf": 0.0}


# ----- the design (a copy of dynamics.design / quantize) -----

def alpha(ms, fs=FS):
    if ms <= 0.0:
        return 0.0
    return 1.0 - math.exp(-1.0 / (ms * 1e-3 * fs))


def _r(x):
    return int(math.floor(x + 0.5))


def _q(x, f):
    return _r(x * (1 << f))


def alpha_word(a):
    if a <= 0.0:
        return 0
    if not a < 1.0:
        raise ValueError(f"alpha {a} must be < 1")
    p = 16 - math.floor(math.log2(a))
    mant = _q(a, p)
    if mant >= 1 << AMB:
        p -= 1
        mant = _q(a, p)
    return ((p - 16) << AMB) | mant


def coefs(mode, threshold_db, ratio, knee_db, attack_ms, hold_ms, release_ms, range_db,
          makeup_db, key_hpf_hz, on=True, link=0, fs=FS):
    """The model's design(): a dict of the hardware's quantities (floats)."""
    w = knee_db / LOG2DB if knee_db >= KNEE_MIN_DB else 0.0
    hw, inv2w = (w / 2.0, 1.0 / (2.0 * w)) if w else (0.0, 0.0)
    rng = -max(RANGE_MIN_DB, min(0.0, range_db)) / LOG2DB
    if mode == COMP:
        r = ratio
        s = 0.0 if r <= 1.0 else 1.0 if r >= RATIO_INF else 1.0 - 1.0 / r
        rho = RHO_NONE
        a_inc, a_dec = alpha(attack_ms, fs), alpha(release_ms, fs)
    else:
        s = (min(max(ratio, 1.0), EXP_RATIO_MAX) - 1.0) if mode == EXP else 0.0
        rho = rng
        a_inc, a_dec = alpha(release_ms, fs), alpha(attack_ms, fs)
    hpf_on = key_hpf_hz > 0.0
    if hpf_on:
        g = math.tan(math.pi * key_hpf_hz / fs)
        k = 1.0 / KEY_HPF_Q
        a1 = 1.0 / (1.0 + g * (g + k))
    else:
        g = a1 = k = 0.0
    c = dict(mode=mode, link=link, hpf_on=hpf_on, t=threshold_db / LOG2DB, s=s, hw=hw,
             inv2w=inv2w, rho=rho, hyst=GATE_HYST_DB / LOG2DB, makeup=makeup_db / LOG2DB,
             a_inc=a_inc, a_dec=a_dec, hold=int(math.floor(hold_ms * 1e-3 * fs + 0.5)),
             hpf_g=g, hpf_a1=a1, hpf_k=k)
    if not on:
        c.update(s=0.0, rho=0.0, makeup=0.0)
    return c


def quantize(c):
    """The model's quantize(): 14 ints."""
    w = [0] * 14
    w[W_CTL] = (c["link"] << 3) | (int(bool(c["hpf_on"])) << 2) | c["mode"]
    w[W_T] = _q(c["t"], LF)
    w[W_S] = _q(c["s"], SF)
    w[W_HW] = _q(c["hw"], LF)
    w[W_INV2W] = _q(c["inv2w"], SF)
    w[W_RHO] = min(_q(c["rho"], LF), RHO_MAX)
    w[W_HYST] = _q(c["hyst"], LF)
    w[W_MAKEUP] = _q(c["makeup"], LF)
    w[W_AINC] = alpha_word(c["a_inc"])
    w[W_ADEC] = alpha_word(c["a_dec"])
    w[W_HOLD] = c["hold"]
    w[W_HG] = _q(c["hpf_g"], HGF)
    w[W_HA1] = _q(c["hpf_a1"], HAF)
    w[W_HK] = _q(c["hpf_k"], HKF)
    return tuple(w)


# ----- a slot's parameters -> its words -----

def _p(params, name):
    v = params.get(name)
    return DEFAULTS[name] if v is None else float(v)


def is_identity_params(params):
    if not _p(params, "dyn_on"):
        return True
    if _p(params, "dyn_makeup") != 0.0:
        return False
    mode = int(_p(params, "dyn_mode"))
    if mode == COMP:
        return _p(params, "dyn_ratio") <= 1.0
    if mode == EXP and _p(params, "dyn_ratio") <= 1.0:
        return True
    return _p(params, "dyn_range") >= 0.0


def words(params, link=0):
    """A slot's parameters ({module: value}) -> its 14 words. At identity:
    the release at least as fast as REMOVE_RELEASE_MS, the hold 0."""
    mode = int(_p(params, "dyn_mode"))
    c = coefs(mode, _p(params, "dyn_threshold"), _p(params, "dyn_ratio"), _p(params, "dyn_knee"),
              _p(params, "dyn_attack"), _p(params, "dyn_hold"), _p(params, "dyn_release"),
              _p(params, "dyn_range"), _p(params, "dyn_makeup"), _p(params, "dyn_key_hpf"),
              on=bool(_p(params, "dyn_on")), link=int(link))
    w = list(quantize(c))
    if is_identity_params(params):
        w = list(identity_words(w))
    return tuple(w)


def identity_words(w):
    """The same slot at identity: no slope, no range, no makeup; the falling
    direction at least as fast as REMOVE_RELEASE_MS; no hold."""
    w = list(w)
    w[W_S] = w[W_RHO] = w[W_MAKEUP] = 0
    fast = alpha_word(alpha(REMOVE_RELEASE_MS))
    if w[W_ADEC] == 0 or _alpha_of(w[W_ADEC]) < _alpha_of(fast):
        w[W_ADEC] = fast if w[W_ADEC] != 0 else 0     # 0 (instant) is faster still
    w[W_HOLD] = 0
    return tuple(w)


def _alpha_of(aw):
    return 0.0 if aw == 0 else (aw & ((1 << AMB) - 1)) * 2.0 ** -((aw >> AMB) + 16)


def mode_of(w):
    return w[W_CTL] & 3


def is_identity(w):
    return w[W_MAKEUP] == 0 and (w[W_RHO] == 0 or (mode_of(w) != GATE and w[W_S] == 0))


def settle_s(w):
    """Seconds from replacing the words w by an identity until the output is
    exact: BASE_WAIT_S, plus a compressor's hold (it holds the release back,
    and a count already running isn't cut short by the new hold 0)."""
    hold = w[W_HOLD] / FS if mode_of(w) == COMP else 0.0
    return BASE_WAIT_S + hold


def steps(old, new):
    """The writes that take a slot from `old` to `new` (14 words each):
    [words now, words after a wait, ...]. [] if equal."""
    old, new = tuple(old), tuple(new)
    if old == new:
        return []
    if mode_of(old) != mode_of(new) and not is_identity(old):
        return [identity_words(old), new]
    return [new]


def register(slot, j):
    """The window's register index of slot's word j."""
    entry, lane = LANE[j]
    return (2 * slot + entry) * NL + lane


def bank(slot, w):
    """{register: value (23-bit two's complement)} for a slot's 14 words."""
    return {register(slot, j): int(x) & ((1 << CW) - 1) for j, x in enumerate(w)}


# ----- the key -----

def key_labels(n_in, n_bus):
    return ("Self",) + tuple(f"Input {c + 1}" for c in range(n_in)) + tuple(f"Bus {b + 1}" for b in range(n_bus))


def key_spec(ModuleSpec, n_in, n_bus, shown_in=None, shown_bus=None):
    """dyn_key's enum: "Self", then the inputs and buses the controllers see
    (shown_in, shown_bus: system/inputCount and busCount; default all), each
    by its HARDWARE number (Input c = c, Bus b = n_in + b), so a stored key
    keeps its meaning when the counts change, as an endpoint does for source.
    A key on a channel that is hidden now keeps its value (it isn't offered)."""
    si = n_in if shown_in is None else max(0, min(int(shown_in), n_in))
    sb = n_bus if shown_bus is None else max(0, min(int(shown_bus), n_bus))
    opts = (0.0,) + tuple(float(c + 1) for c in range(si)) + tuple(float(n_in + 1 + b) for b in range(sb))
    labels = ("Self",) + tuple(f"Input {c + 1}" for c in range(si)) + tuple(f"Bus {b + 1}" for b in range(sb))
    return ModuleSpec("enum", options=opts, option_labels=labels, default=0.0, group="dyn", linked=False)


def key_of(params, n_in, n_bus):
    """None (the slot's own input) or (zone, ch) for the router's KEY table.
    The numbering follows the hardware's channels, so a stored key keeps its
    meaning whatever the visible channel counts."""
    i = int(_p(params, "dyn_key"))
    if 1 <= i <= n_in:
        return ("inputChannel", i - 1)
    if n_in < i <= n_in + n_bus:
        return ("busChannel", i - 1 - n_in)
    return None


# ----- the modules (the pool zone 'dyn') -----

def module_specs(ModuleSpec, n_in, n_bus):
    """{name: ModuleSpec}, in order; every default together is the identity
    (a compressor at 1:1). ModuleSpec is mixer_params' (passed in, so this
    module needs nothing but the standard library). dyn_key never links: each
    member of a group keys from its own choice."""
    def f(unit, lo, hi, name):
        return ModuleSpec("float", unit=unit, min=lo, max=hi, default=DEFAULTS[name], group="dyn", linked=True)
    return {
        "dyn_on": ModuleSpec("bool", default=1.0, group="dyn", linked=True),
        "dyn_mode": ModuleSpec("enum", options=tuple(float(i) for i in range(len(MODES))),
                               option_labels=MODE_LABELS, default=0.0, group="dyn", linked=True),
        "dyn_threshold": f("dBFS", THRESHOLD_MIN, THRESHOLD_MAX, "dyn_threshold"),
        "dyn_ratio": f(None, RATIO_MIN, RATIO_MAX, "dyn_ratio"),
        "dyn_knee": f("dB", 0.0, KNEE_MAX, "dyn_knee"),
        "dyn_attack": f("ms", ATTACK_MIN, ATTACK_MAX, "dyn_attack"),
        "dyn_hold": f("ms", 0.0, HOLD_MAX, "dyn_hold"),
        "dyn_release": f("ms", RELEASE_MIN, RELEASE_MAX, "dyn_release"),
        "dyn_range": f("dB", RANGE_MIN_DB, RANGE_MAX, "dyn_range"),
        "dyn_makeup": f("dB", 0.0, MAKEUP_MAX, "dyn_makeup"),
        "dyn_key": key_spec(ModuleSpec, n_in, n_bus),
        "dyn_key_hpf": f("Hz", 0.0, KEY_HPF_MAX, "dyn_key_hpf"),
    }


def reduction_centibels(raw):
    """A meter word (the reduction, log2 units, LF fraction bits) -> 0.01 dB (int16)."""
    return max(0, min(32767, _r(raw * LOG2DB * 100.0 / (1 << LF))))
