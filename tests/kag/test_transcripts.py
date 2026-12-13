import argparse
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.kag import commands, permission, retrieve, store, transcribe, transcripts
from tests.kag.test_ocr import ENGLISH, _ocr_pdf
from tests.kag.test_transcribe import _make_scan


class TranscriptStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "source"
        self.root.mkdir()
        self.db = self.base / "state" / "kag.sqlite3"
        self.batches = self.base / "batches"
        patcher = patch.object(transcribe, "TRANSCRIBE_DIR", self.batches)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.submission = self.base / "submission.json"
        self.parser = argparse.ArgumentParser()
        commands.add_commands(self.parser.add_subparsers(dest="cmd", required=True))

    def cli(self, *args):
        return commands.dispatch(self.parser.parse_args(["kag", "--kag-db", str(self.db), *args]))

    def _prepare_scan(self, name="lesson.pdf", scope_id="first", color="1 0 0"):
        scan = self.root / name
        _make_scan(scan, color=color)
        store.add_source(self.db, self.root, "course", scope_id)
        store.ingest(self.db)
        batch = transcribe.next_batch(self.db)["batch"]
        return scan, batch

    def _submit(self, entries, engine="fixture-vision", **kwargs):
        self.submission.write_text(json.dumps(entries), encoding="utf-8")
        return transcribe.submit(self.db, self.submission, engine, **kwargs)

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_export_after_submit_check_verify_and_idempotent_export(self):
        scan, batch = self._prepare_scan()
        copies = self.base / "copies"
        copies.mkdir()
        shutil.copyfile(scan, copies / "copy.pdf")
        store.add_source(self.db, copies, "project", "second")
        store.ingest(self.db)
        page = batch[0]
        key = page["page_key"]

        self._submit([{"page_key": key, "text": "Fourier integral", "confidence": "high", "blank": False}])
        default_folder = self.db.parent / "transcripts"
        exported_file = default_folder / f"{key}.json"
        self.assertTrue(exported_file.is_file())
        data = json.loads(exported_file.read_text(encoding="utf-8"))
        self.assertEqual(data["format"], 1)
        self.assertEqual(data["page_key"], key)
        self.assertEqual(data["files"], [
            {"scope_id": "first", "relpath": "lesson.pdf", "page": 1},
            {"scope_id": "second", "relpath": "copy.pdf", "page": 1},
        ])
        self.assertEqual(data["engine"], "fixture-vision")
        self.assertEqual(data["prompt_version"], transcribe.PROMPT_VERSION)
        self.assertEqual(data["text"], "Fourier integral")
        self.assertEqual(data["confidence"], "high")
        self.assertIs(data["blank"], False)
        self.assertIs(data["verified"], False)
        self.assertIs(data["checked"], False)
        self.assertTrue(data["submitted"])

        transcribe.check(self.db, key, "reviewer-vision", self.cli("transcribe", "page", key)["revision"])
        data = json.loads(exported_file.read_text(encoding="utf-8"))
        self.assertIs(data["checked"], True)
        self.assertIs(data["verified"], False)

        transcribe.verify(self.db, key)
        data = json.loads(exported_file.read_text(encoding="utf-8"))
        self.assertIs(data["verified"], True)
        self.assertIs(data["checked"], True)

        mtime_before = exported_file.stat().st_mtime_ns
        res = transcripts.export_transcripts(self.db)
        self.assertEqual(res["exported"], 0)
        self.assertEqual(res["unchanged"], 1)
        self.assertEqual(exported_file.stat().st_mtime_ns, mtime_before)

        custom_out = self.base / "backup"
        first_out = transcripts.export_transcripts(self.db, out=custom_out)
        self.assertEqual((first_out["exported"], first_out["unchanged"]), (1, 0))
        custom_file = custom_out / f"{key}.json"
        custom_mtime = custom_file.stat().st_mtime_ns
        second_out = transcripts.export_transcripts(self.db, out=custom_out)
        self.assertEqual((second_out["exported"], second_out["unchanged"]), (0, 1))
        self.assertEqual(custom_file.stat().st_mtime_ns, custom_mtime)

        vault = self.base / "vault"
        (vault / ".obsidian").mkdir(parents=True)
        for bad_out in (self.root / "out", vault / "out"):
            with self.assertRaisesRegex(ValueError, "Transcripts directory"):
                transcripts.export_transcripts(self.db, out=bad_out)

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_export_failure_keeps_db_commit_and_returns_warning(self):
        _, batch = self._prepare_scan()
        key = batch[0]["page_key"]
        blocker = self.db.parent / "transcripts"
        blocker.write_text("not a directory", encoding="utf-8")

        sub = self._submit(
            [{"page_key": key, "text": "Stokes theorem", "confidence": "medium", "blank": False}]
        )
        self.assertEqual(sub["submitted"], 1)
        self.assertIn("export_warning", sub)
        self.assertTrue(store.ask(self.db, "Stokes")["passages"])

        chk = transcribe.check(self.db, key, "checker", self.cli("transcribe", "page", key)["revision"])
        self.assertTrue(chk["changed"])
        self.assertIn("export_warning", chk)
        self.assertEqual(store.ask(self.db, "Stokes")["passages"][0]["transcription"], "machine, checked")

        ver = transcribe.verify(self.db, key)
        self.assertTrue(ver["verified"])
        self.assertIn("export_warning", ver)
        self.assertEqual(store.ask(self.db, "Stokes")["passages"][0]["transcription"], "verified")

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_checked_label_in_ask_and_retrieve_and_resubmission_rules(self):
        _, batch = self._prepare_scan()
        key = batch[0]["page_key"]
        entry = {"page_key": key, "text": "Green function identity", "confidence": "medium", "blank": False}

        self._submit([{**entry, "lease": batch[0]["lease"]}])
        self.assertEqual(store.ask(self.db, "Green")["passages"][0]["transcription"], "machine, unverified")
        self.assertEqual(retrieve.retrieve(self.db, "Green")["passages"][0]["transcription"], "machine, unverified")

        checked_res = transcribe.check(self.db, key, "checker", self.cli("transcribe", "page", key)["revision"])
        self.assertTrue(checked_res["changed"])
        self.assertEqual(store.ask(self.db, "Green")["passages"][0]["transcription"], "machine, checked")
        self.assertEqual(retrieve.retrieve(self.db, "Green")["passages"][0]["transcription"], "machine, checked")

        # Resubmitting same text without --checked keeps checked=1
        self.assertEqual(self._submit([entry]), {"submitted": 0, "unchanged": 1})
        self.assertEqual(store.ask(self.db, "Green")["passages"][0]["transcription"], "machine, checked")

        # Submitting a different entry directly with --checked sets checked=1 immediately
        revised = {"page_key": key, "text": "Green kernel theorem", "confidence": "high", "blank": False}
        self._submit([revised], replace=True, checked=True)
        self.assertEqual(store.ask(self.db, "kernel")["passages"][0]["transcription"], "machine, checked")
        self.assertEqual(retrieve.retrieve(self.db, "kernel")["passages"][0]["transcription"], "machine, checked")

        # Verify, then check must leave verified unchanged and say so
        transcribe.verify(self.db, key)
        already = transcribe.check(self.db, key, "checker", self.cli("transcribe", "page", key)["revision"])
        self.assertFalse(already["changed"])
        self.assertTrue(already["verified"])
        self.assertIn("verified", already["message"].lower())
        self.assertEqual(store.ask(self.db, "kernel")["passages"][0]["transcription"], "verified")

        # Same-text resubmission keeps verified=1 and checked=1
        self.assertEqual(self._submit([revised]), {"submitted": 0, "unchanged": 1})
        self.assertEqual(store.ask(self.db, "kernel")["passages"][0]["transcription"], "verified")

        # Replacing verified with different text is refused even with --replace
        different = {"page_key": key, "text": "Dirac delta identity", "confidence": "high", "blank": False}
        with self.assertRaisesRegex(ValueError, "verified"):
            self._submit([different], replace=False)
        with self.assertRaisesRegex(ValueError, "verified"):
            self._submit([different], replace=True)

        # --replace-verified succeeds and clears verified
        self._submit([different], replace=True, replace_verified=True)
        self.assertEqual(store.ask(self.db, "Dirac")["passages"][0]["transcription"], "machine, unverified")

    def _seed_page(self, key, scope_id="first"):
        """Register one scanned page as ingestion does, without Poppler (merge tests need no image)."""
        source = store.add_source(self.db, self.root, "course", scope_id)["id"]
        with store.connect(self.db, write=True) as db:
            document = db.execute(
                """INSERT INTO document(source, relpath, kind, sha256, mtime, pages, status, extractor, indexed)
                   VALUES (?, 'lesson.pdf', 'pdf', 'fixture', 0, 1, 'needs_transcription', 'fixture', 'now')""",
                (source,)).lastrowid
            db.execute("INSERT INTO page VALUES (?, 1, 0, 1)", (document,))
            db.execute("INSERT INTO transcribe_export VALUES (?, '1')", (key,))
            transcribe.link_pages(db, document, "lesson.pdf", [(1, key)])

    def test_import_validation_merge_rules_and_idempotency(self):
        existing_key = "6" * 64
        self._seed_page(existing_key)
        base_time = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

        # Build a separate import folder with valid and invalid files
        import_dir = self.base / "import_src"
        import_dir.mkdir()

        def write_record(filename, **overrides):
            record = {
                "format": 1,
                "page_key": "1" * 64,
                "files": [],
                "engine": "vision",
                "prompt_version": "1",
                "text": "Valid imported text",
                "confidence": "high",
                "blank": False,
                "verified": False,
                "checked": False,
                "submitted": base_time.isoformat(),
            }
            record.update(overrides)
            (import_dir / filename).write_text(json.dumps(record), encoding="utf-8")

        # Populate index with existing_key first
        self._submit([{"page_key": existing_key, "text": "Original scan text", "confidence": "medium", "blank": False}])

        # 1. Valid new key with checked=True
        new_key = "2" * 64
        write_record(f"{new_key}.json", page_key=new_key, text="Brand new page", checked=True)

        # 2. Same text for existing_key raising checked=True & verified=True
        write_record(f"{existing_key}.json", page_key=existing_key, text="Original scan text",
                     confidence="medium", verified=True, checked=True)

        # 3. Different text cases via separate keys
        key_idx_verified = "3" * 64
        key_file_verified = "4" * 64
        key_newer = "5" * 64
        with store.connect(self.db, write=True) as db:
            for k, txt, ver, chk, ts in [
                (key_idx_verified, "Index verified text", 1, 0, base_time.isoformat()),
                (key_file_verified, "Index unverified text", 0, 0, (base_time + timedelta(hours=2)).isoformat()),
                (key_newer, "Older index text", 0, 0, base_time.isoformat()),
            ]:
                cur = db.execute(
                    """INSERT INTO transcript(page_key, engine, prompt_version, text, confidence, blank,
                                              verified, checked, submitted)
                       VALUES (?, 'e', '1', ?, 'medium', 0, ?, ?, ?)""",
                    (k, txt, ver, chk, ts),
                )
                db.execute("INSERT INTO transcript_current VALUES (?, ?)", (k, cur.lastrowid))

        # Index verified beats newer unverified file
        write_record(f"{key_idx_verified}.json", page_key=key_idx_verified, text="Newer unverified file",
                     verified=False, submitted=(base_time + timedelta(hours=5)).isoformat())
        # Verified file beats newer unverified index
        write_record(f"{key_file_verified}.json", page_key=key_file_verified, text="Older verified file",
                     verified=True, submitted=base_time.isoformat())
        # Newer unverified file beats older unverified index
        write_record(f"{key_newer}.json", page_key=key_newer, text="Newer unverified file wins",
                     verified=False, checked=True, submitted=(base_time + timedelta(hours=1)).isoformat())

        # Invalid files (should all be skipped and reported without stopping import)
        (import_dir / "bad_json.json").write_text("{not valid", encoding="utf-8")
        (import_dir / "not_dict.json").write_text("[]", encoding="utf-8")
        write_record("bad_format.json", format=99)
        write_record("bad_key.json", page_key="xyz")
        write_record("empty_nonblank.json", text="   ", blank=False)
        write_record("nonempty_blank.json", text="oops", blank=True)
        write_record("bad_conf.json", confidence="certain")
        write_record("too_big.json", text="x" * (transcribe.MAX_TEXT_BYTES + 1))
        write_record("bad_time.json", submitted="not-a-timestamp")
        write_record("bad_flag.json", verified="yes")
        try:
            (import_dir / "link.json").symlink_to(import_dir / f"{new_key}.json")
            expected_errors = 11
        except OSError:
            expected_errors = 10

        result = transcripts.import_transcripts(self.db, from_dir=import_dir)
        self.assertEqual(result["skipped"], expected_errors)
        self.assertEqual(len(result["errors"]), expected_errors)
        self.assertEqual(result["imported"], 3)   # new_key, key_file_verified, key_newer
        self.assertEqual(result["updated"], 1)    # existing_key flags raised
        self.assertEqual(result["unchanged"], 1)  # key_idx_verified kept

        # Verify flags never lower when importing same text with verified=False, checked=False
        write_record(f"{existing_key}.json", page_key=existing_key, text="Original scan text",
                     confidence="medium", verified=False, checked=False)
        res2 = transcripts.import_transcripts(self.db, from_dir=import_dir)
        self.assertEqual((res2["imported"], res2["updated"], res2["unchanged"]), (0, 0, 5))

        with store.connect(self.db) as db:
            self.assertEqual(transcribe._current(db, existing_key)["verified"], 1)
            self.assertEqual(transcribe._current(db, existing_key)["checked"], 1)
            self.assertEqual(transcribe._current(db, key_idx_verified)["text"], "Index verified text")
            self.assertEqual(transcribe._current(db, key_file_verified)["text"], "Older verified file")
            self.assertEqual(transcribe._current(db, key_newer)["text"], "Newer unverified file wins")
            self.assertEqual(transcribe._current(db, new_key)["checked"], 1)
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM transcribe_export WHERE page_key = ?", (new_key,)).fetchone()
            )
            snapshot = db.execute("SELECT id, page_key, text, verified, checked FROM transcript ORDER BY id").fetchall()

        # Idempotent on repeated import
        res3 = transcripts.import_transcripts(self.db, from_dir=import_dir)
        self.assertEqual((res3["imported"], res3["updated"], res3["unchanged"]), (0, 0, 5))
        with store.connect(self.db) as db:
            self.assertEqual(
                db.execute("SELECT id, page_key, text, verified, checked FROM transcript ORDER BY id").fetchall(),
                snapshot,
            )

        # verify imported transcribe_export allows submit --replace on existing_key
        # (first clear verified using --replace-verified, or test on key_newer)
        self._submit(
            [{"page_key": existing_key, "text": "Post-import revision", "confidence": "low", "blank": False}],
            replace=True, replace_verified=True,
        )
        self.assertEqual(store.ask(self.db, "revision")["passages"][0]["transcription"], "machine, unverified")

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_rebuild_deleted_index_auto_imports_transcripts(self):
        _, batch = self._prepare_scan()
        key = batch[0]["page_key"]
        self._submit(
            [{"page_key": key, "text": "Hamiltonian mechanics derivation", "confidence": "high", "blank": False}],
            checked=True,
        )
        self.assertEqual(store.ask(self.db, "Hamiltonian")["passages"][0]["transcription"], "machine, checked")

        # Delete the index file, keeping the transcripts/ folder next to it
        self.db.unlink()
        self.assertTrue((self.db.parent / "transcripts" / f"{key}.json").is_file())

        # Rebuild from scratch with add_source + ingest
        store.add_source(self.db, self.root, "course", "first")
        ingest_result = store.ingest(self.db)
        self.assertEqual(ingest_result["needs_transcription"], 0)

        self.assertEqual(transcribe.status(self.db)["pending"], 0)
        self.assertEqual(transcribe.status(self.db)["done"], 1)
        asked = store.ask(self.db, "Hamiltonian")["passages"][0]
        got = retrieve.retrieve(self.db, "Hamiltonian")["passages"][0]
        self.assertEqual(asked["transcription"], "machine, checked")
        self.assertEqual(got["transcription"], "machine, checked")
        self.assertEqual(transcribe.next_batch(self.db)["batch"], [])

        # On a populated index, subsequent write opens do not re-run _import_dir
        with patch.object(transcripts, "_import_dir", side_effect=AssertionError("should not import")) as mocked:
            store.ingest(self.db)
        mocked.assert_not_called()

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_upgrade_from_1_4_2_index_and_readonly_unupgraded(self):
        _, batch = self._prepare_scan()
        key = batch[0]["page_key"]
        self._submit([{"page_key": key, "text": "Lagrange equations", "confidence": "medium", "blank": False}])
        (self.db.parent / "transcripts" / f"{key}.json").unlink()

        # Downgrade index to 1.4.2 schema (no checked column, no 1.5.0 tables)
        with closing(sqlite3.connect(self.db)) as raw, raw:
            raw.execute("DROP TABLE transcribe_claim")
            raw.execute("DROP TABLE transcribe_permission")
            raw.execute("ALTER TABLE transcript DROP COLUMN checked")

        # Read-only readers work on un-upgraded 1.4.2 index
        self.assertEqual(store.ask(self.db, "Lagrange")["passages"][0]["transcription"], "machine, unverified")
        self.assertEqual(retrieve.retrieve(self.db, "Lagrange")["passages"][0]["transcription"], "machine, unverified")
        exported = transcripts.export_transcripts(self.db)
        self.assertEqual(exported["exported"], 1)
        exported_data = json.loads((self.db.parent / "transcripts" / f"{key}.json").read_text(encoding="utf-8"))
        self.assertIs(exported_data["checked"], False)

        # Write open upgrades cleanly and supports check
        with store.connect(self.db) as db:
            revision = transcribe._current(db, key)["id"]
        transcribe.check(self.db, key, "upgrade-checker", revision)
        self.assertEqual(store.ask(self.db, "Lagrange")["passages"][0]["transcription"], "machine, checked")
        with closing(sqlite3.connect(self.db)) as raw:
            cols = {row[1] for row in raw.execute("PRAGMA table_info(transcript)")}
            self.assertIn("checked", cols)

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_cli_dispatch(self):
        scan = self.root / "notes.pdf"
        _make_scan(scan)
        self.cli("sources", "add", str(self.root), "--scope", "course", "--id", "c1")
        self.cli("ingest")
        batch = self.cli("transcribe", "next")["batch"]
        key = batch[0]["page_key"]

        self.submission.write_text(json.dumps([
            {"page_key": key, "lease": batch[0]["lease"], "text": "CLI checked text", "confidence": "high", "blank": False}
        ]), encoding="utf-8")
        res = self.cli("transcribe", "submit", str(self.submission), "--engine", "cli-vision", "--checked")
        self.assertEqual(res, {"submitted": 1, "unchanged": 0})
        self.assertEqual(self.cli("ask", "CLI")["passages"][0]["transcription"], "machine, checked")

        self.cli("transcribe", "verify", key)
        self.submission.write_text(json.dumps([
            {"page_key": key, "text": "CLI replaced verified", "confidence": "low", "blank": False}
        ]), encoding="utf-8")
        self.cli("transcribe", "submit", str(self.submission), "--engine", "cli-vision", "--replace-verified")
        self.assertEqual(self.cli("ask", "replaced")["passages"][0]["transcription"], "machine, unverified")

        chk = self.cli("transcribe", "check", key, "--engine", "cli-checker",
                       "--revision", str(self.cli("transcribe", "page", key)["revision"]))
        self.assertTrue(chk["changed"])
        self.assertEqual(self.cli("ask", "replaced")["passages"][0]["transcription"], "machine, checked")

        out_dir = self.base / "cli_out"
        exp = self.cli("transcripts", "export", "--out", str(out_dir))
        self.assertEqual(exp["exported"], 1)

        self.db.unlink()
        imp = self.cli("transcripts", "import", "--from", str(out_dir))
        self.assertEqual(imp["imported"], 1)
        with store.connect(self.db) as db:
            self.assertEqual(transcribe._current(db, key)["checked"], 1)

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_rebuild_preserves_require_and_ignore_rules(self):
        text_pdf = self.root / "printed.pdf"
        scan_pdf = self.root / "scanned.pdf"
        _ocr_pdf(text_pdf, ENGLISH, image=False)
        _make_scan(scan_pdf)
        store.add_source(self.db, self.root, "course", "rules_course")
        store.ingest(self.db)

        self.assertTrue(store.ask(self.db, "population")["passages"])
        self.assertEqual(transcribe.status(self.db)["pending"], 1)

        transcribe.override(self.db, "printed.pdf", "require")
        transcribe.override(self.db, "scanned.pdf", "ignore")
        permission.configure(self.db, "auto", None, kind="course")
        permission.configure(self.db, "rules_course", "never")

        rules_path = self.db.parent / "transcripts" / "rules.json"
        self.assertTrue(rules_path.is_file())
        self.assertEqual(json.loads(rules_path.read_text(encoding="utf-8")), {
            "format": 1,
            "rules": [
                {"pattern": "printed.pdf", "mode": "require"},
                {"pattern": "scanned.pdf", "mode": "ignore"},
            ],
            "permissions": [
                {"scope_kind": "course", "scope_id": "*", "mode": "auto"},
                {"scope_kind": "course", "scope_id": "rules_course", "mode": "never"},
            ],
        })

        batch = transcribe.next_batch(self.db)["batch"]
        self.assertEqual([page["locator"] for page in batch], ["printed.pdf#page=1"])
        self._submit(
            [{"page_key": batch[0]["page_key"], "text": "Maxwell distribution notes",
              "confidence": "high", "blank": False}],
            checked=True,
        )
        self.assertEqual(store.ask(self.db, "population")["passages"], [])
        self.assertEqual(store.ask(self.db, "Maxwell")["passages"][0]["transcription"], "machine, checked")
        self.assertEqual(transcribe.status(self.db)["pending"], 0)

        # Delete the index file, re-add the source, and ingest
        self.db.unlink()
        store.add_source(self.db, self.root, "course", "rules_course")
        ingest_result = store.ingest(self.db)
        self.assertEqual(ingest_result["needs_transcription"], 0)

        with store.connect(self.db) as db:
            restored = [(row["pattern"], row["mode"])
                        for row in db.execute("SELECT pattern, mode FROM transcribe_override ORDER BY id")]
            perms = [(row["scope_kind"], row["scope_id"], row["mode"])
                     for row in db.execute("SELECT scope_kind, scope_id, mode FROM transcribe_permission ORDER BY scope_kind, scope_id")]
            self.assertEqual(permission.mode(db, "course", "rules_course"), "never")
            self.assertEqual(permission.mode(db, "course", "other_course"), "auto")
        self.assertEqual(restored, [("printed.pdf", "require"), ("scanned.pdf", "ignore")])
        self.assertEqual(perms, [("course", "*", "auto"), ("course", "rules_course", "never")])
        self.assertEqual(store.ask(self.db, "population")["passages"], [])
        self.assertEqual(store.ask(self.db, "Maxwell")["passages"][0]["transcription"], "machine, checked")
        self.assertEqual(transcribe.status(self.db)["pending"], 0)
        self.assertEqual(transcribe.next_batch(self.db)["batch"], [])

    def test_rules_export_import_merge_and_validation(self):
        store.add_source(self.db, self.root, "course", "c1")
        transcribe.override(self.db, "*.pdf", "require")
        transcribe.override(self.db, "handouts/*.pdf", "ignore")
        permission.configure(self.db, "auto", None, kind="course")
        permission.configure(self.db, "c1", "never")

        out_dir = self.base / "exported"
        transcripts.export_transcripts(self.db, out=out_dir)
        rules_file = out_dir / "rules.json"
        self.assertTrue(rules_file.is_file())
        mtime_before = rules_file.stat().st_mtime_ns
        transcripts.export_transcripts(self.db, out=out_dir)
        self.assertEqual(rules_file.stat().st_mtime_ns, mtime_before)

        # Merge into a DB that already has conflicting rule & permission rows plus extra rows
        other_db = self.base / "other" / "kag.sqlite3"
        store.add_source(other_db, self.root, "course", "c1")
        transcribe.override(other_db, "*.pdf", "ignore")
        transcribe.override(other_db, "extra/*.pdf", "require")
        permission.configure(other_db, "c1", "ask")
        permission.configure(other_db, "never", None, kind="project")

        res = transcripts.import_transcripts(other_db, from_dir=out_dir)
        self.assertEqual(res["rules_imported"], 1)
        self.assertEqual(res["rules_unchanged"], 1)
        self.assertEqual(res["permissions_imported"], 1)
        self.assertEqual(res["permissions_unchanged"], 1)
        with store.connect(other_db) as db:
            rows = [(row["pattern"], row["mode"])
                    for row in db.execute("SELECT pattern, mode FROM transcribe_override ORDER BY id")]
            perms = [(row["scope_kind"], row["scope_id"], row["mode"])
                     for row in db.execute("SELECT scope_kind, scope_id, mode FROM transcribe_permission ORDER BY scope_kind, scope_id")]
        # Existing rows keep their modes and are never deleted; missing rows are added
        self.assertEqual(rows, [("*.pdf", "ignore"), ("extra/*.pdf", "require"), ("handouts/*.pdf", "ignore")])
        self.assertEqual(perms, [("course", "*", "auto"), ("course", "c1", "ask"), ("project", "*", "never")])

        # Bad rules.json (including invalid permissions) is reported, atomic (no partial permission insert),
        # not fatal, and valid transcripts still import
        bad_dir = self.base / "bad_rules"
        bad_dir.mkdir()
        valid_key = "7" * 64
        (bad_dir / f"{valid_key}.json").write_text(json.dumps({
            "format": 1,
            "page_key": valid_key,
            "files": [],
            "engine": "vision",
            "prompt_version": "1",
            "text": "Still imported despite bad rules",
            "confidence": "high",
            "blank": False,
            "verified": False,
            "checked": True,
            "submitted": datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).isoformat(),
        }), encoding="utf-8")
        for payload in (
            "{bad json",
            json.dumps({"format": 2, "rules": []}),
            json.dumps({"format": 1, "rules": "not-a-list"}),
            json.dumps({"format": 1, "rules": [{"pattern": "a.pdf", "mode": "auto"}]}),
            json.dumps({"format": 1, "rules": [{"pattern": "", "mode": "require"}]}),
            json.dumps({
                "format": 1,
                "rules": [],
                "permissions": [
                    {"scope_kind": "knowledge", "scope_id": "*", "mode": "auto"},
                    {"scope_kind": "invalid", "scope_id": "x", "mode": "never"},
                ],
            }),
            json.dumps({"format": 1, "rules": [{"pattern": "a.pdf", "mode": "require"}]}) + " " * (transcripts.MAX_RULES_BYTES + 1),
        ):
            (bad_dir / "rules.json").write_text(payload, encoding="utf-8")
            bad_res = transcripts.import_transcripts(other_db, from_dir=bad_dir)
            self.assertEqual(bad_res["skipped"], 1)
            self.assertEqual(bad_res["errors"][0]["file"], "rules.json")
        with store.connect(other_db) as db:
            self.assertEqual(transcribe._current(db, valid_key)["text"], "Still imported despite bad rules")
            # Partial permission ("knowledge", "*") from invalid rules.json must NOT have been applied
            self.assertIsNone(
                db.execute("SELECT 1 FROM transcribe_permission WHERE scope_kind = 'knowledge'").fetchone()
            )

    def test_override_and_permission_export_failure_keeps_db_and_returns_warning(self):
        store.add_source(self.db, self.root, "course", "c1")
        blocker = self.db.parent / "transcripts"
        blocker.write_text("blocker", encoding="utf-8")
        res = transcribe.override(self.db, "*.pdf", "ignore")
        self.assertIn("export_warning", res)
        perm_res = permission.configure(self.db, "c1", "never")
        self.assertIn("export_warning", perm_res)
        with store.connect(self.db) as db:
            rows = [(row["pattern"], row["mode"])
                    for row in db.execute("SELECT pattern, mode FROM transcribe_override")]
            perms = [(row["scope_kind"], row["scope_id"], row["mode"])
                     for row in db.execute("SELECT scope_kind, scope_id, mode FROM transcribe_permission")]
        self.assertEqual(rows, [("*.pdf", "ignore")])
        self.assertEqual(perms, [("course", "c1", "never")])
