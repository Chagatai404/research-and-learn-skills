"""Vertical slice 1 through the real CLI: goal -> minimal graph -> ranked frontier -> assessment
evidence -> updated frontier -> goal completion, on a temporary profile.

Worked example (quantum separability, spec section 5): separability can be decided via Schmidt
rank OR via factorisation; both need composite states, which need the tensor product.
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "workspace.py"
TODAY = "2026-12-05"


class LearningLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "profile.sqlite3"

    def cli(self, *args, fail=False):
        proc = subprocess.run([sys.executable, str(CLI), "--db", str(self.db), "--today", TODAY, *args],
                              capture_output=True, text=True, encoding="utf-8")
        if fail:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            return proc.stderr
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def seed(self):
        for ident, title, minutes in (("tensor", "Compute tensor products of kets", 15),
                                      ("composite", "Write composite two-qubit states", 10),
                                      ("rank", "Compute the Schmidt rank of a pure state", 20),
                                      ("factor", "Factor a two-qubit state into a product", 25),
                                      ("separable", "Decide separability of a pure two-qubit state", 10)):
            result = self.cli("admit", "capability", ident, title, "--source", "CENG487 lecture 4",
                              "--purpose", "goal_routing", "--minutes", str(minutes))
            self.assertEqual(result["status"], "admitted", result)
        self.cli("requires", "separable", "via-rank", "rank", "composite", "--source", "lecture 4 p.12")
        self.cli("requires", "separable", "via-factor", "factor", "composite", "--source", "lecture 4 p.13")
        self.cli("requires", "composite", "core", "tensor", "--source", "lecture 3 p.4")
        self.cli("goal", "add", "qc-sep", "Decide separability of pure states", "--target", "separable",
                 "--completion", "Independent correct separability decision with justification")

    def proposal(self, attempt, scope, verdict="correct", assistance="none", mode="routine", rubric=""):
        return json.dumps({"rubric_revision": hashlib.sha256(rubric.encode()).hexdigest(), "attempt_id": attempt, "scope": scope, "response": "learner answer text",
                           "transcription_confidence": "not_applicable", "verdict": verdict,
                           "assistance": assistance, "mode": mode, "rationale": "criterion-level check",
                           "criteria": [{"id": "c1", "verdict": verdict, "note": "feedback"}], "assessor": "model"})

    def test_author_alternative_only_goal(self):
        self.seed()
        result = self.cli("goal", "add", "either", "Choose either method",
                          "--alternative", "tensor", "rank", "--alternative", "factor")
        self.assertEqual(result["status"], "created")
        goals = self.cli("goal", "list")["goals"]
        self.assertEqual(next(g for g in goals if g["id"] == "either")["targets"], [])
        self.assertEqual(self.cli("goal", "add", "either", "Choose either method",
                                  "--alternative", "tensor", "rank", "--alternative", "factor")["status"], "exists")

    def test_closed_loop_replans_after_evidence_and_closes_goal(self):
        self.seed()
        first = self.cli("next", "qc-sep")
        self.assertEqual(first["status"], "actions")
        required = set(first["route"]["required"])
        # Exactly one OR alternative is on the selected route, never both (spec: OR is not AND).
        self.assertEqual(len(required & {"rank", "factor"}), 1, required)
        self.assertLessEqual({"tensor", "composite", "separable"}, required)
        self.assertEqual(first["route"]["required"], self.cli("next", "qc-sep")["route"]["required"],
                         "deterministic tie-breaking")
        top = first["actions"][0]
        self.assertIn(top["kind"], ("diagnose", "teach", "practice"))
        self.assertTrue(top["explanation"])

        opened = self.cli("practice", top["target"], "Compute |0> (x) |1>", "--goal", "qc-sep",
                          "--rubric", "Writes |01>")
        self.assertEqual(self.cli("next", "qc-sep")["status"], "resume")
        self.cli("practice", "composite", "Second question in same scope", "--goal", "qc-sep", fail=True)

        status = self.cli("status")
        committed = self.cli("submit", self.proposal(opened["attempt"], "goal:qc-sep", rubric="Writes |01>"),
                             "--expected-revision", str(status["graph_revision"]))
        self.assertEqual(committed["commit"]["status"], "committed")
        after = committed["next"]
        self.assertNotIn(top["target"], after["route"]["required"], "demonstrated node leaves the route")
        self.assertEqual(self.cli("submit", self.proposal(opened["attempt"], "goal:qc-sep", rubric="Writes |01>"))["commit"]["status"],
                         "duplicate")
        self.assertGreater(self.cli("status")["outbox_pending"], 0)

        # Assisted work on the target does not complete the goal (no completion from exposure).
        assisted = self.cli("practice", "separable", "Is (|00>+|11>)/sqrt2 separable?", "--goal", "qc-sep")
        result = self.cli("submit", self.proposal(assisted["attempt"], "goal:qc-sep", assistance="hinted"))
        self.assertNotEqual(result["next"]["status"], "complete")

        # A fresh independent demonstration of the target satisfies it without retesting ancestors.
        direct = self.cli("practice", "separable", "Is (|01>+|11>) separable?", "--goal", "qc-sep")
        result = self.cli("submit", self.proposal(direct["attempt"], "goal:qc-sep"))
        self.assertEqual(result["next"]["status"], "confirmation_required")
        self.assertTrue(self.cli("goal", "confirm", "qc-sep", "Reviewed the justification")["ok"])
        goals = {g["id"]: g["state"] for g in self.cli("goal", "list")["goals"]}
        self.assertEqual(goals["qc-sep"], "complete")

    def test_preview_and_private_path_rejection_before_mutation(self):
        vault = Path(self.tmp.name) / "vault"
        vault.mkdir()
        state = Path(self.tmp.name) / "receipts"
        self.cli("project", "--vault", str(vault), "--state-dir", str(state))
        self.assertFalse(self.db.exists())
        self.assertFalse(state.exists())
        self.cli("project", "--vault", str(vault), "--state-dir", str(vault / "private"), fail=True)
        self.db = vault / "profile.db"
        self.cli("project", "--vault", str(vault), "--state-dir", str(state), fail=True)
        self.assertEqual(list(vault.iterdir()), [])

    def test_stale_revision_conflicts_and_projection_model_is_complete(self):
        self.seed()
        opened = self.cli("practice", "tensor", "Compute |1> (x) |1>", "--goal", "qc-sep")
        conflict = self.cli("submit", self.proposal(opened["attempt"], "goal:qc-sep"), "--expected-revision", "1")
        self.assertEqual(conflict["commit"]["status"], "conflict")
        self.assertEqual(self.cli("next", "qc-sep")["status"], "resume", "conflict must not consume the attempt")
        self.cli("submit", self.proposal(opened["attempt"], "goal:qc-sep"))
        model = self.cli("projection")
        for key in ("contract", "generated_at", "graph_revision", "continue", "goals", "nodes", "sessions",
                    "reviews", "research", "routes", "sync"):
            self.assertIn(key, model)
        self.assertEqual(model["goals"][0]["id"], "qc-sep")
        frontier = [n for n in model["nodes"] if n["frontier"]]
        self.assertTrue(frontier and all(n["priority"] is not None for n in frontier))
        self.assertEqual(model["routes"][0]["layers"][-1], ["separable"], "goal target is the last layer")
        self.assertIsNotNone(model["continue"])
        self.assertEqual(model["sync"]["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
