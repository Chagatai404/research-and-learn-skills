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


class BundleSafetyTest(unittest.TestCase):
    """Review-4 findings I5-I8."""
    setUp = test_review3_fixes.Review3FixesTest.setUp
    run_cli = test_review3_fixes.Review3FixesTest.run_cli
    ws = test_review3_fixes.Review3FixesTest.ws
    legacy = test_review3_fixes.Review3FixesTest.legacy
    seed = BundleTest.seed
    rows = BundleTest.rows

    def test_i5_only_stored_and_deflated_members_with_bounded_reads(self):
        from zipfile import ZIP_BZIP2, ZIP_LZMA, ZIP_STORED
        from runtime import export
        self.seed()
        bundle = self.db.with_suffix('.zip')
        self.ws('export', str(bundle))
        with ZipFile(bundle) as archive:
            contents = {name: archive.read(name) for name in archive.namelist()}
        for method in (ZIP_BZIP2, ZIP_LZMA):
            odd = self.db.with_name(f'method{method}.zip')
            with ZipFile(odd, 'w', compression=method) as archive:
                for name, data in contents.items():
                    archive.writestr(name, data)
            with self.assertRaisesRegex(ValueError, 'compression'):
                export.read_bundle(odd)
        stored = self.db.with_name('stored.zip')
        with ZipFile(stored, 'w', compression=ZIP_STORED) as archive:
            for name, data in contents.items():
                archive.writestr(name, data)
        export.read_bundle(stored)
        old = (export.MAX_MEMBER_BYTES, export.MAX_BYTES)
        try:
            export.MAX_MEMBER_BYTES = 64
            with self.assertRaises(ValueError):
                export.read_bundle(stored)
            export.MAX_MEMBER_BYTES, export.MAX_BYTES = old[0], sum(map(len, contents.values())) - 1
            with self.assertRaises(ValueError):
                export.read_bundle(stored)
        finally:
            export.MAX_MEMBER_BYTES, export.MAX_BYTES = old

    def test_i5_real_output_beyond_declared_size_is_refused(self):
        import struct
        import zipfile
        from runtime import export
        self.seed()
        bundle = self.db.with_suffix('.zip')
        self.ws('export', str(bundle))
        raw = bytearray(bundle.read_bytes())
        # Shrink the declared size in the central directory of the first member.
        index = raw.index(b'PK\x01\x02')
        declared = struct.unpack_from('<I', raw, index + 24)[0]
        struct.pack_into('<I', raw, index + 24, max(1, declared // 2))
        forged = self.db.with_name('forged.zip')
        forged.write_bytes(bytes(raw))
        with self.assertRaises(ValueError):
            export.read_bundle(forged)
        del zipfile

    def test_i6_new_submissions_accept_only_known_fields(self):
        self.ws('admit', 'capability', 'rank', 'Rank', '--source', 'text', '--purpose', 'goal_routing')
        opened = self.ws('practice', 'rank', 'Question', '--rubric', 'SECRET RUBRIC')
        proposal = dict(attempt_id=opened['attempt'], response='2', scope='cap:rank', verdict='correct',
                        assistance='none', mode='routine', rationale='checked', transcription_confidence='not_applicable',
                        rubric_revision=opened['rubric_revision'], criteria=[dict(id='c1', verdict='correct')])
        revision = str(self.ws('status')['graph_revision'])
        for bad in (dict(proposal, extra='SECRET RUBRIC'),
                    dict(proposal, criteria=[dict(id='c1', verdict='correct', expected_answer='SECRET RUBRIC')])):
            self.assertIn('unknown', self.ws('submit', json.dumps(bad), '--expected-revision', revision, fail=True))
        self.assertEqual(self.ws('submit', json.dumps(proposal), '--expected-revision', revision)['commit']['status'],
                         'committed')

    def test_i6_default_export_drops_unknown_fields_of_older_records(self):
        self.seed()
        with closing(sqlite3.connect(self.db)) as db:
            for table, column in (('rl_assessment', 'payload'),):
                for rowid, text in db.execute(f'SELECT rowid, {column} FROM {table}').fetchall():
                    data = json.loads(text)
                    data['expected_answer'] = 'LEAK'
                    data['criteria'][0]['expected_answer'] = 'LEAK'
                    db.execute(f'UPDATE {table} SET {column}=? WHERE rowid=?', (json.dumps(data), rowid))
            for rowid, text in db.execute("SELECT rowid, payload FROM rl_event WHERE kind LIKE 'assessment.%'").fetchall():
                data = json.loads(text)
                data['criteria'][0]['expected_answer'] = 'LEAK'
                db.execute('UPDATE rl_event SET payload=? WHERE rowid=?', (json.dumps(data), rowid))
            db.commit()
        public, private = (self.db.with_name(n) for n in ('public.zip', 'private.zip'))
        self.ws('export', str(public))
        self.ws('export', str(private), '--include-private')
        with ZipFile(public) as archive:
            self.assertTrue(all(b'LEAK' not in archive.read(name) for name in archive.namelist()))
        self.db = self.db.with_name('imported.sqlite3')
        self.assertGreater(self.ws('import-data', str(public), '--apply')['added'], 0)
        again = self.ws('import-data', str(public), '--apply')
        self.assertEqual((again['added'], again['conflicts']), (0, []))

    def test_i7_profile_inside_a_vault_is_refused_in_preview_and_apply(self):
        self.seed()
        bundle = self.db.with_suffix('.zip')
        self.ws('export', str(bundle))
        vault = self.db.parent / 'vault'
        (vault / '.obsidian').mkdir(parents=True)
        self.db = vault / 'profile.sqlite3'
        for flags in ((), ('--apply',)):
            self.assertIn('vault', self.ws('import-data', str(bundle), *flags, fail=True))
        self.assertFalse(self.db.exists())

    def snapshot_profile(self):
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
        private = self.db.with_name('private.zip')
        self.ws('export', str(private), '--include-private')
        return private, started['session']

    def test_i8_identical_session_gets_its_missing_snapshot_back(self):
        private, session = self.snapshot_profile()
        self.db = self.db.with_name('destination.sqlite3')
        self.ws('import-data', str(private), '--apply')
        with closing(sqlite3.connect(self.db)) as db:
            artifacts = json.loads(db.execute('SELECT artifacts FROM rl_session').fetchone()[0])
            for key in ('snapshot', 'images'):
                del artifacts[key]
            db.execute('UPDATE rl_session SET artifacts=?', (json.dumps(artifacts),))
            db.commit()
        preview = self.ws('import-data', str(private))
        self.assertEqual(preview['snapshots']['restore'], [session])
        applied = self.ws('import-data', str(private), '--apply')
        self.assertEqual((applied['status'], applied['added'], applied['snapshots']['restore']), ('applied', 0, [session]))
        with closing(sqlite3.connect(self.db)) as db:
            artifacts = json.loads(db.execute('SELECT artifacts FROM rl_session').fetchone()[0])
        self.assertTrue(Path(artifacts['snapshot']).is_dir())
        again = self.ws('import-data', str(private), '--apply')
        self.assertEqual((again['snapshots']['restore'], again['snapshots']['preserved']), ([], [session]))

    def test_i8_different_registered_snapshot_is_a_conflict(self):
        private, session = self.snapshot_profile()
        self.db = self.db.with_name('destination.sqlite3')
        self.ws('import-data', str(private), '--apply')
        with closing(sqlite3.connect(self.db)) as db:
            artifacts = json.loads(db.execute('SELECT artifacts FROM rl_session').fetchone()[0])
            other = Path(artifacts['snapshot']).parent / 'other'
            other.mkdir()
            (other / 'manifest.json').write_text('{}', encoding='utf-8')
            artifacts['snapshot'] = str(other)
            db.execute('UPDATE rl_session SET artifacts=?', (json.dumps(artifacts),))
            db.commit()
        result = self.ws('import-data', str(private), '--apply')
        self.assertEqual(result['status'], 'conflict')
        self.assertEqual(result['conflicts'][0]['table'], 'rl_session')
