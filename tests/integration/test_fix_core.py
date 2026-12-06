"""Regression tests for review-4 findings B3, I6, I9, I10 and M1, reproduced through the CLIs."""
import json
import unittest
from contextlib import closing

from tests.integration import test_review3_fixes


class FixCoreBase(unittest.TestCase):
    setUp = test_review3_fixes.Review3FixesTest.setUp
    run_cli = test_review3_fixes.Review3FixesTest.run_cli
    ws = test_review3_fixes.Review3FixesTest.ws
    legacy = test_review3_fixes.Review3FixesTest.legacy

    def admit(self, kind, ident, *extra):
        return self.ws("admit", kind, ident, ident.title() + " skill", "--source", "protocol",
                       "--purpose", "goal_routing", "--allow-similar", *extra)

    def proposal(self, started, **extra):
        base = {"attempt_id": started["attempt"], "scope": started.get("scope", "cap:a"), "response": "x",
                "verdict": "correct", "assistance": "none", "mode": "routine", "rationale": "ok",
                "transcription_confidence": "not_applicable", "criteria": [], "assessor": "model",
                "rubric_revision": started["rubric_revision"]}
        return json.dumps({**base, **extra})


class AbandonedIsTerminal(FixCoreBase):
    def test_typed_commit_after_abandon_is_refused(self):
        self.admit("capability", "a")
        started = self.ws("practice", "a", "Question")
        self.ws("abandon", started["attempt"], "--reason", "gave up")
        err = self.ws("submit", self.proposal(started), "--expected-revision", str(self.ws("status")["graph_revision"]), fail=True)
        self.assertIn("abandoned", err)
        self.assertEqual(self.legacy("status", "a")["evidence_count"], 0)
        self.assertEqual(self.ws("status")["pending"] if "pending" in self.ws("status") else [], [])

    def test_legacy_grade_after_abandon_is_refused(self):
        self.admit("capability", "a")
        self.legacy("ask", "s", "old-1", "a", "Question")
        self.ws("abandon", "old-1", "--reason", "gave up")
        proc = self.run_cli(test_review3_fixes.PROFILE, "grade", "old-1", "2", "correct", "none", "routine",
                            "ok", fail=True, today=False)
        self.assertIn("abandoned", proc)
        self.assertEqual(self.legacy("status", "a")["evidence_count"], 0)

    def test_bind_does_not_revive_abandoned(self):
        self.admit("capability", "a")
        self.legacy("ask", "s", "old-1", "a", "Question")
        self.ws("abandon", "old-1", "--reason", "gave up")
        self.assertIn("abandoned", self.ws("bind-attempt", "old-1", "--mode", "routine", fail=True))

    def test_committed_retry_still_succeeds(self):
        self.admit("capability", "a")
        started = self.ws("practice", "a", "Question")
        status = self.ws("status")
        first = self.ws("submit", self.proposal(started), "--expected-revision", str(status["graph_revision"]))
        self.assertEqual(first["commit"]["status"], "committed")
        again = self.ws("submit", self.proposal(started), "--expected-revision", str(status["graph_revision"]))
        self.assertEqual(again["commit"]["status"], "duplicate")


class ResearchDecisionWithRecency(FixCoreBase):
    def test_decision_on_goal_with_recency_window(self):
        self.admit("task", "screen")
        self.ws("goal", "add", "g", "Decide", "--target", "screen", "--recency-days", "30")
        self.ws("task", "approve", "g", "screen", "Run the reviewed protocol")
        self.ws("task", "decide", "g", "screen", "supported", "report#r")
        self.assertEqual(self.ws("next", "g")["status"], "complete")
        self.assertEqual(self.ws("next", "g")["status"], "complete")


if __name__ == "__main__":
    unittest.main()


class StatusListsReceipts(FixCoreBase):
    def test_status_with_vault_and_state_dir_lists_receipts(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            vault, state = Path(tmp, "vault"), Path(tmp, "state")
            (vault / ".obsidian").mkdir(parents=True)
            preview = self.ws("setup", "--vault", str(vault), "--state-dir", str(state))
            self.assertFalse(self.ws("status", "--vault", str(vault), "--state-dir", str(state))["receipts"])
            applied = self.ws("setup", "--vault", str(vault), "--state-dir", str(state), "--apply")
            receipts = self.ws("status", "--vault", str(vault), "--state-dir", str(state))["receipts"]
            self.assertEqual([r["receipt_id"] for r in receipts], [applied["receipt_id"]])
            self.assertIsNone(preview["receipt_id"])


class LegacyMergeGraph(FixCoreBase):
    def requires(self, target, group, *members):
        self.ws("requires", target, group, *members, "--source", "lecture")

    def test_merge_that_would_cycle_is_refused_and_changes_nothing(self):
        for ident in ("a", "b"):
            self.admit("capability", ident)
        self.requires("a", "g", "b")
        self.ws("goal", "add", "goal", "Learn a", "--target", "a")
        err = self.run_cli(test_review3_fixes.PROFILE, "merge", "a", "b", fail=True, today=False)
        self.assertIn("cycle", err)
        self.assertIn("backup", err)
        self.assertEqual({c["id"] for c in self.legacy("find", "skill")["capabilities"]}, {"a", "b"})
        self.assertNotEqual(self.ws("next", "goal")["status"], "blocked")

    def test_merge_keeps_distinct_requirement_groups(self):
        for ident in ("a", "b", "c", "d"):
            self.admit("capability", ident)
        self.requires("a", "via", "c")
        self.requires("b", "via", "d")
        self.ws("goal", "add", "goal", "Learn", "--target", "a")
        self.legacy("merge", "a", "b")
        self.ws("status")  # open reconciles
        from runtime.knowledge import store
        with closing(store.open_store(self.db)) as db:
            groups = db.execute("SELECT m.grp, GROUP_CONCAT(m.member) FROM rl_group_member m "
                                "WHERE m.target='b' GROUP BY m.grp").fetchall()
        self.assertEqual(sorted(m for _, m in groups), ["c", "d"])
        self.assertEqual(len(groups), 2)

    def merge_as_older_version(self, source, target):
        """Run only what a 1.3.x host runs: the legacy merge, without the workspace check."""
        from runtime.knowledge import store
        with closing(store.open_store(self.db)) as db:
            store.profile_module().merge(db, source, target)
            db.commit()

    def test_goal_named_like_its_capability_is_not_a_cycle(self):
        for ident in ("qft", "old", "new"):
            self.admit("capability", ident)
        self.ws("goal", "add", "qft", "Learn QFT", "--target", "qft")
        self.legacy("merge", "old", "new")
        self.assertNotIn("blocked_merges", self.ws("status"))
        self.assertTrue(self.ws("next", "qft")["status"])

    def test_merge_conflict_from_an_older_version_never_locks_the_profile(self):
        for ident in ("a", "b", "c", "d"):
            self.admit("capability", ident)
        self.requires("a", "g", "b")
        self.ws("goal", "add", "goal", "Learn a", "--target", "a")
        self.ws("goal", "add", "other", "Learn c", "--target", "c")
        self.merge_as_older_version("a", "b")
        self.merge_as_older_version("c", "d")
        blocked, = self.ws("status")["blocked_merges"]
        self.assertEqual((blocked["capability"], blocked["merged_into"]), ("a", "b"))
        self.assertIn("cycle", blocked["reason"])
        self.assertIn("restore", blocked["reason"])
        self.assertEqual(self.ws("next", "other")["actions"][0]["target"], "d")  # the sound merge was followed
        self.assertTrue(self.ws("next", "goal")["status"])
        bundle = self.db.parent / "bundle.zip"
        self.ws("export", str(bundle))
        self.assertTrue(bundle.is_file())
