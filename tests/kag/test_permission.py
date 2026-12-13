"""Permission precedence, old indexes, and the sync transcription item."""

import argparse
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from runtime.kag import commands, permission, store, sync


class PermissionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.index = self.root / "state" / "kag.sqlite3"
        self.parser = argparse.ArgumentParser()
        commands.add_commands(self.parser.add_subparsers(required=True))
        self.add_scope("qc101", "course")

    def add_scope(self, scope_id, kind):
        folder = self.root / scope_id
        folder.mkdir()
        (folder / "notes.md").write_text("Synthetic source.", encoding="utf-8")
        store.add_source(self.index, folder, kind, scope_id)

    def rule(self, *args):
        return commands.dispatch(self.parser.parse_args([
            "kag", "transcribe", "permission", *args, "--kag-db", str(self.index),
        ]))

    def test_defaults_and_overrides(self):
        self.assertEqual(self.rule("qc101"),
                         {"scope_id": "qc101", "scope_kind": "course", "mode": "ask", "from": "default"})
        self.assertEqual(self.rule("--kind", "course", "auto"),
                         {"scope_id": "*", "scope_kind": "course", "mode": "auto", "from": "kind default"})
        self.assertEqual(self.rule("qc101")["from"], "kind default")
        self.assertEqual(self.rule("--kind", "course")["mode"], "auto")
        self.assertEqual(self.rule("--kind", "project")["mode"], "ask")
        self.assertEqual(self.rule("qc101", "never"),
                         {"scope_id": "qc101", "scope_kind": "course", "mode": "never", "from": "scope"})
        self.assertEqual(self.rule("qc101", "ask")["mode"], "ask")
        self.assertEqual(self.rule("qc101")["mode"], "ask")
        with store.connect(self.index) as db:
            self.assertEqual(permission.mode(db, "course", "qc101"), "ask")
            self.assertEqual(permission.mode(db, "course", "another-course"), "auto")

    def test_invalid_target(self):
        with self.assertRaisesRegex(ValueError, "Unknown KAG scope"):
            self.rule("missing", "auto")
        with self.assertRaisesRegex(ValueError, "Choose auto, ask or never"):
            self.rule("--kind", "course", "qc101")
        with self.assertRaisesRegex(ValueError, "Use either"):
            self.rule("--kind", "course", "qc101", "auto")

    def test_sources_add_and_permission_require_plain_scope_ids(self):
        source = self.root / "another-course"
        source.mkdir()
        for scope_id, error in (("*", "reserved for kind defaults"), ("", "Invalid scope ID"),
                                ("bad scope", "Invalid scope ID"), ("bad/scope", "Invalid scope ID"),
                                ("course?", "Invalid scope ID")):
            with self.subTest(scope_id=scope_id):
                args = self.parser.parse_args([
                    "kag", "sources", "add", str(source), "--scope", "course", "--id", scope_id,
                    "--kag-db", str(self.index),
                ])
                with self.assertRaisesRegex(ValueError, error):
                    commands.dispatch(args)
                with self.assertRaisesRegex(ValueError, error):
                    self.rule(scope_id, "auto")
        self.assertEqual([source["scope_id"] for source in store.list_sources(self.index)["sources"]], ["qc101"])
        self.add_scope("İstatistik_303-b", "course")
        self.assertEqual(self.rule("İstatistik_303-b", "auto")["mode"], "auto")

    def test_legacy_dotted_scope_keeps_permission_and_accepts_another_folder(self):
        self.add_scope("legacy", "course")
        with store.connect(self.index, write=True) as db:
            db.execute("UPDATE source SET scope_id = 'phys.101' WHERE scope_id = 'legacy'")
        self.assertEqual(self.rule("phys.101")["mode"], "ask")
        self.assertEqual(self.rule("phys.101", "auto")["mode"], "auto")
        self.assertEqual(self.rule("phys.101")["mode"], "auto")
        second = self.root / "second-folder"
        second.mkdir()
        added = store.add_source(self.index, second, "course", "phys.101")
        self.assertEqual(added["scope_id"], "phys.101")
        ids = [source["scope_id"] for source in store.list_sources(self.index)["sources"]]
        self.assertEqual(ids.count("phys.101"), 2)

    def test_legacy_star_scope_cannot_read_or_change_the_kind_default(self):
        self.add_scope("legacy", "course")
        with store.connect(self.index, write=True) as db:
            db.execute("UPDATE source SET scope_id = '*' WHERE scope_id = 'legacy'")
        self.rule("--kind", "course", "never")
        for args in (("*",), ("*", "auto")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "reserved for kind defaults"):
                self.rule(*args)
        self.assertEqual(self.rule("--kind", "course")["mode"], "never")
        self.assertEqual(self.rule("qc101")["mode"], "never")

    def test_old_index_reads_without_upgrade_and_upgrades_on_set(self):
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("DROP TABLE transcribe_permission")
            db.execute("DROP TABLE transcribe_claim")
            db.execute("ALTER TABLE transcript DROP COLUMN checked")
        self.assertEqual(self.rule("qc101")["mode"], "ask")
        with store.connect(self.index) as db:
            self.assertEqual(permission.mode(db, "course", "qc101"), "ask")
            self.assertFalse(store._table_sql(db, "transcribe_permission"))
            self.assertIsNone(permission.pending_report(db, "workspace"))
        self.assertEqual(self.rule("qc101", "auto")["mode"], "auto")
        with store.connect(self.index) as db:
            self.assertEqual(permission.mode(db, "course", "qc101"), "auto")
            self.assertTrue(store._table_sql(db, "transcribe_claim"))
            self.assertIn("checked", {row[1] for row in db.execute("PRAGMA table_info(transcript)")})

    def test_sync_reports_modes_once_and_keeps_acceptance(self):
        self.add_scope("ams-ecal", "project")
        self.add_scope("private", "course")
        self.rule("--kind", "course", "auto")
        self.rule("private", "never")
        sync.sync(self.index)
        with store.connect(self.index, write=True) as db:
            db.execute("INSERT OR REPLACE INTO page SELECT id, 1, 0, 1 FROM document")
            db.execute("INSERT INTO page SELECT d.id, 2, 0, 1 FROM document d JOIN source s ON d.source = s.id "
                       "WHERE s.scope_id = 'qc101'")
            db.execute("UPDATE document SET status = 'needs_transcription'")  # mostly scanned documents
            db.execute("INSERT INTO transcribe_page SELECT document, page, printf('%064d', document * 10 + page) "
                       "FROM page")
        first = sync.sync(self.index)
        self.assertEqual(first["read_automatically"], {"qc101": 2})
        item, = first["attention"]
        self.assertEqual(item["kind"], "pages_to_transcribe")
        self.assertIn("qc101 2 (reads automatically)", item["detail"])
        self.assertIn("ams-ecal 1 (ask first)", item["detail"])
        self.assertNotIn("private", item["detail"])
        self.assertEqual(len(item["names"]), 2)
        self.assertIn('--topic "TOPIC" --limit 10', item["action"])
        self.assertIn("submit FILE --engine MODEL", item["action"])
        self.assertEqual(sync.sync(self.index)["still_open"], {"pages_to_transcribe": 2})
        report = sync.sync(self.index, accept=[item["id"]])
        self.assertEqual(report["accepted"], {item["id"]: 2})
        self.assertNotIn("still_open", report)
