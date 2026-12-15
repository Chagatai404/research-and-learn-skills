"""Transcript safety: one reconciliation rule, 1.4.2 upgrade backfill, recovery and partial restores.

Every test here runs without Poppler: pages are registered the way ingestion registers them
(transcribe.link_pages), and the 1.4.2 index is built from the SQL that version created.
Only the real-PDF rebuild test needs pdftotext, which ingestion uses.
"""

import argparse
import hashlib
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.kag import commands, store, sync, transcribe, transcripts
from tests.kag.test_transcribe import _make_scan

# The tables a 1.4.2 index has, as v1.4.2 created them (dumped from a genuine 1.4.2 index).
LEGACY_1_4_2 = (
    """CREATE TABLE source (
        id INTEGER PRIMARY KEY, root TEXT NOT NULL UNIQUE,
        scope_kind TEXT NOT NULL CHECK (scope_kind IN ('course', 'project', 'knowledge')),
        scope_id TEXT NOT NULL, include TEXT NOT NULL, exclude TEXT NOT NULL, added TEXT NOT NULL
    , identity TEXT, previous_owner TEXT)""",
    """CREATE TABLE document (
        id INTEGER PRIMARY KEY, source INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
        relpath TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT, mtime INTEGER, size INTEGER,
        pages INTEGER NOT NULL, status TEXT NOT NULL
            CHECK (status IN ('ok', 'unsupported', 'needs_transcription', 'error')),
        extractor TEXT NOT NULL, error TEXT, indexed TEXT NOT NULL, missing_since TEXT, ctime INTEGER,
        UNIQUE (source, relpath)
    )""",
    "CREATE INDEX document_hash ON document(sha256, extractor)",
    """CREATE TABLE page (
        document INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
        page INTEGER NOT NULL, chars INTEGER NOT NULL, needs_transcription INTEGER NOT NULL,
        PRIMARY KEY (document, page)
    )""",
    """CREATE TABLE transcribe_override (
        id INTEGER PRIMARY KEY, pattern TEXT NOT NULL UNIQUE, mode TEXT NOT NULL CHECK (mode IN ('require', 'ignore'))
    )""",
    """CREATE TABLE transcribe_page (
        document INTEGER NOT NULL, page INTEGER NOT NULL, page_key TEXT NOT NULL,
        PRIMARY KEY (document, page), FOREIGN KEY (document, page) REFERENCES page(document, page) ON DELETE CASCADE
    )""",
    "CREATE INDEX transcribe_page_key ON transcribe_page(page_key)",
    """CREATE TABLE transcribe_export (
        page_key TEXT PRIMARY KEY, prompt_version TEXT NOT NULL
    )""",
    """CREATE TABLE transcript (
        id INTEGER PRIMARY KEY, page_key TEXT NOT NULL, engine TEXT NOT NULL, prompt_version TEXT NOT NULL,
        text TEXT NOT NULL, confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
        blank INTEGER NOT NULL CHECK (blank IN (0, 1)), verified INTEGER NOT NULL DEFAULT 0,
        submitted TEXT NOT NULL
    )""",
    "CREATE INDEX transcript_cache ON transcript(page_key, engine, prompt_version, id)",
    """CREATE TABLE transcript_current (
        page_key TEXT PRIMARY KEY, transcript INTEGER NOT NULL REFERENCES transcript(id)
    )""",
    """CREATE TABLE transcript_chunk (
        chunk_id INTEGER PRIMARY KEY, document INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
        page INTEGER NOT NULL, transcript INTEGER NOT NULL REFERENCES transcript(id)
    )""",
    "CREATE INDEX transcript_chunk_page ON transcript_chunk(document, page)",
)
LEGACY_FTS = """CREATE VIRTUAL TABLE chunk USING fts5(
    text, document UNINDEXED, page UNINDEXED, locator UNINDEXED,
    tokenize='unicode61 remove_diacritics 2'
)"""
LEGACY_FALLBACK = ("CREATE TABLE chunk (text TEXT NOT NULL, document INTEGER NOT NULL, "
                   "page INTEGER NOT NULL, locator TEXT NOT NULL)")
LATER = timedelta(hours=1)


def key(number):
    return f"{number:064x}"


def record(number, text="first", **fields):
    return {"format": 1, "page_key": key(number), "files": [], "engine": "fixture", "prompt_version": "1",
            "text": text, "confidence": "high", "blank": False, "verified": False, "checked": False,
            "submitted": "2020-01-01T12:00:00+00:00", **fields}


def save(folder, data, name=None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (name or f"{data['page_key']}.json")).write_text(json.dumps(data), encoding="utf-8")


def later():
    """A clock an hour ahead, so the folder counts as settled and its state is remembered."""
    return datetime.now(timezone.utc) + LATER


class SafetyBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.db = self.base / "state" / "kag.sqlite3"
        self.folder = self.db.parent / "transcripts"
        self.submission = self.base / "submission.json"
        patcher = patch.object(transcribe, "TRANSCRIBE_DIR", self.base / "batches")
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, keys, root_name="source", scope="c1", relpath="scan.pdf"):
        """Register pages the way ingestion does, without rendering or extracting anything."""
        root = self.base / root_name
        root.mkdir(exist_ok=True)
        source = store.add_source(self.db, root, "course", scope)["id"]
        with store.connect(self.db, write=True) as db:
            document = db.execute(
                """INSERT INTO document(source, relpath, kind, sha256, mtime, pages, status, extractor, indexed)
                   VALUES (?, ?, 'pdf', 'fixture', 0, ?, 'needs_transcription', 'fixture', 'now')""",
                (source, relpath, len(keys)),
            ).lastrowid
            for number, page_key in enumerate(keys, 1):
                db.execute("INSERT INTO page VALUES (?, ?, 0, 1)", (document, number))
                db.execute("INSERT OR IGNORE INTO transcribe_export VALUES (?, '1')", (page_key,))
            transcribe.link_pages(db, document, relpath, list(enumerate(keys, 1)))
        return document

    def submit(self, entries, engine="fixture-vision", **kwargs):
        self.submission.write_text(json.dumps(entries), encoding="utf-8")
        return transcribe.submit(self.db, self.submission, engine, **kwargs)

    def entry(self, number, text):
        return {"page_key": key(number), "text": text, "confidence": "high", "blank": False}

    def current(self, number):
        with store.connect(self.db) as db:
            row = transcribe._current(db, key(number))
            return None if row is None else (row["text"], bool(row["verified"]), bool(row["checked"]),
                                             row["submitted"])

    def on_disk(self, number, folder=None):
        path = (folder or self.folder) / f"{key(number)}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def write_open(self):
        with store.connect(self.db, write=True):
            pass

    def legacy_index(self, root, text="Synthetic legacy theorem", verified=True, sha256="fixture"):
        """Build an index exactly as 1.4.2 left it after `transcribe submit` and `transcribe verify`."""
        root.mkdir(exist_ok=True)
        page_key = transcribe._pdf_key(sha256, 1)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            for statement in LEGACY_1_4_2:
                db.execute(statement)
            try:
                db.execute(LEGACY_FTS)
            except sqlite3.OperationalError:
                db.execute(LEGACY_FALLBACK)
            now = "2026-06-01T10:00:00+00:00"
            db.execute("INSERT INTO source VALUES (1, ?, 'course', 'legacy', '[]', '[]', ?, NULL, NULL)",
                       (str(root), now))
            db.execute("""INSERT INTO document VALUES (1, 1, 'scan.pdf', 'pdf', ?, 0, 0, 1, 'ok',
                          'pdftotext/legacy', NULL, ?, NULL, 0)""", (sha256, now))
            db.execute("INSERT INTO page VALUES (1, 1, 0, 0)")
            db.execute("INSERT INTO transcribe_page VALUES (1, 1, ?)", (page_key,))
            db.execute("INSERT INTO transcribe_export VALUES (?, '1')", (page_key,))
            db.execute("""INSERT INTO transcript VALUES (1, ?, 'legacy-vision', '1', ?, 'high', 0, ?,
                          '2026-06-01T10:05:00+00:00')""", (page_key, text, int(verified)))
            db.execute("INSERT INTO transcript_current VALUES (?, 1)", (page_key,))
            chunk = db.execute("INSERT INTO chunk VALUES (?, 1, 1, 'scan.pdf#page=1')", (text,)).lastrowid
            db.execute("INSERT INTO transcript_chunk VALUES (?, 1, 1, 1)", (chunk,))
        return page_key


class ReconcileTests(unittest.TestCase):
    def rec(self, text="a", verified=False, checked=False, submitted="2024-01-01T00:00:00+00:00", engine="e"):
        return {"page_key": key(1), "engine": engine, "prompt_version": "1", "text": text, "confidence": "high",
                "blank": False, "verified": verified, "checked": checked, "submitted": submitted}

    def test_precedence_verified_checked_unverified_then_newer(self):
        verified_old = self.rec("v", verified=True, submitted="2020-01-01T00:00:00Z")
        checked_new = self.rec("c", checked=True, submitted="2025-01-01T00:00:00Z")
        plain_newest = self.rec("u", submitted="2026-01-01T00:00:00Z")
        for first, second, expected in [(verified_old, checked_new, "v"), (checked_new, plain_newest, "c"),
                                        (verified_old, plain_newest, "v")]:
            self.assertEqual(transcripts.reconcile(first, second)["text"], expected)
            self.assertEqual(transcripts.reconcile(second, first)["text"], expected)
        older, newer = self.rec("old", checked=True), self.rec("new", checked=True, submitted="2025-01-01T00:00:00Z")
        self.assertEqual(transcripts.reconcile(older, newer)["text"], "new")
        self.assertEqual(transcripts.reconcile(newer, older)["text"], "new")

    def test_identical_text_merges_flags_and_keeps_the_winning_revision(self):
        index = self.rec("same", checked=True, submitted="2026-01-01T00:00:00Z", engine="new-engine")
        incoming = self.rec("same", verified=True, submitted="2020-01-01T00:00:00Z", engine="user")
        merged = transcripts.reconcile(index, incoming)
        self.assertEqual((merged["verified"], merged["checked"]), (True, True))
        self.assertEqual((merged["engine"], merged["submitted"]), ("user", "2020-01-01T00:00:00Z"))
        # Review finding 3: verified A 2020, then verified A 2026, then verified B 2023.
        state = self.rec("A", verified=True, submitted="2020-01-01T00:00:00Z")
        state = transcripts.reconcile(state, self.rec("A", verified=True, submitted="2026-01-01T00:00:00Z"))
        self.assertEqual(state["submitted"], "2026-01-01T00:00:00Z")
        state = transcripts.reconcile(state, self.rec("B", verified=True, submitted="2023-01-01T00:00:00Z"))
        self.assertEqual(state["text"], "A")

    def test_superseded_record_never_wins_and_ties_agree_in_both_directions(self):
        current = self.rec("replacement", submitted="2026-01-01T00:00:00Z")
        old_verified = self.rec("original", verified=True, submitted="2020-01-01T00:00:00Z")
        self.assertEqual(transcripts.reconcile(current, old_verified, superseded=True)["text"], "replacement")
        tie_a, tie_b = self.rec("alpha"), self.rec("beta")
        self.assertEqual(transcripts.reconcile(tie_a, tie_b)["text"], transcripts.reconcile(tie_b, tie_a)["text"])


class UpgradeFromLegacyTests(SafetyBase):
    def test_1_4_2_index_backfills_once_on_first_write_and_rebuild_restores_verified_text(self):
        page_key = self.legacy_index(self.base / "source")
        # A read-only open of the untouched 1.4.2 index works and changes nothing.
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(store.ask(self.db, "theorem")["passages"][0]["transcription"], "verified")
        with store.connect(self.db) as db:
            self.assertFalse(transcripts.pending(db, self.db))
            self.assertEqual(transcripts.sync_items(db, "cli"), [])
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        self.assertFalse(self.folder.exists())

        # The first write open after the upgrade writes the existing transcript, without any command.
        self.write_open()
        saved = json.loads((self.folder / f"{page_key}.json").read_text(encoding="utf-8"))
        self.assertEqual((saved["text"], saved["verified"], saved["checked"]),
                         ("Synthetic legacy theorem", True, False))
        with store.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transcript_unsaved").fetchone()[0], 0)

        # Once only: later write opens neither export nor read a file (they only compare file sizes and times).
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        (self.base / "other").mkdir()
        with patch.object(transcripts, "_export") as exported, patch.object(transcripts, "_read") as read:
            self.write_open()
            store.add_source(self.db, self.base / "other", "course", "other")
        exported.assert_not_called()
        read.assert_not_called()

        # Delete the index and rebuild: the verified text comes back for the same page.
        self.db.unlink()
        root = self.base / "rebuilt"
        root.mkdir()
        source = store.add_source(self.db, root, "course", "legacy")["id"]
        with store.connect(self.db, write=True) as db:
            document = db.execute(
                """INSERT INTO document(source, relpath, kind, sha256, mtime, pages, status, extractor, indexed)
                   VALUES (?, 'scan.pdf', 'pdf', 'fixture', 0, 1, 'needs_transcription', 'fixture', 'now')""",
                (source,)).lastrowid
            db.execute("INSERT INTO page VALUES (?, 1, 0, 1)", (document,))
            transcribe.link_pages(db, document, "scan.pdf", [(1, page_key)])
        self.assertEqual(store.ask(self.db, "theorem")["passages"][0]["transcription"], "verified")
        self.assertEqual(transcribe.status(self.db)["pending"], 0)

    @unittest.skipUnless(shutil.which("pdftotext"), "Ingesting a PDF requires pdftotext")
    def test_1_4_2_index_upgraded_by_sync_then_rebuilt_from_the_pdf(self):
        root = self.base / "source"
        root.mkdir()
        _make_scan(root / "scan.pdf")
        digest = hashlib.sha256((root / "scan.pdf").read_bytes()).hexdigest()
        page_key = self.legacy_index(root, sha256=digest)
        sync.sync(self.db)
        self.assertTrue((self.folder / f"{page_key}.json").is_file())

        self.db.unlink()
        store.add_source(self.db, root, "course", "legacy")
        store.ingest(self.db)
        self.assertEqual(transcribe.status(self.db)["pending"], 0)
        self.assertEqual(store.ask(self.db, "theorem")["passages"][0]["transcription"], "verified")


class ExportSafetyTests(SafetyBase):
    def test_export_imports_a_stronger_default_file_instead_of_replacing_it(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "index text")])
        save(self.folder, record(1, "verified on another computer", verified=True))
        result = transcripts.export_transcripts(self.db)
        self.assertEqual(result["imported"], 1)
        self.assertEqual(self.on_disk(1)["text"], "verified on another computer")
        self.assertTrue(self.on_disk(1)["verified"])
        self.assertEqual(self.current(1)[:2], ("verified on another computer", True))
        self.assertEqual(store.ask(self.db, "computer")["passages"][0]["transcription"], "verified")

    def test_export_to_another_folder_keeps_a_stronger_file_and_reports_it(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "index text")])
        other = self.base / "backup"
        save(other, record(1, "verified elsewhere", verified=True))
        before = (other / f"{key(1)}.json").read_bytes()
        result = transcripts.export_transcripts(self.db, out=other)
        self.assertEqual(result["kept"], 1)
        self.assertEqual((other / f"{key(1)}.json").read_bytes(), before)
        self.assertEqual(self.current(1)[0], "index text")

    def test_submit_after_a_stronger_file_arrived_does_not_overwrite_it(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "first reading")])
        save(self.folder, record(1, "user corrected", verified=True, submitted="2030-01-01T00:00:00+00:00"))
        # The write open merges the stronger file first, so the old text is now a replacement of verified text.
        with self.assertRaisesRegex(ValueError, "verified"):
            self.submit([self.entry(1, "first reading")], checked=True)
        self.assertEqual(self.on_disk(1)["text"], "user corrected")
        self.assertTrue(self.on_disk(1)["verified"])
        self.assertEqual(self.current(1)[:2], ("user corrected", True))
        # Without the automatic merge, the export after submit still refuses to overwrite the file.
        save(self.folder, record(1, "corrected again", verified=True, submitted="2031-01-01T00:00:00+00:00"))
        with patch.object(transcripts, "catch_up"):
            transcribe.verify(self.db, key(1))
        self.assertEqual(self.on_disk(1)["text"], "corrected again")
        self.assertEqual(self.current(1)[0], "corrected again")

    def test_explicit_replacements_are_not_undone_by_the_old_file(self):
        self.seed([key(1), key(2)])
        self.submit([self.entry(1, "first text"), self.entry(2, "checked text")], checked=True)
        transcribe.verify(self.db, key(1))
        self.assertTrue(self.on_disk(1)["verified"])
        self.assertTrue(self.on_disk(2)["checked"])

        self.submit([self.entry(1, "user replaced it")], replace_verified=True)
        self.submit([self.entry(2, "revised, not yet checked")], replace=True)
        self.assertEqual(self.on_disk(1)["text"], "user replaced it")
        self.assertFalse(self.on_disk(1)["verified"])
        self.assertEqual(self.on_disk(2)["text"], "revised, not yet checked")
        transcripts.export_transcripts(self.db)
        transcripts.import_transcripts(self.db)
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        self.assertEqual(self.current(1)[:2], ("user replaced it", False))
        self.assertEqual(self.current(2)[:3], ("revised, not yet checked", False, False))
        # The verified file the user chose to replace is kept under another name, never overwritten.
        aside = list(self.folder.glob(f"{key(1)}.json.replaced-*"))
        self.assertEqual(len(aside), 1)
        self.assertEqual(json.loads(aside[0].read_text(encoding="utf-8"))["verified"], True)

    def test_a_copy_verified_elsewhere_after_a_replacement_is_not_superseded(self):
        # N4: X was replaced by N while unverified; another computer verified X. That is new evidence.
        self.seed([key(1)])
        self.submit([self.entry(1, "X text")])
        x = self.on_disk(1)
        self.submit([self.entry(1, "N text")], replace=True)
        save(self.folder, {**x, "verified": True, "files": []})
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
            self.write_open()
        self.assertEqual(self.current(1)[:2], ("X text", True))
        self.assertEqual((self.on_disk(1)["text"], self.on_disk(1)["verified"]), ("X text", True))

    def test_a_replaced_revision_at_least_as_strong_stays_superseded(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "X text")], checked=True)
        x = self.on_disk(1)
        self.submit([self.entry(1, "N text")], replace=True)
        save(self.folder, x)  # the same checked X, nothing new: the replacement stands
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        self.assertEqual(self.current(1)[0], "N text")
        self.assertEqual(self.on_disk(1)["text"], "N text")
        self.assertEqual(len(list(self.folder.glob(f"{key(1)}.json.replaced-*"))), 0)

    def test_decided_write_never_overwrites_a_verified_file(self):
        target = self.base / "folder" / f"{key(1)}.json"
        save(target.parent, record(1, "verified elsewhere", verified=True))
        item = {"key": key(1), "record": record(1, "index text"),
                "payload": transcripts._payload(record(1, "index text"), [])}
        self.assertEqual(transcripts._write_one(target, item, decided=True), "moved_aside")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["text"], "index text")
        aside = list(target.parent.glob(f"{key(1)}.json.replaced-*"))
        self.assertEqual(json.loads(aside[0].read_text(encoding="utf-8"))["text"], "verified elsewhere")

    def test_unreadable_file_is_moved_aside_and_future_format_is_kept(self):
        self.seed([key(1), key(2)])
        self.folder.mkdir(parents=True)
        (self.folder / f"{key(1)}.json").write_text("{broken", encoding="utf-8")
        save(self.folder, {**record(2, "from a newer version"), "format": 2})
        self.submit([self.entry(1, "good text"), self.entry(2, "index text")])
        self.assertEqual(self.on_disk(1)["text"], "good text")
        aside = list(self.folder.glob(f"{key(1)}.json.unreadable-*"))
        self.assertEqual(len(aside), 1)
        self.assertEqual(aside[0].read_text(encoding="utf-8"), "{broken")
        self.assertEqual(json.loads((self.folder / f"{key(2)}.json").read_text(encoding="utf-8"))["format"], 2)

    def test_a_page_kept_as_a_newer_version_file_stays_unsaved_and_is_reported(self):
        # N5: the newer file is kept, so this index's transcript is not on disk: never count it as saved.
        self.seed([key(1)])
        save(self.folder, {**record(1, "from a newer version"), "format": 2})
        result = self.submit([self.entry(1, "index text")])
        self.assertIn("newer version", result["export_warning"])
        with store.connect(self.db) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT page_key FROM transcript_unsaved")], [key(1)])
            _, _, members, detail, action = transcripts.sync_items(db, "cli")[0]
        self.assertIn("1 pages not saved", members)
        self.assertIn("Update Research and Learn", action)
        exported = transcripts.export_transcripts(self.db)
        self.assertEqual((exported["kept"], exported["total"], exported["skipped"]), (1, 0, 1))
        with store.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transcript_unsaved").fetchone()[0], 1)
        self.assertEqual(json.loads((self.folder / f"{key(1)}.json").read_text(encoding="utf-8"))["format"], 2)

    def test_full_export_reads_in_batches(self):
        self.seed([key(number) for number in range(1, 8)])
        self.submit([self.entry(number, f"page {number}") for number in range(1, 8)])
        sizes = []
        original = transcripts._fetch

        def counting(db, chunk):
            sizes.append(len(chunk))
            return original(db, chunk)

        with patch.object(transcripts, "EXPORT_BATCH", 3), patch.object(transcripts, "_fetch", side_effect=counting):
            result = transcripts.export_transcripts(self.db, out=self.base / "out")
        self.assertEqual(result["exported"], 7)
        self.assertEqual(sizes, [3, 3, 1])


class ImportSafetyTests(SafetyBase):
    def test_checked_text_is_not_replaced_by_a_newer_unchecked_revision(self):
        other = self.base / "external"
        save(other, record(1, "checked", checked=True))
        save(other, record(2, "verified", verified=True))
        transcripts.import_transcripts(self.db, other)
        save(other, record(1, "new unchecked", submitted="2025-01-01T00:00:00+00:00"))
        save(other, record(2, "new unchecked", submitted="2025-01-01T00:00:00+00:00"))
        transcripts.import_transcripts(self.db, other)
        self.assertEqual(self.current(1)[:3], ("checked", False, True))
        self.assertEqual(self.current(2)[:3], ("verified", True, False))

    def test_identical_text_keeps_the_newer_timestamp(self):
        other = self.base / "external"
        for text, year in [("user-correct", 2020), ("user-correct", 2026), ("outdated", 2023)]:
            save(other, record(4, text, verified=True, submitted=f"{year}-01-01T00:00:00+00:00"))
            transcripts.import_transcripts(self.db, other)
        self.assertEqual(self.current(4), ("user-correct", True, False, "2026-01-01T00:00:00+00:00"))

    def test_import_from_another_folder_writes_the_winners_to_the_default_folder(self):
        other = self.base / "external"
        for data in (record(1, "checked", checked=True), record(2, "verified", verified=True), record(3, "old")):
            save(other, data)
        result = transcripts.import_transcripts(self.db, other)
        self.assertEqual((result["imported"], result["saved"]), (3, 3))
        self.assertEqual(sorted(path.name for path in self.folder.glob("*.json")),
                         sorted(f"{key(n)}.json" for n in (1, 2, 3)))
        self.assertTrue(self.on_disk(2)["verified"])
        # A rebuild needs only the default folder.
        self.db.unlink()
        self.write_open()
        self.assertEqual(self.current(2)[:2], ("verified", True))

    def test_first_command_importing_another_folder_also_merges_the_default_folder(self):
        save(self.folder, record(1, "local verified", verified=True))
        other = self.base / "external"
        save(other, record(2, "external"))
        transcripts.import_transcripts(self.db, other)
        self.write_open()
        self.assertEqual(self.current(1)[:2], ("local verified", True))
        self.assertEqual(self.current(2)[0], "external")

    def test_populated_index_merges_new_default_files_without_rescanning(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "first page")])
        save(self.folder, record(9, "arrived from another computer", verified=True))
        self.write_open()
        self.assertEqual(self.current(9)[:2], ("arrived from another computer", True))
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()  # remembers the folder state once it has settled
        with patch.object(transcripts, "_read") as read, patch.object(transcripts, "_export") as exported:
            self.write_open()
        read.assert_not_called()
        exported.assert_not_called()

    def test_a_file_overwritten_in_place_is_merged_on_the_next_write(self):
        # N3: a sync tool rewrites a file in place; the folder's own time does not change.
        self.seed([key(1)])
        self.submit([self.entry(1, "first page")])
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()  # the folder state is remembered
        target = self.folder / f"{key(1)}.json"
        with store.connect(self.db) as db:
            fingerprint = transcripts._state(db)["folder"]
        verified = {**self.on_disk(1), "verified": True}
        with open(target, "r+b") as handle:  # same file, same folder entry
            handle.write(json.dumps(verified).encode("utf-8"))
            handle.truncate()
        self.assertEqual(transcripts._fingerprint(transcripts.check_node(self.folder)), fingerprint)
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        self.assertEqual(self.current(1)[:2], ("first page", True))

    def test_a_deleted_permanent_file_is_written_again(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "keep me")])
        (self.folder / f"{key(1)}.json").unlink()
        self.write_open()
        self.assertEqual(self.on_disk(1)["text"], "keep me")


class PartialRestoreTests(SafetyBase):
    def test_bad_files_are_reported_by_sync_not_reread_and_retried_once_fixed(self):
        save(self.folder, record(1, "good"))
        (self.folder / f"{key(2)}.json").write_text("{", encoding="utf-8")
        (self.folder / f"{key(3)}.json").write_text("[" * 100_000, encoding="utf-8")
        save(self.folder, record(4, "far future", submitted="9999-12-31T23:59:59-23:59"))
        (self.folder / f"{key(5)}.json").mkdir()

        self.seed([key(7)])  # the first write open restores what it can and is not blocked
        self.assertEqual(self.current(1)[0], "good")
        report = sync.sync(self.db)
        items = [item for item in report.get("attention", []) if item["kind"] == "transcripts_incomplete"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["names"], sorted(f"{key(n)}.json" for n in (2, 3, 4, 5)))
        self.assertIn("kag transcripts import", items[0]["action"])

        # Unchanged bad files are not read again on later writes.
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        with patch.object(transcripts, "_read") as read:
            self.write_open()
        read.assert_not_called()

        # Fixing a file in place is noticed by the next write.
        save(self.folder, record(2, "fixed now", verified=True))
        self.write_open()
        self.assertEqual(self.current(2)[:2], ("fixed now", True))
        with store.connect(self.db) as db:
            names = transcripts.sync_items(db, "cli")[0][2]
        self.assertNotIn(f"{key(2)}.json", names)

        # The explicit import tries every file again and lists what still fails.
        result = transcripts.import_transcripts(self.db)
        self.assertEqual(sorted(error["file"] for error in result["errors"]),
                         sorted(f"{key(n)}.json" for n in (3, 4, 5)))

    def test_a_bad_folder_never_blocks_writes_or_sync(self):
        self.db.parent.mkdir(parents=True)
        self.folder.write_text("not a folder", encoding="utf-8")
        self.seed([key(1)])
        result = self.submit([self.entry(1, "still searchable")])
        self.assertEqual(result["submitted"], 1)
        self.assertIn("export_warning", result)
        self.assertTrue(store.ask(self.db, "searchable")["passages"])
        report = sync.sync(self.db)
        item = next(item for item in report["attention"] if item["kind"] == "transcripts_incomplete")
        self.assertIn("transcripts folder", item["names"])
        self.assertIn("1 pages not saved", item["names"])

    def test_folder_listing_errors_are_recorded_not_raised(self):
        self.seed([key(1)])
        self.folder.mkdir(parents=True, exist_ok=True)
        with patch.object(transcripts, "_listing", side_effect=PermissionError("Access is denied")):
            self.write_open()
            with store.connect(self.db) as db:
                self.assertEqual(transcripts._state(db).get("folder_error"), "Access is denied")
        self.write_open()
        with store.connect(self.db) as db:
            self.assertNotIn("folder_error", transcripts._state(db))

    def test_an_unexpected_error_in_one_record_restores_the_rest(self):
        for number in (1, 2, 3):
            save(self.folder, record(number, f"page {number}"))
        original = transcripts._import_record

        def flaky(db, item):
            if item["page_key"] == key(2):
                raise RuntimeError("unexpected")
            return original(db, item)

        with patch.object(transcripts, "_import_record", side_effect=flaky):
            self.seed([key(7)])
        self.assertEqual((self.current(1)[0], self.current(2), self.current(3)[0]), ("page 1", None, "page 3"))
        with store.connect(self.db) as db:
            self.assertEqual(transcripts.sync_items(db, "cli")[0][2], [f"{key(2)}.json"])
        transcripts.import_transcripts(self.db)  # the explicit import tries it again
        self.assertEqual(self.current(2)[0], "page 2")

    def test_a_failing_automatic_step_never_blocks_the_write_and_waits_before_retrying(self):
        self.seed([key(1)])
        save(self.folder, record(9, "waiting"))
        with patch.object(transcripts, "_merge_default", side_effect=RuntimeError("broken step")) as merge:
            result = self.submit([self.entry(1, "still committed")])
            self.write_open()
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(merge.call_count, 1)  # the second write waited instead of failing again
        self.assertTrue(store.ask(self.db, "committed")["passages"])
        with store.connect(self.db) as db:
            item = transcripts.sync_items(db, "cli")[0]
        self.assertIn("automatic restore", item[2])
        with patch.object(transcripts, "_now", side_effect=lambda: datetime.now(timezone.utc) + transcripts.RETRY * 2):
            self.write_open()
        self.assertEqual(self.current(9)[0], "waiting")
        with store.connect(self.db) as db:
            self.assertEqual(transcripts.sync_items(db, "cli"), [])

    def test_newer_format_files_are_kept_and_named_apart(self):
        save(self.folder, {**record(1, "from a newer version"), "format": 2})
        self.seed([key(7)])
        self.assertIsNone(self.current(1))
        with store.connect(self.db) as db:
            _, _, members, _, action = transcripts.sync_items(db, "cli")[0]
        self.assertEqual(members, [f"{key(1)}.json (newer version)"])
        self.assertIn("Update Research and Learn", action)
        self.assertNotIn("remove", action)
        self.assertEqual(json.loads((self.folder / f"{key(1)}.json").read_text(encoding="utf-8"))["format"], 2)

    def test_large_restore_applies_files_in_short_batches(self):
        for number in range(1, 26):
            save(self.folder, record(number, f"page {number}"))
        batches = []
        original = transcripts._apply_batch

        def counting(index_path, parsed, counts, *, default):
            batches.append(len(parsed))
            return original(index_path, parsed, counts, default=default)

        with patch.object(transcripts, "IMPORT_BATCH", 10), \
                patch.object(transcripts, "_apply_batch", side_effect=counting):
            self.write_open()
        self.assertEqual(batches, [10, 10, 5])
        with store.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transcript_current").fetchone()[0], 25)
            self.assertEqual(db.execute("SELECT count(*) FROM transcript_unsaved").fetchone()[0], 0)


class RulesFileTests(SafetyBase):
    def rules(self):
        return json.loads((self.folder / "rules.json").read_text(encoding="utf-8"))

    def test_1_4_2_rules_are_saved_on_the_first_write(self):
        # N1: a 1.4.2 index has rules but never had a rules.json.
        self.legacy_index(self.base / "legacy")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO transcribe_override(pattern, mode) VALUES ('notes/*.pdf', 'ignore')")
        self.write_open()
        self.assertEqual(self.rules()["rules"], [{"pattern": "notes/*.pdf", "mode": "ignore"}])
        with patch.object(transcripts, "_save_rules") as saved:
            self.write_open()
        saved.assert_not_called()

    def test_a_missing_rules_file_is_written_again(self):
        self.seed([key(1)])
        transcribe.override(self.db, "a.pdf", "require")
        (self.folder / "rules.json").unlink()
        self.write_open()
        self.assertEqual(self.rules()["rules"], [{"pattern": "a.pdf", "mode": "require"}])

    def test_no_rules_writes_no_rules_file(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "text")])
        self.write_open()
        self.assertFalse((self.folder / "rules.json").exists())

    def test_a_changed_default_rules_file_is_merged_never_overwritten(self):
        self.seed([key(1)])
        transcribe.override(self.db, "a.pdf", "require")
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()
        # Another computer added a rule and a permission to the same rules.json.
        (self.folder / "rules.json").write_text(json.dumps({"format": 1, "rules": [
            {"pattern": "a.pdf", "mode": "require"}, {"pattern": "b.pdf", "mode": "ignore"}],
            "permissions": [{"scope_kind": "course", "scope_id": "c1", "mode": "auto"}]}), encoding="utf-8")
        transcribe.override(self.db, "c.pdf", "ignore")  # this index adds one too
        self.assertEqual([rule["pattern"] for rule in self.rules()["rules"]], ["a.pdf", "b.pdf", "c.pdf"])
        self.assertEqual(self.rules()["permissions"], [{"scope_kind": "course", "scope_id": "c1", "mode": "auto"}])
        with store.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT mode FROM transcribe_permission").fetchone()[0], "auto")

    def test_an_unreadable_rules_file_is_moved_aside_and_modes_settle(self):
        self.seed([key(1)])
        transcribe.override(self.db, "a.pdf", "require")
        conflicting = json.dumps({"format": 1, "rules": [{"pattern": "a.pdf", "mode": "ignore"},
                                                         {"pattern": "b.pdf", "mode": "ignore"}]})
        (self.folder / "rules.json").write_text(conflicting, encoding="utf-8")
        self.write_open()  # missing entries are added; an entry the index has keeps the index's mode
        self.assertEqual(self.rules()["rules"], [{"pattern": "a.pdf", "mode": "require"},
                                                 {"pattern": "b.pdf", "mode": "ignore"}])
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["rules.json"])
        (self.folder / "rules.json").write_text("{broken", encoding="utf-8")
        self.write_open()
        self.assertEqual([rule["pattern"] for rule in self.rules()["rules"]], ["a.pdf", "b.pdf"])
        self.assertEqual([path.read_text(encoding="utf-8") for path in self.folder.glob("rules.json.unreadable-*")],
                         ["{broken"])

    def test_an_unwritable_rules_file_pauses_the_catch_up_then_retries(self):
        # R2-1: a rules.json that cannot be written must not rerun the catch-up on every write.
        self.seed([key(1)])
        transcribe.override(self.db, "a.pdf", "require")
        with patch.object(transcripts, "_now", side_effect=later):
            self.write_open()  # the folder state is remembered
        (self.folder / "rules.json").write_text(json.dumps(
            {"format": 1, "rules": [{"pattern": "b.pdf", "mode": "ignore"}]}), encoding="utf-8")
        calls = []
        real = transcripts.catch_up

        def counting(path):
            calls.append(path)
            return real(path)

        with patch.object(transcripts, "_now", side_effect=later), \
                patch.object(transcripts, "_write_if_changed", side_effect=PermissionError("Access is denied")), \
                patch.object(transcripts, "catch_up", side_effect=counting):
            for _ in range(5):
                self.write_open()
        self.assertEqual(len(calls), 1)  # the first write merges and fails; the rest wait
        with store.connect(self.db) as db:
            self.assertIn("Access is denied", transcripts._state(db)["rules_error"])
            self.assertEqual(transcripts.sync_items(db, "cli")[0][2], ["rules.json"])
        with patch.object(transcripts, "_now", side_effect=lambda: later() + transcripts.RETRY * 2):
            self.write_open()  # after the pause it tries again
        self.assertEqual([rule["pattern"] for rule in self.rules()["rules"]], ["a.pdf", "b.pdf"])
        with store.connect(self.db) as db:
            self.assertNotIn("rules_error", transcripts._state(db))
            self.assertEqual(transcripts.sync_items(db, "cli"), [])

    def test_two_indexes_with_different_modes_on_one_folder_do_not_pile_up_copies(self):
        self.seed([key(1)])
        other = self.base / "other" / "kag.sqlite3"
        other.parent.mkdir()
        transcribe.override(self.db, "a.pdf", "require")
        transcribe.override(other, "a.pdf", "ignore")
        with patch.object(transcripts, "default_dir", return_value=self.folder):
            for _ in range(3):
                transcribe.override(self.db, "x.pdf", "require")
                transcribe.override(other, "y.pdf", "ignore")
                for index in (self.db, other):
                    with store.connect(index, write=True):
                        pass
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["rules.json"])
        self.assertEqual({rule["pattern"] for rule in self.rules()["rules"]}, {"a.pdf", "x.pdf", "y.pdf"})

    def test_a_newer_rules_file_is_kept_and_reported(self):
        self.seed([key(1)])
        newer = json.dumps({"format": 2, "rules": []})
        self.folder.mkdir(parents=True)
        (self.folder / "rules.json").write_text(newer, encoding="utf-8")
        result = transcribe.override(self.db, "a.pdf", "require")
        self.assertIn("newer version", result["export_warning"])
        self.assertEqual((self.folder / "rules.json").read_text(encoding="utf-8"), newer)
        with patch.object(transcripts, "_save_rules") as saved:
            self.write_open()  # waits before trying again
        saved.assert_not_called()
        with store.connect(self.db) as db:
            _, _, members, _, action = transcripts.sync_items(db, "cli")[0]
        self.assertEqual(members, ["rules.json (newer version)"])
        self.assertIn("Update Research and Learn", action)


class RetryTests(SafetyBase):
    def test_an_identical_submit_or_check_writes_a_file_a_failed_export_missed(self):
        self.seed([key(1), key(2)])
        with patch.object(transcripts, "publish", side_effect=OSError("disk unavailable")):
            first = self.submit([self.entry(1, "first text")])
        self.assertIn("export_warning", first)
        self.assertIsNone(self.on_disk(1))
        with patch.object(transcripts, "catch_up"):  # only the submit itself may repair the file
            again = self.submit([self.entry(1, "first text")])
        self.assertEqual(again, {"submitted": 0, "unchanged": 1})
        self.assertEqual(self.on_disk(1)["text"], "first text")

        self.submit([self.entry(2, "second text")])
        with store.connect(self.db) as db:
            revision = transcribe._current(db, key(2))["id"]
        transcribe.check(self.db, key(2), "checker", revision)
        (self.folder / f"{key(2)}.json").unlink()
        with patch.object(transcripts, "catch_up"):
            repeated = transcribe.check(self.db, key(2), "checker", revision)
        self.assertFalse(repeated["changed"])
        self.assertTrue(self.on_disk(2)["checked"])

    def test_automatic_retry_waits_then_saves_the_queued_transcript(self):
        self.seed([key(1)])
        with patch.object(transcripts, "publish", side_effect=OSError("disk unavailable")):
            self.submit([self.entry(1, "queued text")])
        with patch.object(transcripts, "_export") as exported:
            self.write_open()
        exported.assert_not_called()  # retried too soon
        with patch.object(transcripts, "_now",
                          side_effect=lambda: datetime.now(timezone.utc) + transcripts.RETRY * 2):
            self.write_open()
        self.assertEqual(self.on_disk(1)["text"], "queued text")
        with store.connect(self.db) as db:
            self.assertEqual(transcripts.sync_items(db, "cli"), [])


class ReplaceRetryTests(SafetyBase):
    def replacing(self, failures):
        """os.replace that refuses the transcript file `failures` times, as Windows does while it is read."""
        real, refused = transcripts.os.replace, []

        def replace(source, target):
            if Path(target).name == f"{key(1)}.json" and len(refused) < failures:
                refused.append(target)
                raise PermissionError(5, "Access is denied")
            return real(source, target)
        return replace, refused

    def test_a_briefly_refused_replace_is_retried_and_saved(self):
        # R2-5: another process reading the file makes os.replace fail for a moment on Windows.
        self.seed([key(1)])
        self.submit([self.entry(1, "first text")])
        replace, refused = self.replacing(2)
        with patch.object(transcripts.os, "replace", side_effect=replace), \
                patch.object(transcripts.time, "sleep") as slept:
            result = self.submit([self.entry(1, "second text")], replace=True)
        self.assertNotIn("export_warning", result)
        self.assertEqual(len(refused), 2)
        self.assertEqual([call.args[0] for call in slept.call_args_list], [0.01, 0.02])
        self.assertEqual(self.on_disk(1)["text"], "second text")
        self.assertEqual(list(self.folder.glob(".rl-transcript-*")), [])

    def test_a_permanently_refused_replace_still_warns(self):
        self.seed([key(1)])
        self.submit([self.entry(1, "first text")])
        replace, refused = self.replacing(100)
        with patch.object(transcripts.os, "replace", side_effect=replace), \
                patch.object(transcripts.time, "sleep") as slept:
            result = self.submit([self.entry(1, "second text")], replace=True)
        self.assertIn("Access is denied", result["export_warning"])
        self.assertEqual(len(refused), transcripts.REPLACE_ATTEMPTS)
        self.assertLessEqual(sum(call.args[0] for call in slept.call_args_list), 0.2)
        self.assertEqual(self.on_disk(1)["text"], "first text")
        self.assertEqual(list(self.folder.glob(".rl-transcript-*")), [])


class CommandTests(SafetyBase):
    def test_cli_export_and_import_report_the_new_counts(self):
        parser = argparse.ArgumentParser()
        commands.add_commands(parser.add_subparsers(dest="cmd", required=True))

        def cli(*args):
            return commands.dispatch(parser.parse_args(["kag", "--kag-db", str(self.db), *args]))

        self.seed([key(1)])
        self.submit([self.entry(1, "cli text")])
        out = self.base / "out"
        self.assertEqual(cli("transcripts", "export", "--out", str(out))["exported"], 1)
        imported = cli("transcripts", "import", "--from", str(out))
        self.assertEqual((imported["imported"], imported["unchanged"], imported["saved"]), (0, 1, 0))


if __name__ == "__main__":
    unittest.main()
