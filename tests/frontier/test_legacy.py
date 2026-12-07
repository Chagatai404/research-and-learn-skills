"""AC-F4: frontier parity with scripts/profile.py route() on identical evidence."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import random
import tempfile
import unittest

from .support import ROOT, goal
from runtime.frontier.graph import Graph
from runtime.frontier.rank import load_policy, next_actions
from runtime.frontier.state import derive_state

SPEC = importlib.util.spec_from_file_location("legacy_profile", ROOT / "scripts" / "profile.py")
legacy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(legacy)

# Legacy due dates use the real UTC day, so evidence is anchored to it.
TODAY = datetime.now(timezone.utc).date()


def stamp(days_ago):
    return f"{TODAY - timedelta(days=days_ago)}T00:00:00+00:00"


# Histories as (days ago, verdict, assistance, mode). None of them leaves a review due.
READY = ([(0, "correct", "none", "routine")],
         [(2, "correct", "none", "routine")],
         [(0, "correct", "none", "transfer")],
         [(5, "correct", "none", "routine"), (0, "correct", "none", "delayed")],
         [(0, "incorrect", "none", "routine"), (0, "correct", "none", "routine")])
UNREADY = ([],
           [(0, "incorrect", "none", "routine")],
           [(0, "partial", "none", "routine")],
           [(0, "correct", "hinted", "routine")],
           [(0, "correct", "none", "recognition")],
           [(0, "correct", "none", "routine"), (0, "incorrect", "none", "routine")])


class LegacyCase(unittest.TestCase):
    def compare(self, ids, edges, histories, targets):
        """Return (legacy frontier, new frontier, legacy states, new states)."""
        with tempfile.TemporaryDirectory() as tmp:
            db = legacy.connect(Path(tmp) / "profile.sqlite3")
            try:
                for cap in ids:
                    legacy.capability(db, cap, f"title {cap}")
                for target, prereq in edges:
                    db.execute("INSERT INTO prerequisite VALUES (?,?,?)", (target, prereq, "r"))
                for cap in targets:
                    db.execute("INSERT INTO goal VALUES (?,?)", ("term", cap))
                for cap, history in histories.items():
                    for number, (ago, verdict, assistance, mode) in enumerate(history):
                        key = f"{cap}-{number}"
                        legacy.ask(db, key, key, cap, "q", opened=stamp(ago))
                        legacy.assess(db, key, "answer", verdict, assistance, mode, "why", when=stamp(ago))
                old = legacy.route(db, "term")
                evidence = {cap: [{**r, "attempt_id": r["id"], "capability": cap}
                                  for r in legacy.history(db, cap)] for cap in ids}
            finally:
                db.close()
        graph = Graph.from_legacy([{"id": c, "title": c} for c in ids],
                                  [{"target": t, "prereq": p, "reason": "r"} for t, p in edges])
        states = {cap: derive_state(evidence[cap], TODAY) for cap in ids}
        new = next_actions(graph, goal(*targets), states, load_policy(), today=TODAY)
        return old, set(new["frontier"]), {s["capability"]: s for s in old["capabilities"]}, states

    def test_frontier_matches_when_readiness_is_ancestor_closed(self):
        multi = diamonds = 0
        for seed in range(150):
            rng = random.Random(seed)
            ids = [f"c{i}" for i in range(rng.randint(2, 8))]
            direct = {c: rng.sample(ids[:i], rng.randint(0, min(3, i))) for i, c in enumerate(ids)}
            edges = [(t, p) for t in ids for p in direct[t]]
            ready = set()
            for cap in ids:  # prerequisites come earlier in ids
                if all(p in ready for p in direct[cap]) and rng.random() < 0.55:
                    ready.add(cap)
            histories = {c: rng.choice(READY if c in ready else UNREADY) for c in ids}
            targets = rng.sample(ids, rng.randint(1, 2))
            old, new, old_states, new_states = self.compare(ids, edges, histories, targets)
            self.assertFalse(any(s["due"] for s in old["capabilities"]), seed)
            self.assertEqual(new, set(old["frontier"]), seed)
            for cap, status in old_states.items():
                expected = (None, "partial", "partial", "demonstrated", "transfer", "retained")
                score = status["score"]
                self.assertEqual(new_states[cap]["state"],
                                 "unobserved" if score is None else expected[score + 1], (seed, cap))
            multi += any(len(p) > 1 for p in direct.values())
            used = [p for _, p in edges]
            diamonds += len(used) != len(set(used))
        self.assertGreater(multi, 50)
        self.assertGreater(diamonds, 50)

    def test_documented_divergence_ready_target_with_unready_ancestor(self):
        old, new, _, _ = self.compare(["t", "p"], [("t", "p")], {"t": READY[0]}, ["t"])
        self.assertEqual((old["frontier"], new), (["p"], set()))

    def test_documented_divergence_ready_middle_of_chain(self):
        old, new, _, _ = self.compare(["t", "a", "b"], [("t", "a"), ("a", "b")], {"a": READY[0]}, ["t"])
        self.assertEqual((old["frontier"], new), (["b"], {"t"}))
