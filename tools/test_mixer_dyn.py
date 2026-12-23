#!/usr/bin/env python3
"""
Tests for mixer_dyn.py (the dynamics' server side). Standard library only;
runs on the PC:

    python -m unittest -v test_mixer_dyn        (from tools/)

The design formulas in mixer_dyn are a copy of the library's reference model
(src/lib/model/dynamics.py, the submodule): checked here word for word over
every module's range, so the copy the board runs and the model the block was
verified against (bit-exact, library f11fe2f) can't drift. The model's
bit-true pool then shows what the server's words do: every identity the
server writes passes the input exactly, and a removal or a mode change
reaches that identity within the server's waits.

The driver (DynPoolDriver) is tested in test_osc_mixer_server.
"""

import itertools
import os
import random
import sys
import unittest

import mixer_dyn as d

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(HERE, "..", "src", "lib", "model")

MODE_NAMES = {d.COMP: "compressor", d.EXP: "expander", d.GATE: "gate"}


def params(**kw):
    """mixer_dyn's {module: value} from short names."""
    p = dict(d.DEFAULTS)
    for k, v in kw.items():
        p["dyn_" + k] = float(v)
    return p


class _Model(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.isfile(os.path.join(MODEL, "dynamics.py")):
            raise unittest.SkipTest("the library submodule isn't checked out (git submodule update --init)")
        sys.path.insert(0, MODEL)
        import dynamics
        cls.m = dynamics

    def model_words(self, p, link=0):
        """The model's words for mixer_dyn's parameters (before identity)."""
        m = self.m
        mp = m.Params(on=bool(p["dyn_on"]), mode=MODE_NAMES[int(p["dyn_mode"])],
                      threshold_db=p["dyn_threshold"], ratio=p["dyn_ratio"], knee_db=p["dyn_knee"],
                      attack_ms=p["dyn_attack"], hold_ms=p["dyn_hold"], release_ms=p["dyn_release"],
                      range_db=p["dyn_range"], makeup_db=p["dyn_makeup"], key_hpf_hz=p["dyn_key_hpf"])
        return m.quantize(m.design(mp, link=link))     # raises if a word doesn't fit

    def server_words(self, p, link=0):
        """mixer_dyn's words before identity (what words() starts from)."""
        c = d.coefs(int(p["dyn_mode"]), p["dyn_threshold"], p["dyn_ratio"], p["dyn_knee"],
                    p["dyn_attack"], p["dyn_hold"], p["dyn_release"], p["dyn_range"],
                    p["dyn_makeup"], p["dyn_key_hpf"], on=bool(p["dyn_on"]), link=link)
        return d.quantize(c)


class AgainstTheLibraryModel(_Model):
    def test_the_format_is_the_models(self):
        m = self.m
        self.assertEqual((d.LF, d.SF, d.AMB, d.HGF, d.HAF, d.HKF, d.RHO_MAX),
                         (m.LF, m.SF, m.AMB, m.HGF, m.HAF, m.HKF, m.RHO_MAX))
        self.assertEqual(d.WORDS, tuple(w[0] for w in m.WORDS))
        self.assertEqual(d.MODES, m.MODES)
        self.assertEqual((d.COMP, d.EXP, d.GATE), (m.COMP, m.EXP, m.GATE))
        self.assertEqual((d.RATIO_INF, d.EXP_RATIO_MAX, d.KNEE_MIN_DB, d.GATE_HYST_DB,
                          d.RANGE_MIN_DB, d.RHO_NONE, d.KEY_HPF_Q),
                         (m.RATIO_INF, m.EXP_RATIO_MAX, m.KNEE_MIN_DB, m.GATE_HYST_DB,
                          m.RANGE_MIN_DB, m.RHO_NONE, m.Params().key_hpf_q))

    def test_alpha_and_its_word(self):
        # 682.6575, 1365.325, 2730.66 ms: the mantissa rounds up to 2^17 and the
        # word is renormalised (alpha_word's second branch)
        for ms in (0.0, 0.01, 0.05, 0.3, 1.0, 5.0, 20.0, 150.0, 999.0, 5000.0, 682.6575, 1365.325, 2730.66):
            self.assertEqual(d.alpha(ms), self.m.alpha(ms), ms)
            self.assertEqual(d.alpha_word(d.alpha(ms)), self.m.alpha_word(self.m.alpha(ms)), ms)
            self.assertAlmostEqual(d._alpha_of(d.alpha_word(d.alpha(ms))),
                                   self.m.alpha_value(self.m.alpha_word(self.m.alpha(ms))), places=15)

    def test_the_alpha_words_mantissa_always_fits(self):
        for ms in (682.6575, 1365.325, 2730.66):
            w = d.alpha_word(d.alpha(ms))
            self.assertLess(w & ((1 << d.AMB) - 1), 1 << d.AMB)
            self.assertGreaterEqual(w & ((1 << d.AMB) - 1), 1 << (d.AMB - 1))
            self.assertAlmostEqual(d._alpha_of(w), d.alpha(ms), delta=d.alpha(ms) * 2 ** -16)

    def test_every_word_over_every_modules_range(self):
        """Each module at its limits and between, in each mode, on and off,
        with and without the key high-pass and a link: the same words, and
        every one fits its width (the model's quantize checks)."""
        grid = {
            "threshold": (d.THRESHOLD_MIN, -30.0, -20.0, -0.5, d.THRESHOLD_MAX),
            "ratio": (d.RATIO_MIN, 1.01, 2.0, 4.0, 19.9, 20.0, 50.0, d.RATIO_MAX),
            "knee": (0.0, 0.05, d.KNEE_MIN_DB, 6.0, d.KNEE_MAX),
            "attack": (d.ATTACK_MIN, 1.0, 10.0, d.ATTACK_MAX),
            "hold": (0.0, 1.0, 500.0, d.HOLD_MAX),
            "release": (d.RELEASE_MIN, 150.0, d.RELEASE_MAX),
            "range": (d.RANGE_MIN_DB, -40.0, -0.1, d.RANGE_MAX),
            "makeup": (0.0, 6.0, d.MAKEUP_MAX),
            "key_hpf": (0.0, 20.0, 150.0, d.KEY_HPF_MAX),
        }
        n = 0
        for mode in (d.COMP, d.EXP, d.GATE):
            for name, values in grid.items():
                for v in values:
                    for on, link in ((1, 0), (0, 0), (1, 31)):
                        p = params(mode=mode, on=on, **{name: v})
                        self.assertEqual(self.server_words(p, link), self.model_words(p, link),
                                         (MODE_NAMES[mode], name, v, on, link))
                        n += 1
        rnd = random.Random(7)
        for _ in range(400):                    # and settings mixed at random
            p = params(mode=rnd.choice((d.COMP, d.EXP, d.GATE)), on=rnd.random() < 0.9,
                       **{k: rnd.choice(v) for k, v in grid.items()})
            link = rnd.randrange(32)
            self.assertEqual(self.server_words(p, link), self.model_words(p, link), p)
            n += 1
        self.assertGreater(n, 700)

    def test_the_identity_is_the_models_with_a_fast_release(self):
        """identity_words: the model's to_identity (no slope, range, makeup),
        plus the server's own: the falling direction at least as fast as
        REMOVE_RELEASE_MS, no hold."""
        for mode in (d.COMP, d.EXP, d.GATE):
            p = params(mode=mode, ratio=8, range=-60, makeup=12, attack=200, release=5000, hold=2000)
            mw = self.m.quantize(self.m.to_identity(self.m.dequantize(self.model_words(p))))
            iw = d.identity_words(self.server_words(p))
            for j in range(14):
                if j in (d.W_ADEC, d.W_HOLD):
                    continue
                self.assertEqual(iw[j], mw[j], (MODE_NAMES[mode], d.WORDS[j]))
            self.assertEqual(iw[d.W_HOLD], 0)
            self.assertGreaterEqual(d._alpha_of(iw[d.W_ADEC]), d.alpha(d.REMOVE_RELEASE_MS) * 0.999)


class WhatTheWordsDo(_Model):
    """The words through the model's bit-true pool and smoother."""

    SIGNAL = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        rnd = random.Random(11)
        full = (1 << 23) - 1
        # loud and quiet, both signs, full scale both ways, silence
        cls.SIGNAL = ([rnd.randint(-full, full) for _ in range(300)] + [full, -full - 1, 0, 1, -1] * 20
                      + [rnd.randint(-2000, 2000) for _ in range(300)])

    def run(self, result=None):
        return super().run(result)

    def through(self, w, signal, pool=None, key=None):
        pool = pool or self.m.FixedPool(1)
        outs = []
        for i, x in enumerate(signal):
            k = x if key is None else key[i]
            o, _m, _g = pool.process([x], [k], [w])
            outs.append(o[0])
        return outs

    def test_every_identity_the_server_writes_is_exact(self):
        """dyn_on 0 (whatever else is set), a compressor at 1:1, an expander
        at 1:1 or with range 0, a gate with range 0, each with makeup 0: the
        output is the input, sample for sample, keyed by itself or by
        something loud."""
        cases = [params(on=0, mode=d.COMP, ratio=100, threshold=-60, makeup=24),
                 params(on=0, mode=d.GATE, range=-80, threshold=0, hold=2000),
                 params(mode=d.COMP, ratio=1.0, threshold=-60),
                 params(mode=d.EXP, ratio=1.0, threshold=0, range=-80),
                 params(mode=d.EXP, ratio=20, threshold=0, range=0),
                 params(mode=d.GATE, range=0, threshold=0),
                 params(mode=d.GATE, range=0, threshold=-60, key_hpf=300)]
        loud = [(1 << 23) - 1] * len(self.SIGNAL)
        for p in cases:
            self.assertTrue(d.is_identity_params(p), p)
            w = d.words(p)
            self.assertTrue(d.is_identity(w), p)
            self.assertEqual(self.through(w, self.SIGNAL), self.SIGNAL, p)
            self.assertEqual(self.through(w, self.SIGNAL, key=loud), self.SIGNAL, p)

    def test_what_isnt_identity_changes_the_sound(self):
        """So that the identity test isn't vacuous: each of these acts."""
        cases = [params(mode=d.COMP, ratio=4, threshold=-40, attack=0.05, release=5),
                 params(mode=d.COMP, ratio=1.0, makeup=6),
                 params(mode=d.EXP, ratio=4, threshold=-6, range=-40, attack=0.05, release=5),
                 params(mode=d.GATE, range=-40, threshold=-6, attack=0.05, release=5)]
        for p in cases:
            self.assertFalse(d.is_identity_params(p), p)
            self.assertFalse(d.is_identity(d.words(p)), p)
            self.assertNotEqual(self.through(d.words(p), self.SIGNAL), self.SIGNAL, p)

    def frames_to_identity(self, p_from, loud_frames=48000 // 2):
        """From p_from sounding in steady state on a loud input, the server's
        identity for it (as a removal or mode change writes it) through the
        smoother: the frames until the output is the input for good."""
        m = self.m
        w_from = d.words(p_from)
        w_to = d.identity_words(w_from)
        pool = m.FixedPool(1)
        sm = m.Smoother(1, init=[w_from])
        x = 0x40_0000                           # -6 dBFS DC: above every threshold here
        for _ in range(loud_frames):            # reduce (or close) fully
            pool.process([x], [x], [w_from])
        _o, meters, _g = pool.process([x], [x], [w_from])
        self.assertGreater(meters[0], 0, "the slot wasn't reducing: the test proves nothing")
        last_off = -1
        limit = int(1.0 * d.FS)
        for f in range(limit):
            (w,) = sm.step([w_to])
            o, _mt, _g = pool.process([x], [x], [w])
            if o[0] != x:
                last_off = f
        return last_off + 1

    def test_a_removal_reaches_identity_within_the_wait(self):
        """The worst user settings (the slowest release and hold): the forced
        20 ms release makes the output exact within settle_s of the words it
        left (the wait before the slot leaves the chain, and a mode change's
        wait): BASE_WAIT_S, a compressor's hold more. Compressor (with and
        without a hold), expander and gate."""
        worst = [params(mode=d.COMP, ratio=100, threshold=-60, knee=0, attack=0.05,
                        release=d.RELEASE_MAX, hold=d.HOLD_MAX, makeup=0.0),
                 params(mode=d.COMP, ratio=100, threshold=-60, attack=0.05,
                        release=d.RELEASE_MAX, makeup=12),
                 params(mode=d.EXP, ratio=20, threshold=0, range=-80, attack=d.ATTACK_MAX,
                        release=d.RELEASE_MIN, hold=d.HOLD_MAX),
                 params(mode=d.GATE, range=-80, threshold=0, attack=d.ATTACK_MAX,
                        release=d.RELEASE_MIN, hold=d.HOLD_MAX)]
        worst.append(params(mode=d.COMP, ratio=100, threshold=-60, knee=0, attack=0.05,
                            release=d.RELEASE_MAX, hold=0.0))
        # The expander and gate reduce on a QUIET key; feed them silence-ish.
        for p in worst:
            if int(p["dyn_mode"]) == d.COMP:
                n = self.frames_to_identity(p)
            else:
                n = self.frames_to_identity_quiet(p)
            self.assertLessEqual(n, d.settle_s(d.words(p)) * d.FS, (p, n))
            if int(p["dyn_mode"]) != d.COMP or not p["dyn_hold"]:
                self.assertLessEqual(n, d.BASE_WAIT_S * d.FS, (p, n))

    def test_a_compressors_hold_needs_the_longer_wait(self):
        """A hold already counting isn't cut short by the identity's hold 0:
        the base wait alone isn't enough, the hold's is."""
        p = params(mode=d.COMP, ratio=100, threshold=-60, attack=0.05, release=150, hold=500)
        n = self.frames_to_identity(p)
        self.assertGreater(n, d.BASE_WAIT_S * d.FS)
        self.assertLessEqual(n, d.settle_s(d.words(p)) * d.FS)
        self.assertAlmostEqual(d.settle_s(d.words(p)), d.BASE_WAIT_S + 0.5)
        self.assertEqual(d.settle_s(d.words(params(mode=d.GATE, range=-40, hold=500))), d.BASE_WAIT_S)

    def frames_to_identity_quiet(self, p_from):
        """frames_to_identity for an expander or gate: reducing needs a quiet
        key, so the key is quiet while the signal measured is loud."""
        m = self.m
        w_from = d.words(p_from)
        w_to = d.identity_words(w_from)
        pool = m.FixedPool(1)
        sm = m.Smoother(1, init=[w_from])
        x, k = 0x40_0000, 0x10                  # the output measured on x; the detector sees k
        for _ in range(int(3.0 * d.FS)):        # closed fully (the slowest attack is 200 ms)
            pool.process([x], [k], [w_from])
        _o, meters, _g = pool.process([x], [k], [w_from])
        self.assertGreater(meters[0], 0, "the slot wasn't reducing: the test proves nothing")
        last_off = -1
        for f in range(int(1.0 * d.FS)):
            (w,) = sm.step([w_to])
            o, _mt, _g = pool.process([x], [k], [w])
            if o[0] != x:
                last_off = f
        return last_off + 1

    def test_the_users_own_release_would_be_too_slow(self):
        """Without the forced release (the user's 5 s), the same removal is
        nowhere near exact by FADE_S: the forced release is what makes the
        wait enough."""
        m = self.m
        p = params(mode=d.COMP, ratio=100, threshold=-60, attack=0.05, release=d.RELEASE_MAX)
        w_from = d.words(p)
        w_slow = list(w_from)
        w_slow[d.W_S] = w_slow[d.W_RHO] = w_slow[d.W_MAKEUP] = 0     # the model's to_identity only
        pool = m.FixedPool(1)
        sm = m.Smoother(1, init=[w_from])
        x = 0x40_0000
        for _ in range(48000 // 2):
            pool.process([x], [x], [w_from])
        for _ in range(int(d.FADE_S * d.FS)):
            (w,) = sm.step([tuple(w_slow)])
            o, _mt, _g = pool.process([x], [x], [w])
        self.assertNotEqual(o[0], x)


class Plans(unittest.TestCase):
    def test_equal_words_need_nothing(self):
        w = d.words(params(ratio=4))
        self.assertEqual(d.steps(w, w), [])

    def test_the_same_mode_goes_at_once(self):
        a, b = d.words(params(ratio=4)), d.words(params(ratio=8, threshold=-30))
        self.assertEqual(d.steps(a, b), [b])

    def test_a_mode_change_goes_through_identity_in_the_old_mode(self):
        a = d.words(params(mode=d.COMP, ratio=4, makeup=3))
        b = d.words(params(mode=d.GATE, range=-40))
        s = d.steps(a, b)
        self.assertEqual(len(s), 2)
        self.assertEqual(s[0], d.identity_words(a))
        self.assertEqual(d.mode_of(s[0]), d.COMP)
        self.assertTrue(d.is_identity(s[0]))
        self.assertEqual(s[1], b)

    def test_a_mode_change_from_identity_goes_at_once(self):
        a = d.words(params(mode=d.COMP, ratio=1.0))
        b = d.words(params(mode=d.GATE, range=-40))
        self.assertEqual(d.steps(a, b), [b])
        off = d.words(params(on=0, mode=d.GATE, range=-40))
        self.assertEqual(d.steps(off, d.words(params(mode=d.COMP, ratio=4))), [d.words(params(mode=d.COMP, ratio=4))])

    def test_the_reset_bank_is_identity(self):
        self.assertTrue(d.is_identity((0,) * 14))

    def test_a_gate_with_a_slope_of_zero_but_a_range_isnt_identity(self):
        g = d.words(params(mode=d.GATE, range=-40))
        self.assertEqual(g[d.W_S], 0)
        self.assertFalse(d.is_identity(g))

    def test_the_link_goes_into_the_control_word(self):
        w = d.words(params(ratio=4, key_hpf=100), link=17)
        self.assertEqual(w[d.W_CTL], (17 << 3) | (1 << 2) | d.COMP)


class FakeHW:
    def __init__(self):
        self.writes = []

    def set_words(self, words):
        self.writes.append(dict(words))


class FakeBackend:
    def __init__(self, params):
        self.params, self.state = params, None

    def params_of(self, slot, state):
        return dict(self.params[slot])


class Driver(unittest.TestCase):
    """The server's DynPoolDriver on a fake window and a fake clock."""

    def setUp(self):
        import osc_mixer_server as srv
        srv.log = lambda m: None
        self.srv = srv
        self.t = [0.0]
        self.hw = FakeHW()
        self.drv = srv.DynPoolDriver(self.hw, 2, now=lambda: self.t[0])
        self.backend = FakeBackend({0: params(), 1: params()})
        self.drv.backend = self.backend

    def set(self, slot=0, direct=False, **kw):
        self.backend.params[slot] = params(**kw)
        self.drv.write({slot: dict(self.backend.params[slot])}, direct=direct)

    def tick(self, dt):
        self.t[0] += dt
        self.drv.run_due(self.t[0])

    def slot_words(self, write, slot=0):
        return tuple(write[d.register(slot, j)] for j in range(14))

    def last(self, slot=0):
        return tuple(self.drv.cur[slot])

    def test_the_defaults_are_an_identity_written_at_once(self):
        """The defaults aren't the all-zero reset bank (a threshold, a knee,
        a release), but both are identity: written at once, no wait, and a
        second write of the same changes nothing."""
        self.set()
        self.assertEqual(len(self.hw.writes), 1)
        self.assertTrue(d.is_identity(self.last()))
        self.assertEqual(self.drv.busy, {})
        self.set()
        self.assertEqual(len(self.hw.writes), 1)

    def test_a_change_in_the_same_mode_goes_at_once_only_its_slot(self):
        self.set(ratio=4)
        self.assertEqual(len(self.hw.writes), 1)
        self.assertEqual(set(self.hw.writes[0]), {d.register(0, j) for j in range(14)})
        want = d.bank(0, d.words(params(ratio=4)))
        self.assertEqual(self.slot_words(self.hw.writes[0]), tuple(want[d.register(0, j)] for j in range(14)))
        self.set(ratio=8)
        self.assertEqual(len(self.hw.writes), 2)
        self.assertEqual(self.last(), d.words(params(ratio=8)))

    def test_a_mode_change_waits_the_base_wait(self):
        self.set(ratio=4, makeup=3)
        n = len(self.hw.writes)
        self.set(mode=d.GATE, range=-40)
        self.assertEqual(self.last(), d.identity_words(d.words(params(ratio=4, makeup=3))))
        self.tick(d.BASE_WAIT_S - 0.01)
        self.assertEqual(len(self.hw.writes), n + 1)    # not yet
        self.tick(0.02)
        self.assertEqual(self.last(), d.words(params(mode=d.GATE, range=-40)))

    def test_a_compressors_mode_change_waits_its_hold_too(self):
        self.set(ratio=4, hold=500)
        n = len(self.hw.writes)
        self.set(mode=d.GATE, range=-40)
        self.tick(d.BASE_WAIT_S + 0.49)
        self.assertEqual(len(self.hw.writes), n + 1)    # still holding
        self.tick(0.02)
        self.assertEqual(self.last(), d.words(params(mode=d.GATE, range=-40)))

    def test_a_change_during_the_wait_lands_at_its_end(self):
        self.set(ratio=4)
        self.set(mode=d.GATE, range=-40)
        self.set(mode=d.GATE, range=-20)               # busy: not written now
        self.assertTrue(d.is_identity(self.last()))
        self.tick(d.BASE_WAIT_S + 0.01)
        self.assertEqual(self.last(), d.words(params(mode=d.GATE, range=-20)))

    def test_a_recall_goes_at_once(self):
        self.set(ratio=4)
        self.set(direct=True, mode=d.GATE, range=-40)
        self.assertEqual(self.last(), d.words(params(mode=d.GATE, range=-40)))

    def test_the_link_id_goes_into_the_words(self):
        self.drv.link_of = lambda s: 5
        self.set(ratio=4)
        self.assertEqual(self.last()[d.W_CTL] >> 3, 5)

    def test_settle_of_is_the_hold_of_what_went_to_identity(self):
        self.assertEqual(self.drv.settle_of(0), d.BASE_WAIT_S)          # never sounded
        self.set(ratio=4, hold=500)
        self.assertEqual(self.drv.settle_of(0), d.BASE_WAIT_S)          # sounding: none recorded
        self.set(ratio=1.0, hold=500)                                    # to identity (a removal writes this)
        self.assertTrue(d.is_identity(self.last()))
        self.assertAlmostEqual(self.drv.settle_of(0), d.BASE_WAIT_S + 0.5)
        self.set(ratio=1.0, threshold=-30)                               # identity to identity: still holding
        self.assertAlmostEqual(self.drv.settle_of(0), d.BASE_WAIT_S + 0.5)
        self.set(ratio=4)                                                # sounding again: forgotten
        self.assertEqual(self.drv.settle_of(0), d.BASE_WAIT_S)
        self.assertEqual(self.drv.settle_of(1), d.BASE_WAIT_S)          # the other slot untouched

    def test_the_removals_wait_asks_the_driver(self):
        """InsertWorker.fade_of: the longest of the smoother's, the type's and
        what the driver knows (a compressor's hold)."""
        srv = self.srv
        self.set(ratio=4, hold=500)
        self.set(ratio=1.0, hold=500)

        class B:
            pass
        dyn, gain = B(), B()
        dyn.ptype, dyn.driver = B(), self.drv
        dyn.ptype.fade_s = d.FADE_S
        gain.ptype, gain.driver = B(), None
        gain.ptype.fade_s = 0.0

        class W:
            backends = {"dyn": dyn, "gain": gain}
        self.assertAlmostEqual(srv.InsertWorker.fade_of(W(), [("dyn", 0)]), d.BASE_WAIT_S + 0.5)
        self.assertAlmostEqual(srv.InsertWorker.fade_of(W(), [("dyn", 1)]), d.FADE_S)
        self.assertAlmostEqual(srv.InsertWorker.fade_of(W(), [("gain", 3)]), srv.FADE_S)


class Registers(unittest.TestCase):
    def test_every_word_of_every_slot_has_its_own_register(self):
        regs = [d.register(s, j) for s in range(32) for j in range(14)]
        self.assertEqual(len(set(regs)), 32 * 14)
        self.assertLess(max(regs), 2 * 32 * d.NL)
        self.assertLessEqual(max(regs) * 4, 0xFFF)            # inside the 4 KB window

    def test_the_lanes_are_the_blocks(self):
        """lib_dynamics_pkg: entry A lanes 7-10 ctl, hpf g/a1/k; entry B
        lanes 0-9 t ... hold (the top testbench writes t at (2s+1)*11+0)."""
        self.assertEqual([d.register(0, j) for j in (d.W_CTL, d.W_HG, d.W_HA1, d.W_HK)], [7, 8, 9, 10])
        self.assertEqual([d.register(0, j) for j in (d.W_T, d.W_S, d.W_HW, d.W_INV2W, d.W_RHO, d.W_HYST,
                                                     d.W_MAKEUP, d.W_AINC, d.W_ADEC, d.W_HOLD)],
                         list(range(11, 21)))
        self.assertEqual(d.register(5, d.W_T), (2 * 5 + 1) * 11)

    def test_signed_words_go_as_23_bit_twos_complement(self):
        w = d.words(params(ratio=100, threshold=-30, knee=0, attack=0, release=0))
        b = d.bank(3, w)
        self.assertEqual(w[d.W_T], -326559)                   # the top testbench's word
        self.assertEqual(b[d.register(3, d.W_T)], -326559 & ((1 << 23) - 1))
        self.assertTrue(all(0 <= v < 1 << 23 for v in b.values()))

    def test_the_top_testbenchs_compressor(self):
        """tb_top_windows writes these words for inf:1 at -30 dBFS, hard knee,
        instant ballistics (from the model): the server's are the same."""
        w = d.words(params(ratio=100, threshold=-30, knee=0, attack=0, release=0))
        self.assertEqual((w[d.W_T], w[d.W_S], w[d.W_RHO], w[d.W_HYST], w[d.W_MAKEUP]),
                         (-326559, 4096, 2096497, 32656, 0))


class Keys(unittest.TestCase):
    def test_labels_follow_the_counts(self):
        self.assertEqual(d.key_labels(2, 1), ("Self", "Input 1", "Input 2", "Bus 1"))
        self.assertEqual(len(d.key_labels(20, 20)), 41)

    def test_a_key_names_a_channel(self):
        self.assertIsNone(d.key_of(params(key=0), 4, 2))
        self.assertEqual(d.key_of(params(key=1), 4, 2), ("inputChannel", 0))
        self.assertEqual(d.key_of(params(key=4), 4, 2), ("inputChannel", 3))
        self.assertEqual(d.key_of(params(key=5), 4, 2), ("busChannel", 0))
        self.assertEqual(d.key_of(params(key=6), 4, 2), ("busChannel", 1))
        self.assertIsNone(d.key_of(params(key=7), 4, 2))      # beyond the counts: itself
        self.assertIsNone(d.key_of(params(key=-1), 4, 2))


class Modules(unittest.TestCase):
    class Spec:
        def __init__(self, kind, **kw):
            self.kind = kind
            self.__dict__.update(kw)

    def specs(self, n_in=4, n_bus=2):
        return d.module_specs(self.Spec, n_in, n_bus)

    def test_the_twelve_modules(self):
        s = self.specs()
        self.assertEqual(list(s), list(d.DEFAULTS))
        self.assertEqual(len(s), 12)

    def test_every_default_together_is_identity(self):
        defaults = {k: v.default for k, v in self.specs().items()}
        self.assertTrue(d.is_identity_params(defaults))
        self.assertEqual(defaults, d.DEFAULTS)

    def test_only_the_key_isnt_linked(self):
        s = self.specs()
        self.assertEqual([k for k, v in s.items() if not v.linked], ["dyn_key"])
        self.assertTrue(all(v.group == "dyn" for v in s.values()))

    def test_the_key_and_mode_options(self):
        s = self.specs(3, 2)
        self.assertEqual(s["dyn_key"].option_labels, d.key_labels(3, 2))
        self.assertEqual(len(s["dyn_key"].options), 6)
        self.assertEqual(s["dyn_mode"].option_labels, ("Compressor", "Expander", "Gate"))

    def test_every_default_is_inside_its_range(self):
        for k, v in self.specs().items():
            if v.kind == "float":
                self.assertLessEqual(v.min, v.default, k)
                self.assertLessEqual(v.default, v.max, k)


class Meter(unittest.TestCase):
    def test_the_reduction_in_centibels(self):
        self.assertEqual(d.reduction_centibels(0), 0)
        self.assertEqual(d.reduction_centibels(1 << d.LF), 602)          # one log2 unit = 6.02 dB
        self.assertEqual(d.reduction_centibels(123849), 1138)            # the top testbench's meter: 11.38 dB
        self.assertEqual(d.reduction_centibels(-5), 0)
        self.assertEqual(d.reduction_centibels(1 << 30), 32767)


if __name__ == "__main__":
    unittest.main()
