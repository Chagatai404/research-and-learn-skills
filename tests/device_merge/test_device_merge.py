import itertools
import random
import unittest

from runtime.documents.device_merge import MergeResult, merge_pages

FIELDS = {"title"}
LISTS = ["strokes", "texts"]


def run(original=(), metas=None, files=None, max_pages=50):
    return merge_pages(list(original), metas or {}, files or {}, page_fields=FIELDS,
                       element_lists=LISTS, max_pages=max_pages)


def meta(pages=(), files=None):
    return ({"pages": list(pages), "files": files or {}}, "meta.json")


def pf(rev=1, vv=None, tomb=(), **lists):
    rec = {"rev": rev, "vv": vv or {}, "tomb": list(tomb)}
    rec.update(lists)
    return rec


def entry(record, h="h", path="p"):
    return (record, h, path)


def listing(*pairs):
    """{page: {rev, hash}} for (page, rev) pairs with hash 'h'."""
    return {p: {"rev": r, "hash": "h"} for p, r in pairs}


def el(eid, d=None, **extra):
    out = {"id": eid, **extra}
    if d is not None:
        out["d"] = d
    return out


def texts(result, index=0):
    return [(e["id"], e.get("v")) for e in result.pages[index][0]["texts"]]


class Basics(unittest.TestCase):
    def test_original_order_and_fields(self):
        r = run([{"id": "a", "title": "A", "junk": 1}, {"id": "b", "title": "B"}])
        self.assertIsInstance(r, MergeResult)
        self.assertEqual([p[0]["id"] for p in r.pages], ["a", "b"])
        self.assertEqual(r.pages[0][0], {"id": "a", "title": "A", "strokes": [], "texts": []})
        self.assertEqual(r.pages[0][1], [])

    def test_register_highest_clock_then_device(self):
        orig = [{"id": "a", "title": "O"}]
        m = {"x": meta([{"id": "a", "c": 3, "key": "k", "title": "X"}]),
             "y": meta([{"id": "a", "c": 3, "key": "k", "title": "Y"}]),
             "z": meta([{"id": "a", "c": 2, "key": "k", "title": "Z"}])}
        self.assertEqual(run(orig, m).pages[0][0]["title"], "Y")

    def test_device_beats_original_at_clock_zero(self):
        m = {"d": meta([{"id": "a", "c": 0, "key": "k", "title": "D"}])}
        self.assertEqual(run([{"id": "a", "title": "O"}], m).pages[0][0]["title"], "D")

    def test_winning_register_fields_only(self):
        m = {"d": meta([{"id": "a", "c": 1, "key": "k", "other": 1}])}
        page = run([{"id": "a", "title": "O"}], m).pages[0][0]
        self.assertNotIn("title", page)
        self.assertNotIn("other", page)

    def test_move_and_delete(self):
        orig = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        m = {"d": meta([{"id": "a", "c": 1, "key": "zzzzzzi"},
                        {"id": "b", "c": 1, "key": "0", "gone": True}])}
        self.assertEqual([p[0]["id"] for p in run(orig, m).pages], ["c", "a"])

    def test_newer_undelete(self):
        m = {"a": meta([{"id": "p", "c": 1, "key": "k", "gone": True}]),
             "b": meta([{"id": "p", "c": 2, "key": "k"}])}
        self.assertEqual([p[0]["id"] for p in run([], m).pages], ["p"])

    def test_original_key_format(self):
        orig = [{"id": "z%02d" % (39 - i)} for i in range(40)]  # ids descend, so order must come from keys
        ids = [p[0]["id"] for p in run(orig).pages]
        self.assertEqual(ids, [o["id"] for o in orig])
        m = {"d": meta([{"id": "z39", "c": 1, "key": "00000zi"}])}  # same key as index 35: id breaks the tie
        ids = [p[0]["id"] for p in run(orig, m).pages]
        self.assertEqual(ids.index("z39"), 35)

    def test_key_ties_by_id(self):
        m = {"d": meta([{"id": "b", "c": 1, "key": "k"}, {"id": "a", "c": 1, "key": "k"}])}
        self.assertEqual([p[0]["id"] for p in run([], m).pages], ["a", "b"])

    def test_tilde_skipped(self):
        m = {"d": meta([{"id": "~x", "c": 1, "key": "k"}, {"id": "a", "c": 1, "key": "k"}])}
        self.assertEqual([p[0]["id"] for p in run([], m).pages], ["a"])

    def test_page_limit(self):
        orig = [{"id": str(i)} for i in range(3)]
        run(orig, max_pages=3)
        with self.assertRaises(ValueError):
            run(orig, max_pages=2)

    def test_gone_pages_do_not_count(self):
        orig = [{"id": str(i)} for i in range(3)]
        m = {"d": meta([{"id": "0", "c": 1, "key": "k", "gone": True}])}
        self.assertEqual(len(run(orig, m, max_pages=2).pages), 2)


class Elements(unittest.TestCase):
    def two(self, a_rec, b_rec, orig=None):
        files = {"p": {"A": entry(a_rec, path="pa"), "B": entry(b_rec, path="pb")}}
        m = {"A": meta([{"id": "p", "c": 1, "key": "k"}], listing(("p", 1))),
             "B": meta([], listing(("p", 1)))}
        return run(orig or [], m, files)

    def test_superseded_edit(self):
        a = pf(vv={"A": 1, "B": 1}, texts=[el("A.1", "B.1", v="new")])
        b = pf(vv={"B": 1}, texts=[el("A.1", "A.1", v="old")])
        r = self.two(a, b)
        self.assertEqual(texts(r), [("A.1", "new")])
        self.assertEqual(r.pages[0][1], ["pa", "pb"])
        self.assertEqual(r.warnings, [])

    def test_concurrent_prefers_creator(self):
        a = pf(vv={"A": 1}, texts=[el("B.1", "A.2", v="fromA")])
        b = pf(vv={"B": 1}, texts=[el("B.1", "B.2", v="fromB")])
        self.assertEqual(texts(self.two(a, b)), [("B.1", "fromB")])
        self.assertEqual(texts(self.two(b, a)), [("B.1", "fromA")])  # devices swap roles

    def test_concurrent_creator_absent_first_device(self):
        files = {"p": {"B": entry(pf(vv={"B": 1}, texts=[el("C.1", "B.1", v="b")])),
                       "A": entry(pf(vv={"A": 1}, texts=[el("C.1", "A.1", v="a")]))}}
        r = run([{"id": "p"}], {}, files)
        self.assertEqual(texts(r), [("C.1", "a")])

    def test_concurrent_no_creator_last_device(self):
        files = {"p": {"A": entry(pf(vv={"A": 1}, texts=[el("xyz", "A.1", v="a")])),
                       "B": entry(pf(vv={"B": 1}, texts=[el("xyz", "B.1", v="b")]))}}
        self.assertEqual(texts(run([{"id": "p"}], {}, files)), [("xyz", "b")])

    def test_inconsistent_vectors(self):
        files = {"p": {"A": entry(pf(vv={"B": 1}, texts=[el("e", "A.1")])),
                       "B": entry(pf(vv={"C": 1}, texts=[el("e", "B.1")])),
                       "C": entry(pf(vv={"A": 1}, texts=[el("e", "C.1")]))}}
        with self.assertRaisesRegex(ValueError, "'e'"):
            run([{"id": "p"}], {}, files)

    def test_original_elements_first_then_appearance(self):
        orig = [{"id": "p", "texts": [el("o1", v=1), el("o2", v=2)]}]
        files = {"p": {"B": entry(pf(vv={"B": 1}, texts=[el("B.9", "B.1", v="b"), el("o2", "B.2", v="mod")])),
                       "A": entry(pf(vv={"A": 1}, texts=[el("A.9", "A.1", v="a")]))}}
        r = run(orig, {}, files)
        self.assertEqual(texts(r), [("o1", 1), ("o2", "mod"), ("A.9", "a"), ("B.9", "b")])

    def test_erase_after_seen(self):
        files = {"p": {"A": entry(pf(vv={"A": 1, "B": 1}, tomb=[{"id": "B.1", "l": "texts", "d": "A.1"}])),
                       "B": entry(pf(vv={"B": 1}, texts=[el("B.1", "B.1", v="x")]))}}
        self.assertEqual(texts(run([{"id": "p"}], {}, files)), [])

    def test_erase_before_edit_keeps_edit(self):
        files = {"p": {"A": entry(pf(vv={"A": 1}, tomb=[{"id": "B.1", "l": "texts", "d": "A.1"}])),
                       "B": entry(pf(vv={"B": 2}, texts=[el("B.1", "B.2", v="edited")]))}}
        self.assertEqual(texts(run([{"id": "p"}], {}, files)), [("B.1", "edited")])

    def test_erase_names_change(self):
        files = {"p": {"A": entry(pf(vv={}, tomb=[{"id": "B.1", "l": "texts", "d": "B.2"}])),
                       "B": entry(pf(vv={"B": 2}, texts=[el("B.1", "B.2", v="x")]))}}
        self.assertEqual(texts(run([{"id": "p"}], {}, files)), [])

    def test_erase_unnamed_original(self):
        orig = [{"id": "p", "texts": [el("o1", v=1), el("o2", v=2)]}]
        files = {"p": {"A": entry(pf(tomb=[{"id": "o1", "l": "texts"}]))}}
        self.assertEqual(texts(run(orig, {}, files)), [("o2", 2)])

    def test_erase_all_lists_and_scoped(self):
        base = {"id": "p", "texts": [el("o")], "strokes": [el("o")]}
        files = {"p": {"A": entry(pf(tomb=[{"id": "o"}]))}}
        page = run([base], {}, files).pages[0][0]
        self.assertEqual((page["texts"], page["strokes"]), ([], []))
        files = {"p": {"A": entry(pf(tomb=[{"id": "o", "l": "texts"}]))}}
        page = run([base], {}, files).pages[0][0]
        self.assertEqual((page["texts"], len(page["strokes"])), ([], 1))

    def test_huge_counters(self):
        big = "9" * 5000
        files = {"p": {"A": entry(pf(vv={"A": 10**40, "B": True, "C": -1, "D": "x"},
                                     texts=[el("A." + big, "A." + big, v=1), el("e", "A.1", v=2)]))}}
        self.assertEqual(len(run([{"id": "p"}], {}, files).pages[0][0]["texts"]), 2)
        files = {"p": {"A": entry(pf(vv={"A": 10**40}, tomb=[{"id": "e", "d": "A.1"}],
                                     texts=[el("e", "A." + str(10**30), v=2)]))}}
        self.assertEqual(texts(run([{"id": "p"}], {}, files)), [])


class Completeness(unittest.TestCase):
    reg = [{"id": "p", "c": 1, "key": "k"}]

    def test_late_metadata_awaiting(self):
        files = {"p": {"A": entry(pf(), path="pa")}}
        r = run([], {"A": meta(self.reg, {})}, files)
        self.assertEqual(r.awaiting, {"pa"})
        r = run([], {"A": meta(self.reg, listing(("p", 1)))}, {"p": {"A": entry(pf(rev=2), "h", "pa")}})
        self.assertEqual(r.awaiting, {"pa"})
        self.assertEqual(r.pages[0][1], ["pa"])

    def test_awaiting_without_register_no_warning(self):
        r = run([], {}, {"p": {"A": entry(pf(), path="pa")}})
        self.assertEqual((r.awaiting, r.warnings), ({"pa"}, []))
        self.assertEqual([p[0]["id"] for p in r.pages], ["p"])

    def test_no_register_warning(self):
        m = {"A": meta([], listing(("p", 1)))}
        r = run([], m, {"p": {"A": entry(pf(), "h", "pa")}})
        self.assertEqual(len(r.warnings), 1)
        self.assertIn("p", r.warnings[0])

    def test_missing_file(self):
        r = run([], {"A": meta(self.reg, listing(("p", 1)))}, {})
        self.assertEqual(len(r.warnings), 1)
        self.assertIn("p", r.warnings[0])

    def test_stale_and_hash(self):
        m = {"A": meta(self.reg, listing(("p", 3)))}
        r = run([], m, {"p": {"A": entry(pf(rev=2), "h", "pa")}})
        self.assertTrue(r.warnings and "pa" in r.warnings[0] and not r.awaiting)
        m = {"A": meta(self.reg, listing(("p", 2)))}
        r = run([], m, {"p": {"A": entry(pf(rev=2), "other", "pa")}})
        self.assertTrue(r.warnings and "pa" in r.warnings[0])
        r = run([], m, {"p": {"A": entry(pf(rev=2), "h", "pa")}})
        self.assertEqual((r.warnings, r.awaiting), ([], set()))


class Hostile(unittest.TestCase):
    def test_garbage_everywhere(self):
        for j in [None, 1, "x", [], {}, True, 1.5]:
            merge_pages(j, j, j, page_fields=FIELDS, element_lists=LISTS, max_pages=5)
        orig = [None, {"id": 1}, {"id": ""}, {"id": "a", "texts": "bad"}]
        metas = {"d": ({"pages": [None, {"id": "a", "c": -1, "key": "k"}, {"id": "a", "c": True, "key": "k"},
                                  {"id": "a", "c": 1, "key": 5}, {"id": "a", "c": 1, "key": "k", "gone": "yes"},
                                  {"id": "b", "c": 10**50, "key": "k"}],
                        "files": {"a": 5, "b": {"rev": "1", "hash": "h"}}}, "m"),
                 3: meta(), "e": "bad", "f": ({"pages": "x"}, "p")}
        files = {"a": {"d": entry({"rev": 1, "vv": "bad", "tomb": ["x", {"id": 3}], "texts": [3, {"id": 4}, {}]}),
                       "e": "bad", "f": (1, 2), "g": entry({"rev": "1"})},
                 5: {}, "b": "bad"}
        r = run(orig, metas, files)
        self.assertEqual([p[0]["id"] for p in r.pages], ["a", "b"])
        self.assertEqual(r.pages[0][0]["texts"], [])


def build(order, original, metas, files):
    m = {d: metas[d] for d in order}
    f = {p: {d: files[p][d] for d in o} for p, o in ((p, [d for d in order if d in files[p]]) for p in files)}
    return run(original, m, f)


class OrderIndependence(unittest.TestCase):
    def outcome(self, order, original, metas, files):
        try:
            r = build(order, original, metas, files)
            return (r.pages, r.warnings, r.awaiting)
        except ValueError as exc:
            return ("error", str(exc))

    def test_fixed_scenario(self):
        orig = [{"id": "p", "title": "t", "texts": [el("o", v=0)]}, {"id": "q"}]
        metas = {"A": meta([{"id": "p", "c": 2, "key": "k", "title": "A"}], listing(("p", 1))),
                 "B": meta([{"id": "p", "c": 2, "key": "k", "title": "B"}], listing(("p", 1))),
                 "C": meta([{"id": "q", "c": 1, "key": "a", "gone": True}], {})}
        files = {"p": {"A": entry(pf(vv={"A": 1}, texts=[el("o", "A.1", v="a")]), "h", "pa"),
                       "B": entry(pf(vv={"B": 1}, texts=[el("o", "B.1", v="b"), el("B.2", "B.2", v=1)],
                                     tomb=[{"id": "zz"}]), "h", "pb"),
                       "C": entry(pf(vv={"C": 1}, texts=[el("A.7", "C.1", v="c")]), "h", "pc")}}
        results = {repr(self.outcome(o, orig, metas, files))
                   for o in itertools.permutations(["A", "B", "C"])}
        self.assertEqual(len(results), 1)

    def test_randomized(self):
        rng = random.Random(487)
        devs = ["A", "B", "C"]
        for _ in range(150):
            orig = [{"id": "p", "texts": [el("o%d" % i, v=i) for i in range(2)]}]
            metas = {}
            for d in devs:
                pages = [{"id": "p", "c": rng.randint(0, 2), "key": rng.choice("ab"), "title": d}]
                metas[d] = meta(pages, listing(("p", rng.randint(1, 2))))
            files = {"p": {}}
            for d in rng.sample(devs, rng.randint(1, 3)):
                vv = {x: rng.randint(0, 3) for x in devs if rng.random() < 0.8}
                elems = [el(rng.choice(["o0", "A.1", "B.1", "zz"]), rng.choice([None, "A.1", "A.2", "B.1", "C.3", "bad"]),
                            v=rng.randint(0, 9)) for _ in range(rng.randint(0, 4))]
                tomb = [{"id": rng.choice(["o0", "A.1", "zz"]), "d": rng.choice(["A.1", "B.1"])}
                        for _ in range(rng.randint(0, 2))]
                files["p"][d] = entry(pf(rev=rng.randint(1, 2), vv=vv, tomb=tomb, texts=elems), "h", "path-" + d)
            outcomes = {repr(self.outcome(o, orig, metas, files)) for o in itertools.permutations(devs)}
            self.assertEqual(len(outcomes), 1)


if __name__ == "__main__":
    unittest.main()


class ConcurrentErase(unittest.TestCase):
    def files(self):
        return {"p": {
            "A": entry(pf(vv={"A": 2}, texts=[el("ink.1", "A.2", v="a")]), "h", "pa"),
            "B": entry(pf(vv={"B": 2}, texts=[el("ink.1", "B.2", v="b")]), "h", "pb"),
            "C": entry(pf(vv={"A": 2}, tomb=[{"id": "ink.1", "l": "texts", "d": "C.1"}]), "h", "pc")}}

    def metas(self):
        return {d: meta([{"id": "p", "c": 1, "key": "k"}] if d == "A" else [], listing(("p", 1)))
                for d in "ABC"}

    def test_unseen_write_survives_with_warning_in_any_order(self):
        outcomes = set()
        for order in itertools.permutations("ABC"):
            f = self.files()
            m = self.metas()
            r = run([], {d: m[d] for d in order}, {"p": {d: f["p"][d] for d in order}})
            self.assertEqual(texts(r), [("ink.1", "b")])
            self.assertEqual(len(r.warnings), 1)
            self.assertIn("ink.1", r.warnings[0])
            outcomes.add(repr((r.pages, r.warnings)))
        self.assertEqual(len(outcomes), 1)

    def test_erase_that_saw_both_removes_both(self):
        f = self.files()
        f["p"]["C"] = entry(pf(vv={"A": 2, "B": 2}, tomb=[{"id": "ink.1", "l": "texts"}]), "h", "pc")
        r = run([], self.metas(), f)
        self.assertEqual((texts(r), r.warnings), ([], []))

    def test_erase_does_not_resurrect_superseded_version(self):
        f = {"p": {"A": entry(pf(vv={"A": 2, "B": 1}, texts=[el("e", "A.2", v="new")])),
                   "B": entry(pf(vv={"B": 1}, texts=[el("e", "B.1", v="old")])),
                   "C": entry(pf(vv={"A": 2}, tomb=[{"id": "e"}]))}}
        self.assertEqual(texts(run([], {}, f)), [])

    def test_deleted_page_stale_sidecar_reported(self):
        m = {"A": meta([{"id": "p", "c": 1, "key": "k", "gone": True}], listing(("p", 2)))}
        r = run([], m, {"p": {"A": entry(pf(rev=1), "h", "pa")}})
        self.assertEqual(r.pages, [])
        self.assertTrue(r.warnings and "pa" in r.warnings[0])
        m = {"A": meta([{"id": "p", "c": 1, "key": "k", "gone": True}], {})}
        r = run([], m, {"p": {"A": entry(pf(rev=1), "h", "pa")}})
        self.assertEqual(r.awaiting, {"pa"})
