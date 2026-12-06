"""Additive store: legacy compatibility, admission, cycles, idempotent commit and outbox recovery."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import contracts as C  # noqa: E402
from runtime.knowledge import store  # noqa: E402

PROFILE = ROOT / "scripts" / "profile.py"


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "profile.sqlite3"

    def open(self):
        db = store.open_store(self.path, backup_dir=Path(self.tmp.name) / "backups")
        self.addCleanup(db.close)
        return db

    def legacy(self, *args):
        proc = subprocess.run([sys.executable, str(PROFILE), "--db", str(self.path), *args],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def seed(self, db):
        for ident, title in (("tensor", "Tensor product"), ("state", "Composite state"),
                             ("rank", "Schmidt rank test"), ("factor", "Factorisation test"),
                             ("sep", "Decide separability of a pure state")):
            self.assertEqual(store.admit_node(db, "capability", ident, title, "lecture 4 p.3", "goal_routing")["status"],
                             "admitted")
        store.add_group(db, "sep", "via-rank", ["rank", "state"], "lecture 4")
        store.add_group(db, "sep", "via-factor", ["factor", "state"], "lecture 4")
        store.add_group(db, "state", "core", ["tensor"], "lecture 3")
        store.create_goal(db, "goal-sep", "Separability", ["sep"], level="routine")

    def test_legacy_profile_keeps_working_and_version_stays_2(self):
        self.legacy("capability", "old", "Old capability")
        db = self.open()
        self.seed(db)
        db.commit()
        backups = list((Path(self.tmp.name) / "backups").glob("profile-pre-workspace-*.sqlite3"))
        self.assertEqual(len(backups), 1, "first migration must snapshot the existing profile")
        raw = sqlite3.connect(self.path)
        try:
            self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], C.LEGACY_PROFILE_VERSION)
        finally:
            raw.close()
        db.close()
        self.assertEqual(self.legacy("status", "sep")["evidence_count"], 0)
        self.legacy("require", "rank", "tensor", "legacy edge after migration")
        self.assertIn("tensor", {c["capability"] for c in self.legacy("route", "rank")["capabilities"]})
        self.legacy("backup", str(Path(self.tmp.name) / "copy.sqlite3"))

    def test_admission_requires_source_and_proposes_similar(self):
        db = self.open()
        with self.assertRaises(ValueError):
            store.admit_node(db, "concept", "x", "Tensor product", " ", "goal_routing")
        store.admit_node(db, "concept", "tp", "Tensor product of vector spaces", "book ch2", "goal_routing")
        self.assertEqual(store.admit_node(db, "concept", "tp2", "Tensor product of vector spaces", "x", "reuse")["status"],
                         "exists")
        result = store.admit_node(db, "concept", "tp3", "Tensor product of two vector spaces", "x", "reuse")
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(result["matches"][0]["id"], "tp")
        self.assertIsNone(db.execute("SELECT 1 FROM rl_node WHERE id='tp3'").fetchone())

    def test_cycles_rejected_through_authored_and_legacy_edges(self):
        db = self.open()
        self.seed(db)
        with self.assertRaisesRegex(ValueError, "cycle"):
            store.add_group(db, "tensor", "loop", ["sep"], "bad")
        db.execute("INSERT INTO prerequisite VALUES ('rank','factor','legacy edge')")
        with self.assertRaisesRegex(ValueError, "cycle"):
            store.add_group(db, "factor", "loop", ["rank"], "bad")
        self.assertEqual(store.add_group(db, "tensor", "background", ["sep"], "optional reading", optional=True)["status"],
                         "added")

    def test_export_merges_legacy_edges_into_every_authored_group(self):
        db = self.open()
        self.seed(db)
        store.admit_node(db, "capability", "linalg", "Linear algebra basics", "syllabus", "goal_routing")
        db.execute("INSERT INTO prerequisite VALUES ('sep','linalg','legacy')")
        data = store.export_planning_input(db, store.load_goal(db, "goal-sep"))
        sep = {g["group"]: g["members"] for g in data["groups"] if g["target"] == "sep"}
        self.assertEqual(sep, {"via-factor": ["factor", "linalg", "state"], "via-rank": ["linalg", "rank", "state"]})
        self.assertEqual([n["id"] for n in data["nodes"]], ["factor", "linalg", "rank", "sep", "state", "tensor"])

    def commit_cycle(self, db):
        started = store.start_attempt(db, "sep-week", "rank", "Is |00>+|11> separable?", rubric="criteria v1",
                                      goal="goal-sep")
        proposal = {"attempt_id": started["attempt"], "scope": "sep-week", "capability": "rank",
                    "rubric_revision": C.sha256_text("criteria v1"), "snapshot_hash": "",
                    "response": "No: Schmidt rank 2", "transcription_confidence": "not_applicable",
                    "verdict": "correct", "assistance": "none", "mode": "routine", "rationale": "rank computed",
                    "criteria": [{"id": "c1", "verdict": "correct", "note": "Rank found"}], "assessor": "model"}
        return started, proposal

    def test_commit_is_idempotent_and_revision_checked(self):
        db = self.open()
        self.seed(db)
        started, proposal = self.commit_cycle(db)
        stale = store.graph_revision(db) - 1
        self.assertEqual(store.commit_assessment(db, proposal, stale)["status"], "conflict")
        self.assertIsNone(db.execute("SELECT answered FROM prompt WHERE id=?", (started["attempt"],)).fetchone()[0])
        first = store.commit_assessment(db, proposal, store.graph_revision(db))
        self.assertEqual(first["status"], "committed")
        again = store.commit_assessment(db, dict(proposal), 0)
        self.assertEqual((again["status"], again["event_id"]), ("duplicate", first["event_id"]))
        changed = dict(proposal, verdict="partial")
        with self.assertRaisesRegex(ValueError, "already assessed"):
            store.commit_assessment(db, changed, store.graph_revision(db))
        uncertain = dict(proposal, transcription_confidence="uncertain")
        with self.assertRaisesRegex(ValueError, "uncertain"):
            store.commit_assessment(db, uncertain, store.graph_revision(db))
        self.assertEqual(len(store.profile_module().history(db, "rank")), 1)

    def test_existing_workspace_gets_backup_before_scoped_groups(self):
        legacy = store.profile_module()
        with legacy.connect(self.path) as db:
            for statement in store.SCHEMA.split(';'):
                if statement.strip():
                    db.execute(statement)
        db.close()
        self.open()
        backups = list((self.path.parent / 'backups').glob('*.sqlite3'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as db:
            self.assertEqual(db.execute('PRAGMA table_info(rl_group)').fetchone()[1], 'target')
        db.close()

    def test_proposal_binding_and_scoped_evidence(self):
        from runtime import loop
        db = self.open()
        self.seed(db)
        started, proposal = self.commit_cycle(db)
        for change in ({"rubric_revision": ""}, {"snapshot_hash": "unknown"},
                       {"transcription_confidence": "guessed"}, {"mode": "transfer"},
                       {"criteria": [{"id": "c1", "verdict": "incorrect"}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                loop.submit(db, dict(proposal, **change))
        store.create_goal(db, "other", "Other project", ["rank"], scope="project-only")
        self.assertEqual(loop.submit(db, proposal)["commit"]["status"], "conflict")
        result = loop.submit(db, proposal, store.graph_revision(db))
        self.assertEqual(result["commit"]["status"], "committed")
        self.assertEqual(loop.projection(db, scope="project-only")["sessions"], [])
        other = store.export_planning_input(db, store.load_goal(db, "other"))
        self.assertEqual(other["evidence"], {})
        self.assertNotEqual(loop.next_step(db, "other")["status"], "complete")

    def test_typed_rubric_and_later_adverse_grades_through_cli(self):
        def workspace(*args, fails=False):
            result = subprocess.run([sys.executable, str(ROOT / "scripts/workspace.py"),
                                     "--db", str(self.path), *args], capture_output=True, text=True)
            if fails:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("criterion c1", result.stderr)
                return
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        db = self.open()
        self.seed(db)
        store.create_goal(db, "direct", "Direct test", ["rank"])
        db.commit()
        db.close()
        for host in ("workspace", "legacy"):
            opened = workspace("practice", "rank", "Compute rank", "--goal", "direct", "--rubric", "Find rank")
            item = {"id": "c1", "verdict": "correct"}
            proposal = dict(attempt_id=opened["attempt"], scope="goal:direct", response="2", verdict="correct",
                            assistance="none", mode="routine", rationale="checked", criteria=[item],
                            rubric_revision=opened["rubric_revision"], transcription_confidence="not_applicable")
            for criteria in ([], [dict(item, id="BOGUS")], [item, item]):
                workspace("submit", json.dumps(dict(proposal, criteria=criteria)), fails=True)
            self.assertEqual(workspace("submit", json.dumps(proposal))["next"]["status"], "complete")
            if host == "workspace":
                adverse = workspace("practice", "rank", "Try another", "--goal", "direct")
                proposal.update(attempt_id=adverse["attempt"], verdict="incorrect", criteria=[],
                                rubric_revision=adverse["rubric_revision"])
                workspace("submit", json.dumps(proposal))
            else:
                self.legacy("ask", "external", "legacy-adverse", "rank", "Try another")
                self.legacy("grade", "legacy-adverse", "answer", "incorrect", "none", "routine", "checked")
            goals = workspace("goal", "list")["goals"]
            self.assertEqual(next(g["state"] for g in goals if g["id"] == "direct"), "active")
            self.assertEqual(workspace("next", "direct")["status"], "actions")

    def test_correction_reopens_goal_and_advances_outbox(self):
        from runtime import loop
        db = self.open()
        self.seed(db)
        store.create_goal(db, "direct", "Direct test", ["rank"])
        _, proposal = self.commit_cycle(db)
        loop.submit(db, proposal)
        self.assertEqual(loop.next_step(db, "direct")["status"], "complete")
        rev = store.graph_revision(db)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "workspace submit"):
            db.execute("INSERT INTO grade VALUES (?,?,?,?,?,?,?)",
                       (proposal["attempt_id"], 2, "incorrect", "none", "transfer", "reviewed", store.now()))
        correction = dict(proposal, verdict="incorrect", corrects_grade_revision=1)
        loop.submit(db, correction, rev)
        self.assertGreater(store.graph_revision(db), rev)
        self.assertEqual(store.load_goal(db, "direct")["state"], "active")
        self.assertEqual(store.assessment(db, proposal["attempt_id"])["payload"]["verdict"], "incorrect")
        self.assertIn("assessment.corrected", [e["kind"] for e in store.pending_outbox(db)])

    def test_virtual_root_correction_preserves_other_route_and_override(self):
        from runtime import loop
        db = self.open()
        self.seed(db)
        store.create_goal(db, "choice", "Choice", ["tensor"], alternatives=[["rank"], ["factor"]])
        store.create_goal(db, "manual", "Manual", ["rank"])
        store.set_goal_state(db, "manual", "complete", "owner override")
        entry = next(g for g in loop.projection(db)["goals"] if g["id"] == "choice")
        self.assertIn(entry["requires"], (["rank", "tensor"], ["factor", "tensor"]))
        grades = {}
        for cap in ("tensor", "rank", "factor"):
            opened = loop.practice(db, "choice", cap, cap)
            grades[cap] = dict(attempt_id=opened["attempt"], response="answer", scope="goal:choice",
                               verdict="correct", assistance="none", mode="routine", rationale="checked",
                               transcription_confidence="not_applicable")
            loop.submit(db, grades[cap])
        self.assertEqual(store.load_goal(db, "choice")["state"], "complete")
        for cap, state in (("rank", "complete"), ("factor", "active")):
            loop.submit(db, dict(grades[cap], corrects_grade_revision=1, verdict="incorrect"),
                        store.graph_revision(db))
            self.assertEqual(store.load_goal(db, "choice")["state"], state)
        self.assertEqual(store.load_goal(db, "manual")["state"], "complete")

    def test_historical_binding_requires_explicit_review(self):
        db = self.open()
        self.seed(db)
        started, proposal = self.commit_cycle(db)
        db.execute("UPDATE rl_session SET artifacts='{}'")
        with self.assertRaisesRegex(ValueError, "bind-attempt"):
            store.commit_assessment(db, proposal, store.graph_revision(db))
        binding = store.bind_attempt(db, started["attempt"], "routine")
        store.commit_assessment(db, proposal, binding["expected_revision"])
        with self.assertRaisesRegex(ValueError, "conflicts"):
            store.bind_attempt(db, started["attempt"], "transfer")

    def test_scope_specific_requirements_and_projection_events(self):
        from runtime import loop
        db = self.open()
        self.seed(db)
        before = loop.projection(db)
        store.create_goal(db, "other", "Other", ["sep"], scope="other")
        store.add_group(db, "sep", "via-rank", ["tensor"], "project", scope="other")
        data = store.export_planning_input(db, store.load_goal(db, "other"))
        self.assertEqual([g["members"] for g in data["groups"]], [["tensor"]])
        self.assertEqual(before, loop.projection(db))
        self.assertEqual(len(store.scope_events(db, "other")), 2)

    def test_legacy_host_first_grade_and_correction_reconcile_on_resume(self):
        from runtime import loop
        db = self.open()
        self.seed(db)
        store.create_goal(db, "direct", "Direct test", ["rank"], completion="checked notes")
        legacy = store.profile_module()
        legacy.ask(db, "outside", "old-attempt", "rank", "original")
        revision = store.graph_revision(db)
        legacy.assess(db, "old-attempt", "answer", "correct", "none", "transfer", "reviewed")
        self.assertGreater(store.graph_revision(db), revision)
        self.assertEqual(loop.next_step(db, "direct")["status"], "confirmation_required")
        store.set_goal_state(db, "direct", "complete", "checked notes", basis="confirmation")
        db.commit()
        db.close()
        raw = legacy.connect(self.path)
        try:
            legacy.assess(raw, "old-attempt", "answer", "incorrect", "none", "transfer", "reviewed", revision=1)
            raw.commit()
        finally:
            raw.close()
        db = self.open()
        self.assertEqual(store.load_goal(db, "direct")["state"], "active")
        self.assertEqual(store.assessment(db, "old-attempt")["grade_revision"], 2)

    def test_research_task_needs_approved_evidence(self):
        from runtime import loop
        db = self.open()
        store.admit_node(db, "task", "audit", "Audit comparison", "protocol", "research")
        store.create_goal(db, "investigate", "Resolve comparison", ["audit"])
        self.assertEqual(loop.next_step(db, "investigate")["actions"][0]["kind"], "approve")
        with self.assertRaises(ValueError):
            store.task_decision(db, "investigate", "audit", outcome="inconclusive", evidence="audit.md")
        store.task_decision(db, "investigate", "audit", approval="approved comparison protocol")
        self.assertEqual(loop.next_step(db, "investigate")["actions"][0]["kind"], "research_task")
        store.task_decision(db, "investigate", "audit", outcome="inconclusive", evidence="audit.md")
        self.assertEqual(loop.next_step(db, "investigate")["status"], "complete")

    def test_outbox_survives_crash_between_commit_and_projection(self):
        db = self.open()
        self.seed(db)
        _, proposal = self.commit_cycle(db)
        store.commit_assessment(db, proposal, store.graph_revision(db))
        db.commit()
        db.close()
        db = self.open()   # simulated crash: projection never ran
        pending = store.pending_outbox(db)
        self.assertEqual(pending[-1]["kind"], "assessment.committed")
        store.mark_outbox(db, [p["event"] for p in pending], "obsidian", ok=True)
        db.commit()
        self.assertEqual(store.pending_outbox(db), [])

    def test_rollback_on_error_leaves_no_partial_rows(self):
        db = self.open()
        self.seed(db)
        db.commit()
        db.close()
        db = self.open()
        started, _ = self.commit_cycle(db)
        db.rollback()
        db.close()
        db = self.open()
        self.assertIsNone(db.execute("SELECT 1 FROM prompt WHERE id=?", (started["attempt"],)).fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM rl_session WHERE attempt=?", (started["attempt"],)).fetchone())


if __name__ == "__main__":
    unittest.main()
