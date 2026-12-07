"""Regression tests for review-3 findings N1 (bind-attempt/abandon), N2 (empty profile file) and
N3 (legacy merge keeps goal evidence), each reproduced through the real CLIs."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = ROOT / "scripts" / "workspace.py"
PROFILE = ROOT / "scripts" / "profile.py"


class Review3FixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "profile.sqlite3"

    def run_cli(self, script, *args, fail=False, today=True):
        extra = ["--today", "2026-12-06"] if today else []
        proc = subprocess.run([sys.executable, str(script), "--db", str(self.db), *extra, *args],
                              capture_output=True, text=True, encoding="utf-8")
        if fail:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
            return proc.stderr
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def ws(self, *args, fail=False):
        return self.run_cli(WORKSPACE, *args, fail=fail)

    def legacy(self, *args):
        return self.run_cli(PROFILE, *args, today=False)

    def test_n1_bind_attempt_and_abandon_from_cli(self):
        self.ws("admit", "capability", "bayes", "Apply Bayes' theorem", "--source", "STAT250", "--purpose",
                "goal_routing")
        self.legacy("ask", "old-scope", "old-1", "bayes", "Legacy question opened before the workspace")
        bound = self.ws("bind-attempt", "old-1", "--mode", "routine")
        self.assertIsInstance(bound, dict)
        self.ws("bind-attempt", "missing", "--mode", "routine", fail=True)
        self.ws("abandon", "old-1", "--reason", " ", fail=True)
        result = self.ws("abandon", "old-1", "--reason", "opened before the repair; never answered")
        self.assertEqual((result["status"], result["evidence_recorded"]), ("abandoned", False))
        self.assertEqual(self.legacy("status", "bayes")["evidence_count"], 0, "abandoning records no evidence")
        self.ws("abandon", "old-1", "--reason", "again", fail=True)
        self.legacy("ask", "old-scope", "old-2", "bayes", "The scope is free again")

    def test_n2_failed_first_command_does_not_brick_the_profile(self):
        self.ws("admit", "capability", "x", "X", "--source", "s", "--purpose", "goal_routing",
                "--minutes", "-1", fail=True)
        self.assertEqual(self.ws("admit", "capability", "x", "X", "--source", "s", "--purpose",
                                 "goal_routing")["status"], "admitted")
        self.assertEqual(self.ws("status")["goals"], [])

    def test_n3_legacy_merge_keeps_goal_evidence(self):
        for ident, title in (("a", "Old name of the skill"), ("b", "Canonical skill")):
            self.ws("admit", "capability", ident, title, "--source", "s", "--purpose", "goal_routing",
                    "--allow-similar")
        self.ws("goal", "add", "g", "Goal on a", "--target", "a")
        opened = self.ws("practice", "a", "Question", "--goal", "g")
        status = self.ws("status")
        proposal = {"attempt_id": opened["attempt"], "scope": "goal:g", "response": "answer",
                    "transcription_confidence": "not_applicable", "verdict": "correct", "assistance": "none",
                    "mode": "routine", "rationale": "ok", "criteria": [], "assessor": "model"}
        self.ws("submit", json.dumps(proposal), "--expected-revision", str(status["graph_revision"]))
        self.assertIn(self.ws("next", "g")["status"], ("complete", "confirmation_required"))
        self.legacy("merge", "a", "b")
        after = self.ws("next", "g")
        self.assertIn(after["status"], ("complete", "confirmation_required"),
                      f"merged evidence must still count: {after}")
        goal = next(g for g in self.ws("goal", "list")["goals"] if g["id"] == "g")
        self.assertEqual(goal["targets"], ["b"])


if __name__ == "__main__":
    unittest.main()
