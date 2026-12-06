from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import unittest
from zipfile import ZipFile

from runtime import contracts as C, loop
from runtime.knowledge import store
from tests.integration import test_review3_fixes


class BundleTest(unittest.TestCase):
    setUp = test_review3_fixes.Review3FixesTest.setUp
    run_cli = test_review3_fixes.Review3FixesTest.run_cli
    ws = test_review3_fixes.Review3FixesTest.ws
    legacy = test_review3_fixes.Review3FixesTest.legacy

    def seed(self):
        self.ws('admit', 'capability', 'rank', 'Rank', '--source', 'text', '--purpose', 'goal_routing')
        self.ws('goal', 'add', 'g', 'Rank goal', '--target', 'rank')
        opened = self.ws('practice', 'rank', 'Question', '--goal', 'g', '--rubric', 'SECRET RUBRIC')
        proposal = dict(attempt_id=opened['attempt'], response='2', scope='goal:g', verdict='correct',
                        assistance='none', mode='routine', rationale='checked', transcription_confidence='not_applicable',
                        rubric_revision=opened['rubric_revision'], criteria=[dict(id='c1', verdict='correct')])
        self.ws('submit', json.dumps(proposal))
        revision = self.ws('status')['graph_revision']
        self.ws('submit', json.dumps(dict(proposal, corrects_grade_revision=1, rationale='reviewed')),
                '--expected-revision', str(revision))

    def rows(self, table):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()

    def test_private_full_round_trip_and_retry(self):
        self.seed()
        expected = (self.ws('next', 'g'), self.legacy('history', 'rank'), self.rows('grade'), self.rows('rl_event'))
        bundle = self.db.with_suffix('.zip')
        self.ws('export', str(bundle), '--include-private')
        self.ws('export', str(bundle), '--include-private', fail=True)
        self.db = self.db.with_name('empty.sqlite3')
        self.assertGreater(self.ws('import-data', str(bundle))['added'], 0)
        self.assertFalse(self.db.exists())
        self.assertGreater(self.ws('import-data', str(bundle), '--apply')['added'], 0)
        self.assertEqual((self.ws('next', 'g'), self.legacy('history', 'rank'), self.rows('grade'), self.rows('rl_event')), expected)
        retry = self.ws('import-data', str(bundle), '--apply')
        self.assertEqual(retry['added'], 0)
        self.assertGreater(retry['identical'], 0)
        self.assertEqual(retry['conflicts'], [])
        self.assertEqual(self.rows('rl_event'), expected[-1])

    def test_public_redaction_vault_refusal_and_import_integrity(self):
        self.seed()
        vault = self.db.parent / 'vault'
        (vault / '.obsidian').mkdir(parents=True)
        self.ws('export', str(vault / 'bundle.zip'), fail=True)
        bundle = self.db.with_suffix('.zip')
        self.ws('export', str(bundle))
        with ZipFile(bundle) as archive:
            contents = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(contents.pop('manifest.json'))
        self.assertEqual(manifest['members'], {n: sha256(content).hexdigest() for n, content in contents.items()})
        self.assertTrue(all(b'SECRET RUBRIC' not in data for data in contents.values()))
        self.db = self.db.with_name('other.sqlite3')
        tampered = bundle.with_name('tampered.zip')
        with ZipFile(tampered, 'w') as archive:
            archive.writestr('manifest.json', json.dumps(manifest))
            for i, (name, data) in enumerate(contents.items()):
                archive.writestr(name, data + (b' ' if i == 0 else b''))
        self.ws('import-data', str(tampered), '--apply', fail=True)
        self.assertFalse(self.db.exists())
        with ZipFile(tampered, 'a') as archive:
            archive.writestr('../escaped', 'bad')
        self.ws('import-data', str(tampered), '--apply', fail=True)
        self.assertFalse(self.db.exists())
        self.legacy('capability', 'rank', 'Conflicting title')
        for flags in ((), ('--apply',)):
            self.assertTrue(self.ws('import-data', str(bundle), *flags)['conflicts'])
        self.assertEqual(self.legacy('history', 'rank'), [])

    def test_private_snapshot_round_trip_is_relocated(self):
        from runtime.session import verify_registered_snapshot
        snapshot = self.db.parent / 'original-snapshot'
        worksheet, image = b'PDF', b'learner handwriting'
        (snapshot / 'vault').mkdir(parents=True)
        (snapshot / 'vault' / 'worksheet.pdf').write_bytes(worksheet)
        (snapshot / 'page.png').write_bytes(image)
        inputs = {'notebook': 'Worksheet', 'assets': [], 'files': [
            {'file': 'worksheet.pdf', 'sha256': sha256(worksheet).hexdigest()}]}
        manifest = dict(inputs, revision=C.payload_hash(inputs), pages=[],
                        images=[{'file': 'page.png', 'sha256': sha256(image).hexdigest()}])
        manifest['hash'] = C.payload_hash(manifest)
        (snapshot / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        with closing(store.open_store(self.db)) as db, db:
            store.admit_node(db, 'capability', 'rank', 'Rank', 'text', 'assessment')
            started = loop.practice(db, None, 'rank', 'Question', rubric='secret', kind='worksheet')
            store.update_session(db, started['session'], 'submitted', {
                'snapshot': str(snapshot), 'snapshot_hash': manifest['hash'], 'images': [str(snapshot / 'page.png')],
                'worksheet': 'worksheet.pdf', 'worksheet_sha256': sha256(worksheet).hexdigest()})
        public, private = (self.db.with_name(name) for name in ('public.zip', 'private.zip'))
        self.ws('export', str(public))
        self.ws('export', str(private), '--include-private')
        with ZipFile(public) as archive:
            self.assertFalse(any(n.startswith('private/') for n in archive.namelist()))
        self.db = self.db.with_name('imported.sqlite3')
        self.ws('import-data', str(private), '--apply')
        with closing(store.open_store(self.db)) as db:
            artifacts = json.loads(db.execute('SELECT artifacts FROM rl_session').fetchone()[0])
        self.assertNotEqual(Path(artifacts['snapshot']), snapshot)
        self.assertEqual(verify_registered_snapshot(artifacts)['hash'], manifest['hash'])
        self.assertEqual(self.ws('import-data', str(private), '--apply')['added'], 0)
