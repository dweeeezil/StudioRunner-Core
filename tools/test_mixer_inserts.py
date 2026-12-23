#!/usr/bin/env python3
"""
Tests for mixer_inserts.py: the `inserts` value, allocation, virtual groups,
the router's tables (the same entries tb_insert_router's model expects) and
the edit plans. Standard library only.

    python3 -m unittest -v test_mixer_inserts        (from tools/)
"""

import unittest

import mixer_inserts as mi
from mixer_params import ModuleSpec

LEVEL = ModuleSpec("float", unit="dB", min=-90.0, max=6.0, default=0.0, linked=True)


def pools(slots=4, eq=False):
    p = {"gain": mi.PoolType("gain", slots, {"gain_level": LEVEL}, {"gain_level": 0.0}, 0)}
    if eq:
        p["eq"] = mi.PoolType("eq", slots, {"eq_gain": LEVEL}, {"eq_gain": 0.0}, 1)
    return p


def ins(k=3, slots=4, eq=False, n=4):
    return mi.Inserts(k, pools(slots, eq), {z: n for z in mi.ZONES})


def setc(x, zone, ch, text, members=None):
    res = x.resolve(zone, ch, text, members or [ch])
    x.commit(res)
    return res


class Parse(unittest.TestCase):
    def test_forms_and_canonical(self):
        p = pools(eq=True)
        self.assertEqual(mi.parse("  gain   eq:2 gain:0 ", p, 3), [("gain", None), ("eq", 2), ("gain", 0)])
        self.assertEqual(mi.parse("", p, 3), [])
        self.assertEqual(mi.fmt([("gain", 1), ("eq", 0)]), "gain:1 eq:0")
        self.assertEqual(mi.fmt([]), "")

    def test_refusals(self):
        p = pools()
        for text, reason in (("dyn", "no insert type 'dyn'"), ("gain:", "is not"), ("Gain", "is not"),
                             ("gain:x", "is not"), ("gain:4", "slots 0..3"), ("gain:1 gain:1", "twice"),
                             ("gain gain gain gain", "at most 3"), ("gain;1", "is not")):
            with self.assertRaises(mi.InsertRefused) as cm:
                mi.parse(text, p, 3)
            self.assertIn(reason, str(cm.exception), text)
        with self.assertRaises(mi.InsertRefused):
            mi.parse(5.0, p, 3)


class Allocate(unittest.TestCase):
    def test_new_slots_lowest_first_and_kept_ones_stay(self):
        x = ins()
        self.assertEqual(setc(x, "busChannel", 2, "gain gain").chains[("busChannel", 2)],
                         [("gain", 0), ("gain", 1)])
        res = setc(x, "busChannel", 2, "gain gain:1 gain:0")
        self.assertEqual(res.chains[("busChannel", 2)], [("gain", 2), ("gain", 1), ("gain", 0)])
        self.assertEqual(res.added, [("gain", 2)])
        self.assertEqual(x.owner[("gain", 0)], ("busChannel", 2, 2))

    def test_removed_slots_go_free(self):
        x = ins()
        setc(x, "inputChannel", 0, "gain gain")
        res = setc(x, "inputChannel", 0, "gain:1")
        self.assertEqual(res.freed, [("gain", 0)])
        self.assertFalse(x.is_used("gain", 0))
        self.assertEqual(x.free_slots("gain"), [0, 2, 3])

    def test_a_slot_that_isnt_this_channels(self):
        x = ins()
        setc(x, "inputChannel", 0, "gain")
        for text, reason in (("gain:0", "on inputChannel/0"), ("gain:3", "free")):
            with self.assertRaises(mi.InsertRefused) as cm:
                x.resolve("inputChannel", 1, text, [1])
            self.assertIn(reason, str(cm.exception))

    def test_every_slot_then_no_free_slot_and_nothing_changed(self):
        x = ins(k=3, slots=4)
        setc(x, "inputChannel", 0, "gain gain gain")
        setc(x, "busChannel", 0, "gain")
        before = dict(x.chains)
        with self.assertRaises(mi.InsertRefused) as cm:
            x.resolve("outputChannel", 1, "gain", [1])
        self.assertEqual(str(cm.exception), "no free gain slot")
        self.assertEqual(x.chains, before)

    def test_a_freed_slot_isnt_reused_in_the_same_edit(self):
        x = ins(k=3, slots=2)
        setc(x, "inputChannel", 0, "gain gain")
        with self.assertRaises(mi.InsertRefused):        # gain:0 leaving can't be the new one
            x.resolve("inputChannel", 0, "gain gain:1", [0])
        res = setc(x, "inputChannel", 0, "gain:1")
        self.assertEqual(res.freed, [("gain", 0)])


class Groups(unittest.TestCase):
    def test_members_get_the_structure_with_their_own_slots(self):
        x = ins(k=3, slots=8, eq=True)
        res = setc(x, "inputChannel", 0, "gain eq", members=[0, 1])
        self.assertEqual(res.chains[("inputChannel", 0)], [("gain", 0), ("eq", 0)])
        self.assertEqual(res.chains[("inputChannel", 1)], [("gain", 1), ("eq", 1)])
        self.assertEqual(res.added, [("gain", 0), ("eq", 0), ("gain", 1), ("eq", 1)])
        self.assertEqual(res.copies, {("gain", 1): ("gain", 0), ("eq", 1): ("eq", 0)})

    def test_kept_positions_keep_the_members_slots(self):
        x = ins(k=3, slots=8, eq=True)
        setc(x, "inputChannel", 0, "gain eq", members=[0, 1])
        res = setc(x, "inputChannel", 1, "eq:1 gain gain:1", members=[0, 1])   # reorder + add, from member 1
        self.assertEqual(res.chains[("inputChannel", 1)], [("eq", 1), ("gain", 2), ("gain", 1)])
        self.assertEqual(res.chains[("inputChannel", 0)], [("eq", 0), ("gain", 3), ("gain", 0)])
        self.assertEqual(res.copies, {("eq", 0): ("eq", 1), ("gain", 3): ("gain", 2), ("gain", 0): ("gain", 1)})

    def test_a_member_out_of_step_gets_new_slots_where_types_differ(self):
        x = ins(k=3, slots=8, eq=True)
        setc(x, "inputChannel", 0, "gain")
        setc(x, "inputChannel", 1, "eq")                  # not grouped yet: different chains
        res = setc(x, "inputChannel", 0, "gain:0 gain", members=[0, 1])
        self.assertEqual(res.chains[("inputChannel", 1)], [("gain", 2), ("gain", 3)])
        self.assertIn(("eq", 0), res.freed)

    def test_all_members_or_none(self):
        x = ins(k=3, slots=3)
        setc(x, "busChannel", 3, "gain gain")
        before = dict(x.chains)
        with self.assertRaises(mi.InsertRefused) as cm:
            x.resolve("inputChannel", 0, "gain", [0, 1])
        self.assertEqual(str(cm.exception), "no free gain slot (the group needs 2, 1 free)")
        self.assertEqual(x.chains, before)


class Tables(unittest.TestCase):
    """The words tb_insert_router's model reads: heads at age K - n, each next
    slot the previous, RETURN the last; pool p slot s at 3N + p*S + s."""

    def test_chains_to_words(self):
        x = ins(k=3, slots=4, eq=True, n=4)
        setc(x, "busChannel", 2, "gain eq gain")          # gain:0 -> eq:0 -> gain:1
        setc(x, "outputChannel", 0, "eq")                 # eq:1
        w = x.tables()
        self.assertEqual(len(w), 3 * 4 + 2 * 4)
        src = 12
        self.assertEqual(w[src + 0], mi.entry_zone("busChannel", 2, 0))       # head: age K - 3
        self.assertEqual(w[src + 4 + 0], mi.entry_slot(0, 0))                  # eq:0 <- gain:0
        self.assertEqual(w[src + 1], mi.entry_slot(1, 0))                      # gain:1 <- eq:0
        self.assertEqual(w[4 + 2], mi.entry_slot(0, 1))                        # bus 2 returns gain:1
        self.assertEqual(w[src + 4 + 1], mi.entry_zone("outputChannel", 0, 2)) # age K - 1
        self.assertEqual(w[8 + 0], mi.entry_slot(1, 1))
        self.assertEqual(sum(1 for v in w.values() if v), 6)                   # the rest: dry / silent

    def test_entry_format(self):
        self.assertEqual(mi.entry_zone("busChannel", 10, 7), 0x1_1_7_0A)       # kind 1, zone 1, age 7, ch 10
        self.assertEqual(mi.entry_slot(0, 3), 0x2_0_0_03)


class Plans(unittest.TestCase):
    def kinds(self, plan):
        return [s[0] for s in plan]

    def test_classify(self):
        A, B, C = ("gain", 0), ("gain", 1), ("gain", 2)
        for old, new, want in (([], [A], "exact"), ([A], [B, A], "exact"), ([B, A], [A], "exact"),
                               ([A], [], "exact"), ([A, B], [C, B], "exact"), ([A], [A], "none"),
                               ([A, B], [B, A], "dip"), ([A, B], [A], "dip"), ([A], [A, B], "dip"),
                               ([A, B], [A, C, B], "dip")):
            self.assertEqual(mi.classify(old, new), want, (old, new))

    def test_front_add_has_no_dip(self):
        x = ins()
        setc(x, "inputChannel", 0, "gain")
        plan = x.plan(setc(x, "inputChannel", 0, "gain gain:0"))
        self.assertEqual(self.kinds(plan), ["wait_fade", "tables", "settle", "params"])
        self.assertEqual(plan[3][1], [("gain", 1)])

    def test_front_remove_fades_the_slot_first(self):
        x = ins()
        setc(x, "inputChannel", 0, "gain gain")
        plan = x.plan(setc(x, "inputChannel", 0, "gain:1"))
        self.assertEqual(self.kinds(plan), ["identity", "wait_fade", "tables", "settle", "freed"])
        self.assertEqual(plan[0][1], [("gain", 0)])

    def test_reorder_dips_and_restores(self):
        x = ins()
        setc(x, "busChannel", 1, "gain gain")
        plan = x.plan(setc(x, "busChannel", 1, "gain:1 gain:0"))
        self.assertEqual(self.kinds(plan), ["dip", "wait_fade", "tables", "settle", "restore"])
        self.assertEqual(plan[0][1], [("busChannel", 1)])

    def test_the_tables_are_the_new_ones(self):
        x = ins()
        res = setc(x, "inputChannel", 3, "gain")
        tables = next(s[1] for s in x.plan(res) if s[0] == "tables")
        self.assertEqual(tables, x.tables())
        self.assertEqual(tables[3], mi.entry_slot(0, 0))


def keyed_pools(slots=4, second_keyed=False):
    """gain (pool 0), eq (pool 1, keyed if second_keyed), dyn (pool 2, keyed, linked)."""
    p = pools(slots, eq=True)
    if second_keyed:
        p["eq"] = mi.PoolType("eq", slots, {"eq_gain": LEVEL}, {"eq_gain": 0.0}, 1, keyed=True)
    p["dyn"] = mi.PoolType("dyn", slots, {"gain_level": LEVEL}, {"gain_level": 0.0}, 2,
                           keyed=True, links=True)
    return p


class Keys(unittest.TestCase):
    """The KEY entries (docs/dynamics_proposal_2026-11-22.md sec. 11.1): the
    layout tb_insert_router's model reads, the ages, the clamps."""
    K, S, N = 8, 4, 4

    def x(self, second_keyed=False):
        return mi.Inserts(self.K, keyed_pools(self.S, second_keyed), {z: self.N for z in mi.ZONES})

    def key_base(self, x, typ="dyn"):
        """Where the router finds a keyed pool's KEY table: after every zone's
        entry and every pool's SOURCE table, keyed pools in index order."""
        n_zones = sum(x.n[z] for z in mi.ZONES)
        n_src = sum(p.slots for p in x.pools.values())
        keyed = sorted((p.index, t) for t, p in x.pools.items() if p.keyed)
        off = n_zones + n_src
        for _i, t in keyed:
            if t == typ:
                return off
            off += x.pools[t].slots
        raise KeyError(typ)

    def test_the_table_has_room_for_every_key_and_none_means_its_own_input(self):
        x = self.x()
        setc(x, "inputChannel", 0, "dyn")
        t = x.tables(lambda typ, s: None)
        self.assertEqual(len(t), 3 * self.N + 3 * self.S + self.S)
        self.assertTrue(all(t[self.key_base(x) + s] == 0 for s in range(self.S)))

    def test_a_key_of_the_same_zone_is_read_at_the_slots_own_age(self):
        """Sample-exact: the key at the age the slot's main sample has."""
        K = self.K
        x = self.x()
        setc(x, "inputChannel", 0, "gain eq dyn")          # dyn at position 2 of 3
        setc(x, "inputChannel", 1, "dyn")                  # alone: position 0 of 1
        slot0 = x.chain("inputChannel", 0)[2][1]
        slot1 = x.chain("inputChannel", 1)[0][1]
        keys = {slot0: ("inputChannel", 3), slot1: ("inputChannel", 2)}
        t = x.tables(lambda typ, s: keys.get(s) if typ == "dyn" else None)
        kb = self.key_base(x)
        self.assertEqual(t[kb + slot0], mi.entry_zone("inputChannel", 3, K - 3 + 2))
        self.assertEqual(t[kb + slot1], mi.entry_zone("inputChannel", 2, K - 1))
        # the same age as the head of input 1's chain reads its own input at
        src1 = 3 * self.N + 2 * self.S + slot1
        self.assertEqual(t[src1], mi.entry_zone("inputChannel", 1, K - 1))

    def test_a_key_of_an_earlier_zone_is_clamped_to_the_oldest(self):
        x = self.x()
        setc(x, "busChannel", 0, "dyn")
        s = x.chain("busChannel", 0)[0][1]
        t = x.tables(lambda typ, sl: ("inputChannel", 1) if (typ, sl) == ("dyn", s) else None)
        self.assertEqual(t[self.key_base(x) + s], mi.entry_zone("inputChannel", 1, self.K))
        # two zones back: clamped too
        x = self.x()
        setc(x, "outputChannel", 2, "dyn")
        s = x.chain("outputChannel", 2)[0][1]
        t = x.tables(lambda typ, sl: ("inputChannel", 0) if (typ, sl) == ("dyn", s) else None)
        self.assertEqual(t[self.key_base(x) + s], mi.entry_zone("inputChannel", 0, self.K))

    def test_a_key_of_a_later_zone_is_clamped_to_the_newest(self):
        x = self.x()
        setc(x, "inputChannel", 3, "dyn")
        s = x.chain("inputChannel", 3)[0][1]
        t = x.tables(lambda typ, sl: ("busChannel", 2) if (typ, sl) == ("dyn", s) else None)
        self.assertEqual(t[self.key_base(x) + s], mi.entry_zone("busChannel", 2, 0))

    def test_a_key_the_mixer_lacks_is_its_own_input(self):
        x = self.x()
        setc(x, "inputChannel", 0, "dyn")
        s = x.chain("inputChannel", 0)[0][1]
        for key in (("inputChannel", self.N), ("busChannel", -1), ("nope", 0)):
            t = x.tables(lambda typ, sl: key)
            self.assertEqual(t[self.key_base(x) + s], 0, key)

    def test_a_free_slot_has_no_key(self):
        x = self.x()
        t = x.tables(lambda typ, sl: ("inputChannel", 0))
        self.assertTrue(all(t[self.key_base(x) + s] == 0 for s in range(self.S)))

    def test_two_keyed_pools_in_index_order(self):
        x = self.x(second_keyed=True)
        self.assertEqual(self.key_base(x, "eq") + self.S, self.key_base(x, "dyn"))
        setc(x, "inputChannel", 0, "eq dyn")
        e_s, d_s = x.chain("inputChannel", 0)[0][1], x.chain("inputChannel", 0)[1][1]
        keys = {("eq", e_s): ("inputChannel", 1), ("dyn", d_s): ("inputChannel", 2)}
        t = x.tables(lambda typ, sl: keys.get((typ, sl)))
        self.assertEqual(t[self.key_base(x, "eq") + e_s], mi.entry_zone("inputChannel", 1, self.K - 2))
        self.assertEqual(t[self.key_base(x, "dyn") + d_s], mi.entry_zone("inputChannel", 2, self.K - 1))
        self.assertEqual(len(t), 3 * self.N + 3 * self.S + 2 * self.S)

    def test_the_stored_key_of_is_used_by_default(self):
        x = self.x()
        setc(x, "inputChannel", 0, "dyn")
        s = x.chain("inputChannel", 0)[0][1]
        x.key_of = lambda typ, sl: ("inputChannel", 2)
        self.assertEqual(x.tables()[self.key_base(x) + s], mi.entry_zone("inputChannel", 2, self.K - 1))


class Links(unittest.TestCase):
    """Linked detectors: the same chain position on the members of a
    virtual group share an id."""

    def x(self, slots=8):
        return mi.Inserts(3, keyed_pools(slots), {z: 4 for z in mi.ZONES})

    def test_a_groups_members_share_an_id_others_dont(self):
        x = self.x()
        setc(x, "inputChannel", 0, "gain dyn", members=[0, 1])
        setc(x, "inputChannel", 2, "dyn")
        groups = {("inputChannel", 0): 1, ("inputChannel", 1): 1}
        links = x.links("dyn", lambda z, c: groups.get((z, c), 0))
        a, b = x.chain("inputChannel", 0)[1][1], x.chain("inputChannel", 1)[1][1]
        c = x.chain("inputChannel", 2)[0][1]
        self.assertNotEqual(a, b)
        self.assertEqual(links[a], 1)
        self.assertEqual(links[b], 1)
        self.assertEqual(links[c], 0)
        self.assertEqual(sum(1 for v in links.values() if v), 2)

    def test_two_positions_and_two_groups_get_their_own_ids_in_a_stable_order(self):
        x = self.x()
        setc(x, "busChannel", 0, "dyn dyn", members=[0, 1])
        setc(x, "inputChannel", 2, "dyn", members=[2, 3])
        groups = {("busChannel", 0): 5, ("busChannel", 1): 5, ("inputChannel", 2): 2, ("inputChannel", 3): 2}
        links = x.links("dyn", lambda z, c: groups.get((z, c), 0))
        ids = lambda z, ch, pos: links[x.chain(z, ch)[pos][1]]
        self.assertEqual((ids("inputChannel", 2, 0), ids("inputChannel", 3, 0)), (1, 1))   # inputs first
        self.assertEqual((ids("busChannel", 0, 0), ids("busChannel", 1, 0)), (2, 2))
        self.assertEqual((ids("busChannel", 0, 1), ids("busChannel", 1, 1)), (3, 3))

    def test_a_group_member_alone_with_the_type_has_no_link(self):
        x = self.x()
        setc(x, "inputChannel", 0, "dyn")
        groups = {("inputChannel", 0): 1, ("inputChannel", 1): 1}
        links = x.links("dyn", lambda z, c: groups.get((z, c), 0))
        self.assertTrue(all(v == 0 for v in links.values()))

    def test_a_type_without_links_has_none(self):
        x = self.x()
        setc(x, "inputChannel", 0, "gain", members=[0, 1])
        links = x.links("gain", lambda z, c: 1)
        self.assertTrue(all(v == 0 for v in links.values()))

    def test_ids_stay_within_31(self):
        x = mi.Inserts(3, keyed_pools(64), {z: 40 for z in mi.ZONES})
        groups = {}
        for g in range(32):                                    # 32 groups of two inputs
            setc(x, "inputChannel", 2 * g, "dyn", members=[2 * g, 2 * g + 1])
            groups[("inputChannel", 2 * g)] = groups[("inputChannel", 2 * g + 1)] = g + 1
        links = x.links("dyn", lambda z, c: groups.get((z, c), 0))
        self.assertEqual(max(links.values()), 31)
        self.assertEqual(sum(1 for v in links.values() if v), 62)    # the 32nd group is unlinked


class Load(unittest.TestCase):
    def test_bad_entries_dropped_with_notes(self):
        x = ins(k=2)
        notes, canon = x.load({("inputChannel", 0): "gain:1  gain:0", ("busChannel", 0): "gain:1",
                               ("outputChannel", 0): "dyn:0", ("outputChannel", 1): "gain"})
        self.assertEqual(x.chain("inputChannel", 0), [("gain", 1), ("gain", 0)])
        self.assertEqual(x.chain("busChannel", 0), [])                 # gain:1 is input 0's
        self.assertEqual(canon[("inputChannel", 0)], "gain:1 gain:0")  # canonical spacing
        self.assertEqual(canon[("busChannel", 0)], "")
        self.assertEqual(canon[("outputChannel", 0)], "")
        self.assertEqual(canon[("outputChannel", 1)], "")              # no slot named
        self.assertEqual(len(notes), 3)


if __name__ == "__main__":
    unittest.main()
