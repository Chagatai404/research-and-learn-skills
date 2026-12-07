import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.integration import test_review3_fixes
from runtime import loop
from runtime.knowledge import store


class FinishCoreCLI(unittest.TestCase):
    setUp = test_review3_fixes.Review3FixesTest.setUp
    run_cli = test_review3_fixes.Review3FixesTest.run_cli
    ws = test_review3_fixes.Review3FixesTest.ws
    legacy = test_review3_fixes.Review3FixesTest.legacy

    def admit(self, kind, ident):
        self.ws('admit', kind, ident, ident, '--source', 'protocol', '--purpose', 'research')

    def test_research_decisions_close_goal_without_grades(self):
        targets = []
        for task in ('screen', 'replicate', 'audit', 'followup'):
            self.admit('task', task)
            targets.extend(('--target', task))
        self.ws('goal', 'add', 'research', 'Decide the claim', *targets, '--level', 'transfer')
        for task, outcome in zip(targets[1::2], ('supported', 'rejected', 'inconclusive', 'deferred')):
            self.assertIn(('approve', task), {(a['kind'], a['target']) for a in self.ws('next', 'research', '--limit', '10')['actions']})
            self.ws('task', 'decide', 'research', task, outcome, 'report#result', fail=True)
            self.ws('task', 'approve', 'research', task, 'Run the reviewed protocol')
            self.assertIn(('research_task', task), {(a['kind'], a['target']) for a in self.ws('next', 'research', '--limit', '10')['actions']})
            self.ws('task', 'decide', 'research', task, outcome, 'report#result')
        self.assertEqual(self.ws('next', 'research')['status'], 'complete')
        projected = self.ws('projection')['research']
        self.assertEqual({r['state'] for r in projected}, {'supported', 'rejected', 'inconclusive', 'deferred'})
        with store.open_store(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM grade').fetchone()[0], 0)
            self.assertEqual(loop.planning_state(db, 'research', loop.today_utc())['states']['replicate']['current'], 'unobserved')
        db.close()

    def test_relabel_preserves_revisions_and_replans(self):
        self.admit('capability', 'rank')
        self.ws('goal', 'add', 'g', 'Compute rank', '--target', 'rank', '--level', 'transfer')
        self.legacy('ask', 'old', 'attempt', 'rank', 'Compute it')
        self.legacy('grade', 'attempt', '2', 'correct', 'none', 'transfer', 'correct')
        self.assertEqual(self.ws('next', 'g')['status'], 'complete')
        result = self.ws('relabel-mode', 'attempt', '--mode', 'routine', '--reason', 'Original problem was routine')
        self.assertEqual(result['grade_revision'], 2)
        self.assertNotEqual(self.ws('next', 'g')['status'], 'complete')
        with store.open_store(self.db) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT mode FROM grade ORDER BY revision')], ['transfer', 'routine'])
            self.assertEqual(store.assessment(db, 'attempt')['event'], result['event_id'])
            self.assertEqual(db.execute("SELECT source FROM rl_event WHERE kind='assessment.mode_relabelled'").fetchone()[0], 'Original problem was routine')
            store.profile_module().assess(db, 'attempt', '2', 'partial', 'none', 'routine', 'rechecked', revision=2)
        db.close()

    def test_structured_typed_rubric(self):
        self.admit('capability', 'rank')
        rubric = json.dumps([{'criteria': [{'id': 'derivation'}]}])
        started = self.ws('practice', 'rank', 'Compute it', '--rubric', rubric)
        proposal = dict(attempt_id=started['attempt'], scope='cap:rank', response='2', verdict='correct',
                        assistance='none', mode='routine', rationale='checked', transcription_confidence='not_applicable',
                        rubric_revision=started['rubric_revision'])
        self.ws('submit', json.dumps(dict(proposal, criteria=[{'id': 'c1', 'verdict': 'correct'}])), fail=True)
        self.assertEqual(self.ws('submit', json.dumps(dict(proposal, criteria=[{'id': 'derivation', 'verdict': 'correct'}])))['commit']['status'], 'committed')

    def test_status_counts_delivery_by_vault(self):
        self.admit('capability', 'rank')
        with TemporaryDirectory() as tmp:
            a, b, state = (Path(tmp) / name for name in ('a', 'b', 'state'))
            a.mkdir()
            b.mkdir()
            self.ws('project', '--vault', str(a), '--state-dir', str(state), '--apply')
            for vault, expected in ((a, 0), (b, 1)):
                self.assertEqual(self.ws('status', '--vault', str(vault), '--state-dir', str(state))['outbox_pending'], expected)

    def test_override_stays_closed_after_adverse_grade(self):
        self.admit('capability', 'rank')
        self.ws('goal', 'add', 'g', 'Compute rank', '--target', 'rank')
        self.ws('goal', 'state', 'g', 'complete', 'Reviewer waived practice')
        self.legacy('ask', 'old', 'attempt', 'rank', 'Compute it')
        self.legacy('grade', 'attempt', '2', 'incorrect', 'none', 'routine', 'Not enough')
        self.assertEqual(self.ws('next', 'g')['status'], 'complete')
