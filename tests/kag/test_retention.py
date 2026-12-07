"""Document retention, historical indexes and folder identity invariants."""

import hashlib
import json
import random
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from runtime.kag import extract, knowledge, retrieve, store, sync, transcribe


FIXTURES = Path(__file__).with_name("fixtures") / "sync-indexes.zip"


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.index = self.base / "index.sqlite3"

    def test_historical_indexes_keep_documents_pages_and_transcripts(self):
        with ZipFile(FIXTURES) as fixtures:
            for revision in ("v1.4.0", "6f5f388", "c3763f4"):
                with self.subTest(revision=revision):
                    base = self.base / revision
                    notes, scans = base / "notes", base / "scans"
                    notes.mkdir(parents=True)
                    scans.mkdir()
                    if revision == "v1.4.0":
                        for number in range(5):
                            (notes / f"week{number:02}.md").write_text(f"momentum lesson {number}", encoding="utf-8")
                    else:
                        (notes / "readme.txt").write_text("unrelated", encoding="utf-8")
                    scan = scans / "scan.pdf"
                    scan.write_bytes(fixtures.read("scan.pdf"))
                    index = base / "index.sqlite3"
                    index.write_bytes(fixtures.read(f"{revision}.sqlite3"))
                    with closing(sqlite3.connect(index)) as db, db:
                        columns = {row[1] for row in db.execute("PRAGMA table_info(source)")}
                        for root in (notes, scans):
                            db.execute("UPDATE source SET root = ? WHERE scope_id = ?", (str(root), root.name))
                            if "identity" in columns:
                                db.execute("UPDATE source SET identity = ? WHERE scope_id = ?",
                                           (store.folder_identity(root), root.name))
                        expected = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                    for table in ("document", "page", "chunk", "transcript", "transcript_current")}
                    before = index.read_bytes()
                    self.assertTrue(store.ask(index, "gyroscope")["passages"])
                    with patch.object(extract, "detect_tools", return_value={"pdftotext": None}):
                        sync.sync(index, dry_run=True)
                        self.assertEqual(index.read_bytes(), before)
                        sync.sync(index)
                    with store.connect(index) as db:
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                        for table, count in expected.items():
                            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count, table)
                        self.assertEqual(db.execute("SELECT count(*) FROM document WHERE missing_since IS NOT NULL")
                                         .fetchone()[0], 0 if revision == "v1.4.0" else 5)
                    scans.rename(base / ".offline")
                    sync.sync(index)
                    self.assertTrue(store.ask(index, "gyroscope")["passages"])

    def test_missing_linked_document_and_transcripts_restore_and_purge(self):
        folder = self.base / "scans"
        folder.mkdir()
        scan = folder / "scan.pdf"
        scan.write_bytes(b"scan-content")
        profile = self.base / "profile.sqlite3"
        submission = self.base / "submission.json"
        store.add_source(self.index, folder, "course", "scans")
        with closing(sqlite3.connect(profile)) as db, db:
            db.execute("CREATE TABLE capability (id TEXT, title TEXT)")
            db.execute("INSERT INTO capability VALUES ('gyroscope', 'gyroscope')")
        with patch.object(extract, "detect_tools", return_value={"pdftotext": "synthetic"}), patch.object(
                extract, "extract", return_value=extract.Extraction(
                    "needs_transcription", "pdftotext/3/text/auto", ("",), pending_pages=frozenset({1}))):
            sync.sync(self.index, profile)
        with store.connect(self.index, write=True) as db:
            key = db.execute("SELECT page_key FROM transcribe_page").fetchone()[0]
            db.execute("INSERT INTO transcribe_export VALUES (?, '1')", (key,))

        def submit(text, replace=False):
            submission.write_text(json.dumps([dict(page_key=key, text=text, confidence="high", blank=False)]),
                                  encoding="utf-8")
            transcribe.submit(self.index, submission, "fixture", replace=replace)

        submit("Momentum gyroscope")
        self.assertEqual(knowledge.link(self.index, profile)["mentions_added"], 1)
        scan.unlink()
        sync.sync(self.index, profile)
        self.assertFalse(retrieve.retrieve(self.index, "gyroscope", profile, "scans")["passages"])
        self.assertEqual(knowledge.link(self.index, profile)["documents"], 0)
        self.assertEqual(transcribe.status(self.index)["done"], 0)
        self.assertFalse(transcribe.next_batch(self.index, out=self.base / "batches")["batch"])
        with store.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM kag_mention").fetchone()[0], 1)
        submit("Revised gyroscope", replace=True)
        scan.write_bytes(b"scan-content")
        with patch.object(extract, "detect_tools", return_value={"pdftotext": None}), patch.object(
                extract, "extract", side_effect=AssertionError("unchanged PDF should be restored")):
            sync.sync(self.index, profile)
        self.assertTrue(store.ask(self.index, "revised")["passages"])
        self.assertEqual(transcribe.status(self.index)["done"], 1)
        scan.unlink()
        sync.sync(self.index)
        with store.connect(self.index, write=True) as db:
            db.execute("UPDATE document SET missing_since = '2000-01-01'")
        sync.sync(self.index)
        with store.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM document").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM transcript").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM transcript_current").fetchone()[0], 1)

    def test_transcription_offer_counts_distinct_sources_with_the_same_relative_path(self):
        for name in ("originals", "other"):
            root = self.base / name
            root.mkdir()
            (root / "scan.pdf").write_text(name, encoding="utf-8")
            store.add_source(self.index, root, "course", "same-scope")
        with patch.object(extract, "detect_tools", return_value={"pdftotext": "synthetic"}), patch.object(
                extract, "extract", return_value=extract.Extraction(
                    "needs_transcription", "pdftotext", ("",), pending_pages=frozenset({1}))):
            report = sync.sync(self.index)
        offer = next(item for item in report["attention"] if item["kind"] == "pages_to_transcribe")
        self.assertIn(f"same-scope {transcribe.status(self.index)['pending']}", offer["detail"])
        self.assertEqual(len(offer["names"]), 2)

    def test_seeded_interleaving_preserves_scope_and_missing_content(self):
        rng = random.Random(271828)
        sources, removed, rejected = {}, [], set()
        serial = 0
        operations = ("add", "edit", "rename", "cross-source", "delete", "restore", "folder rename",
                      "swap", "replace")
        performed = Counter()

        def add(root):
            new = root / f"note{serial}.md"
            new.write_text(f"Indexed contents {serial}.", encoding="utf-8")
            return new

        for serial in range(3):
            root = self.base / f"source{serial}"
            root.mkdir()
            source = store.add_source(self.index, root, "course", f"scope{serial}")["id"]
            sources[source] = root
            add(root)
            (root / f"anchor{serial}.md").write_text(f"Original source {serial}", encoding="utf-8")
        sync.sync(self.index)
        previous_missing = {}
        for serial in range(3, 102):
            action = rng.choice(operations)
            source, other = rng.sample(list(sources), 2)
            root = sources[source]
            choices = sorted(root.glob("note*.md"))
            file = rng.choice(choices) if choices else None
            replacement = None
            if action == "add":
                add(root)
            elif action == "edit" and file:
                file.write_text(f"Edited contents at step {serial}." + "e" * serial, encoding="utf-8")
            elif action == "rename" and file:
                file.rename(root / f"note{serial}.md")
            elif action == "cross-source" and file:
                file.rename(sources[other] / f"note{serial}.md")
            elif action == "delete" and file:
                removed.append((source, file.name, file.read_bytes()))
                file.unlink()
            elif action == "restore" and removed:
                owner, name, content = removed.pop(rng.randrange(len(removed)))
                target = sources[owner] / name
                if target.exists():
                    target = target.with_name(f"note{serial}.md")
                target.write_bytes(content)
            elif action == "folder rename":
                sources[source] = root.rename(self.base / f"moved{serial}")
            elif action == "swap":
                destination = sources[other]
                temporary = root.rename(self.base / "swapping")
                sources[other] = destination.rename(root)
                sources[source] = temporary.rename(destination)
            elif action == "replace":
                original = root.rename(self.base / ".original")
                root.mkdir()
                replacement = root / f"note{serial}.md"
                replacement.write_text(f"Foreign content {serial}.", encoding="utf-8")
                rejected.add(hashlib.sha256(replacement.read_bytes()).hexdigest())
                sources[source] = original
            else:
                continue
            performed[action] += 1
            with self.subTest(serial=serial, action=action):
                report = sync.sync(self.index, everything=True)
                if replacement:
                    self.assertTrue(any(item["kind"] == "folder_replaced" and item["subject"] == str(root)
                                        for item in report["attention"]))
                with store.connect(self.index) as db:
                    rows = {row["id"]: row for row in db.execute("SELECT * FROM document")}
                    chunks = dict(db.execute("SELECT document, text FROM chunk"))
                    for row in rows.values():
                        self.assertNotIn(row["sha256"], rejected)
                        if row["missing_since"] is None:
                            actual = sources[row["source"]] / row["relpath"]
                            self.assertTrue(actual.is_file(), actual)
                            self.assertEqual(hashlib.sha256(actual.read_bytes()).hexdigest(), row["sha256"], actual)
                            self.assertEqual(chunks[row["id"]], actual.read_text(encoding="utf-8"))
                    for document, (digest, text) in previous_missing.items():
                        self.assertIn(document, rows)
                        self.assertEqual(rows[document]["sha256"], digest)
                        self.assertEqual(chunks[document], text)
                    previous_missing = {row["id"]: (row["sha256"], chunks[row["id"]])
                                        for row in rows.values() if row["missing_since"]}
            if replacement:
                replacement.unlink()
                root.rmdir()
                sources[source] = original.rename(root)
        self.assertEqual(set(performed), set(operations), performed)
