"""Sync follows what a user does to folders and notes, without a model and without touching their files."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.kag import extract, retrieve, store, sync, transcribe  # noqa: E402
from runtime.knowledge import store as profile_store  # noqa: E402


def patch_scandir(folder):
    scandir = os.scandir

    def read(path):
        if Path(path) == folder:
            raise PermissionError(str(path))
        return scandir(path)

    return patch.object(os, "scandir", side_effect=read)


class SyncCase(unittest.TestCase):
    """A course folder with originals, a vault with notes, and one index."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.kag = self.base / "state" / "kag.sqlite3"
        self.course = self.base / "desk" / "PHYS101"
        for number in range(12):
            self.write(self.course / f"week{number:02}.md", f"Lecture {number} about momentum and energy.")
        self.vault = self.base / "Vault"
        (self.vault / ".obsidian").mkdir(parents=True)
        self.write(self.vault / "Home.md", "[[PHYS101 Physics]]")
        self.note = self.vault / "01 Projects" / "PHYS101 Physics"
        self.write(self.note / "PHYS101 Physics.md", "Main note. See [[week one]].")
        self.write(self.note / "Lectures" / "week one.md", "My own words about inertia.")
        self.source = store.add_source(self.kag, self.course, "course", "phys101")["id"]
        store.add_source(self.kag, self.note, "course", "phys101")

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_sync(self, **options):
        return sync.sync(self.kag, **options)

    def found(self, query):
        return [passage["source"] for passage in store.ask(self.kag, query)["passages"]]

    def item(self, report, kind):
        return next((item for item in report.get("attention", []) if item["kind"] == kind), None)

    def tree(self):
        return {path.relative_to(self.base).as_posix(): path.read_bytes()
                for folder in (self.vault, self.base / "desk") if folder.exists()
                for path in folder.rglob("*") if path.is_file()}


class SyncTests(SyncCase):
    def test_second_run_is_one_short_clean_report(self):
        self.assertEqual(self.run_sync()["status"], "changed")
        before = self.tree()
        report = self.run_sync()
        self.assertEqual(report["status"], "clean")
        self.assertLess(len(json.dumps(report)), 300)
        self.assertEqual(self.tree(), before)

    def test_renamed_folder_is_followed_and_keeps_its_index(self):
        self.run_sync()
        place = self.base / "desk" / "Archive 2026" / "Physics"
        place.parent.mkdir()
        self.course.rename(place)
        report = self.run_sync()
        self.assertEqual(report["status"], "changed")
        self.assertEqual(report["followed_moves"], [f"{self.course} -> {place}"])
        self.assertNotIn("changes", report)
        self.assertEqual(set(self.found("momentum")), {str(place)})

    def test_a_new_folder_that_reuses_the_number_of_a_deleted_one_is_not_followed(self):
        self.run_sync()
        self.course.rename(self.base / "desk" / ".displaced")
        other = self.base / "desk" / "Holiday"
        self.write(other / "week00.md", "socks")
        self.write(other / "week01.md", "sandals")
        with closing(sqlite3.connect(self.kag)) as db, db:
            db.execute("UPDATE source SET identity = ? WHERE id = ?", (store.folder_identity(other), self.source))
        report = self.run_sync()
        self.assertNotIn("followed_moves", report)
        self.assertIsNotNone(self.item(report, "folder_missing"))
        self.assertTrue(self.found("momentum"))
        self.assertFalse(self.found("socks"))
        with self.assertRaisesRegex(ValueError, "Only 0%"):
            store.relocate_source(self.kag, str(self.source), other)

    def test_missing_folder_keeps_its_index_until_the_user_decides(self):
        self.run_sync()
        shutil.rmtree(self.course)
        for _ in range(2):
            report = self.run_sync()
            self.assertIn("phys101", self.item(report, "folder_missing")["detail"])
            self.assertTrue(self.found("momentum"))
        self.assertEqual(store.ingest(self.kag)["removed"], 0)
        store.remove_source(self.kag, str(self.source))
        self.assertIsNone(self.item(self.run_sync(), "folder_missing"))
        self.assertFalse(self.found("momentum"))

    def test_an_absent_drive_keeps_its_rows_without_searching_for_moves(self):
        self.run_sync()
        self.course.rename(self.base / "desk" / ".offline")
        exists = Path.exists
        with patch.object(Path, "exists", lambda path: path != Path(self.course.anchor) and exists(path)), patch.object(
                sync, "_folders", side_effect=AssertionError("Do not search for an offline source")):
            self.assertIsNotNone(self.item(self.run_sync(), "folder_missing"))
        self.assertTrue(self.found("momentum"))

    def test_a_copy_is_only_suggested_and_relocate_checks_the_content(self):
        self.run_sync()
        copy = self.base / "desk" / "Copy"
        shutil.copytree(self.course, copy)
        self.course.rename(self.base / "desk" / ".original")
        with patch.object(store, "folder_identity", side_effect=lambda path: str(path) if Path(path).is_dir() else None):
            report = self.run_sync()
        self.assertIn(str(copy), self.item(report, "folder_missing")["detail"])
        wrong = self.base / "desk" / "Other"
        self.write(wrong / "x.md", "unrelated")
        with self.assertRaisesRegex(ValueError, "Only 0%"):
            store.relocate_source(self.kag, str(self.source), wrong)
        store.relocate_source(self.kag, str(self.source), copy)
        self.assertIsNone(self.item(self.run_sync(), "folder_missing"))
        self.assertEqual(set(self.found("momentum")), {str(copy)})

    def test_ordinary_edits_moves_and_deletions_are_applied(self):
        self.run_sync()
        (self.course / "week01.md").unlink()
        self.write(self.course / "week02.md", "Lecture 2 now covers torque instead.")
        (self.course / "old").mkdir()
        (self.course / "week03.md").rename(self.course / "old" / "week three.md")
        self.write(self.course / "week12.md", "A new lecture about waves.")
        changes = self.run_sync()["changes"]["phys101"]
        self.assertEqual(changes, {"new": ["week12.md"], "changed": ["week02.md"], "removed": ["week01.md"],
                                   "moved": ["week03.md -> old/week three.md"]})
        self.assertTrue(self.found("torque"))
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_mass_deletion_is_informational_and_only_changes_search(self):
        self.run_sync()
        for number in range(11):
            (self.course / f"week{number:02}.md").unlink()
        report = self.run_sync()
        self.assertEqual(report["status"], "changed")
        changes = report["changes"]["phys101"]
        self.assertIn("11 of 12 files", changes["many_files_gone"][0])
        self.assertEqual(changes["removed"][-1], "and 6 more")
        self.assertEqual(len(store.ask(self.kag, "momentum", limit=20)["passages"]), 1)
        self.assertEqual(len(retrieve.retrieve(self.kag, "momentum")["passages"]), 1)
        self.assertEqual(sum(store.status(self.kag)["documents"].values()), 3)
        with store.connect(self.kag) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM document WHERE missing_since IS NOT NULL").fetchone()[0], 11)
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_transcripts_survive_moving_and_reattaching_a_folder(self):
        self.run_sync()
        key = "a" * 64

        def attach(source):
            with store.connect(self.kag, write=True) as db:
                document = db.execute("SELECT id FROM document WHERE source = ? AND relpath = 'week00.md'",
                                      (source,)).fetchone()[0]
                db.execute("INSERT OR IGNORE INTO page VALUES (?, 1, 0, 1)", (document,))
                db.execute("UPDATE page SET needs_transcription = 1 WHERE document = ?", (document,))
                transcribe.link_pages(db, document, "week00.md", [(1, key)])

        attach(self.source)
        submission = self.write(self.base / "t.json", json.dumps(
            [{"page_key": key, "text": "handwritten gyroscope", "confidence": "high", "blank": False}]))
        with store.connect(self.kag, write=True) as db:
            db.execute("INSERT OR IGNORE INTO transcribe_export VALUES (?, 'test')", (key,))
        transcribe.submit(self.kag, submission, "test")
        place = self.base / "desk" / "Moved"
        self.course.rename(place)
        self.run_sync()
        self.assertEqual(self.found("gyroscope"), [str(place)])
        store.remove_source(self.kag, str(self.source))
        self.assertFalse(self.found("gyroscope"))
        source = store.add_source(self.kag, place, "course", "phys101")["id"]
        store.ingest(self.kag)
        attach(source)  # a PDF does this from its content hash
        self.assertEqual(self.found("gyroscope"), [str(place)])

    def test_vault_changes_made_by_hand_are_noticed(self):
        self.run_sync()
        self.write(self.vault / "quick idea.md", "kept in the root")
        self.write(self.vault / "FineNotes inbox" / "Page.notebook.md", "ink")
        self.write(self.vault / "00 Inbox" / "new.md", "from Ctrl+N")
        self.write(self.vault / "FineNotes inbox" / "Pages" / "x" / "p1.tablet.md", "sidecar")
        self.write(self.vault / "01 Projects" / "CHEM101 Chemistry" / "CHEM101 Chemistry.md", "new course")
        self.write(self.vault / "04 Decisions" / "DEC-001.md", "decision")
        self.write(self.note / "Lectures" / "week one.sync-conflict-20261207-101010-ABC.md", "other device")
        (self.note / "Lectures" / "week one.md").rename(self.note / "Lectures" / "inertia.md")
        report = self.run_sync()
        self.assertEqual(self.item(report, "unfiled_notes")["names"],
                         ["00 Inbox/new.md", "FineNotes inbox/Page.notebook.md", "quick idea.md"])
        self.assertEqual(self.item(report, "vault_folder_not_attached")["names"], ["CHEM101 Chemistry"])
        self.assertEqual(self.item(report, "vault_areas_not_indexed")["names"], ["04 Decisions"])
        self.assertEqual(len(self.item(report, "sync_conflicts")["names"]), 1)
        self.assertEqual(self.item(report, "broken_links")["names"],
                         ["01 Projects/PHYS101 Physics/PHYS101 Physics.md -> week one"])

    def test_links_in_code_aliases_headings_and_attachments_are_understood(self):
        self.write(self.note / "Sources" / "sheet.pdf", "%PDF")
        self.write(self.note / "PHYS101 Physics.md",
                   "[[week one#Part|w1]] [[Lectures/week one]] ![[sheet.pdf#page=2]] [[#Here]] `[[not a link]]`\n"
                   "| [[week one\\|cell]] |\n```\n[[nor this]]\n```\n%% [[hidden]] %%\n[[WEEK ONE.md]]\n")
        self.assertIsNone(self.item(self.run_sync(), "broken_links"))

    def test_every_course_needs_an_original_folder_and_a_vault_folder(self):
        store.remove_source(self.kag, str(self.source))
        self.write(self.base / "desk" / "App" / "readme.md", "software")
        store.add_source(self.kag, self.base / "desk" / "App", "project", "app")
        report = self.run_sync()
        self.assertEqual(self.item(report, "no_original_folder")["names"], ["phys101"])
        self.assertEqual(self.item(report, "no_vault_folder")["names"], ["app"])

    def test_accepted_items_stay_quiet_until_something_new_joins(self):
        self.write(self.vault / "00 Inbox" / "idea.md", "kept here on purpose")
        item = self.item(self.run_sync(), "unfiled_notes")
        self.assertEqual(self.run_sync(accept=[item["id"]])["status"], "clean")
        self.assertEqual(self.run_sync()["status"], "clean")
        self.write(self.vault / "00 Inbox" / "second.md", "new")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"], ["00 Inbox/second.md"])
        with self.assertRaisesRegex(ValueError, "No open item"):
            self.run_sync(accept=["ffffffff"])

    def test_open_items_are_described_once_and_then_only_counted(self):
        self.write(self.vault / "00 Inbox" / "idea.md", "loose")
        self.assertEqual(self.run_sync(dry_run=True)["attention"][0]["names"], ["00 Inbox/idea.md"])
        self.assertEqual(self.run_sync()["attention"][0]["names"], ["00 Inbox/idea.md"])
        report = self.run_sync()
        self.assertEqual((report["status"], report["still_open"]), ("clean", {"unfiled_notes": 1}))
        self.assertNotIn("attention", report)
        self.assertEqual(self.item(self.run_sync(everything=True), "unfiled_notes")["names"], ["00 Inbox/idea.md"])
        (self.vault / "00 Inbox" / "idea.md").unlink()
        self.assertNotIn("still_open", self.run_sync())
        self.write(self.vault / "00 Inbox" / "idea.md", "it is back")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"], ["00 Inbox/idea.md"])

    def test_lock_and_partial_files_are_ignored(self):
        self.run_sync()
        self.write(self.course / "~$plan.docx", "lock")
        self.write(self.course / ".syncthing.week.md.tmp", "partial")
        self.write(self.course / "~syncthing~week.md", "partial")
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_dry_run_changes_nothing_and_first_use_explains_itself(self):
        report = self.run_sync(dry_run=True)
        self.assertTrue(report["dry_run"])
        with closing(sqlite3.connect(self.kag)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM document").fetchone()[0], 0)
        self.assertEqual(sync.sync(self.base / "none.sqlite3")["status"], "not_set_up")

    def test_command_line(self):
        run = subprocess.run([sys.executable, str(ROOT / "scripts" / "workspace.py"), "sync", "--kag-db", str(self.kag),
                              "--profile", str(self.base / "absent.sqlite3")], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["vault"], str(self.vault))


class SafetyCase(SyncCase):
    def passages(self, query="momentum", scope=None):
        return store.ask(self.kag, query, scope_id=scope, limit=100)["passages"]

    def rows(self, source=None):
        with store.connect(self.kag) as db:
            return sorted(row[0] for row in db.execute("SELECT relpath FROM document WHERE source = ?",
                                                       (source or self.source,)))

    def course_of(self, name, text, files=3):
        folder = self.base / "desk" / name
        for number in range(files):
            self.write(folder / f"week{number:02}.md", f"{text} {number}")
        return folder, store.add_source(self.kag, folder, "course", name.lower())["id"]

    def wipe(self, folder):
        for file in folder.glob("*.md"):
            file.unlink()


class FollowedMoveTests(SafetyCase):  # B1
    def test_a_reorganised_folder_is_followed_by_its_identity(self):
        for number in range(12, 40):
            self.write(self.course / f"week{number:02}.md", f"Lecture {number} about momentum.")
        other, _ = self.course_of("CHEM", "titration")
        self.run_sync()
        place = self.base / "desk" / "Physics"
        self.course.rename(place)
        (place / "done").mkdir()
        for number in range(12, 40):
            (place / f"week{number:02}.md").rename(place / "done" / f"week{number:02}.md")
        self.write(other / "week09.md", "A new note about enthalpy.")
        report = self.run_sync()
        self.assertEqual(report["followed_moves"], [f"{self.course} -> {place}"])
        self.assertTrue(self.passages("enthalpy"))
        self.assertEqual(len(self.rows()), 40)
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_relocation_without_any_known_files_requires_force(self):
        self.run_sync()
        place = self.base / "desk" / "Physics"
        self.course.rename(place)
        for file in place.glob("*.md"):
            file.rename(file.with_name(f"renamed-{file.name}"))
        self.assertIsNotNone(self.item(self.run_sync(), "folder_missing"))
        wrong = self.base / "desk" / "Other"
        self.write(wrong / "x.md", "unrelated")
        with self.assertRaisesRegex(ValueError, "kag sources relocate .* --force"):
            store.relocate_source(self.kag, str(self.source), wrong)
        with self.assertRaisesRegex(ValueError, "kag sources relocate .* --force"):
            store.relocate_source(self.kag, str(self.source), place)
        store.relocate_source(self.kag, str(self.source), place, force=True)
        self.run_sync()
        self.assertEqual(len(self.passages()), 12)
        self.assertTrue(all(path.startswith("renamed-") for path in self.rows()))

    def test_one_failing_source_never_stops_the_others(self):
        other, other_id = self.course_of("CHEM", "titration")
        self.run_sync()
        self.write(self.course / "week12.md", "A new lecture about waves.")
        self.write(other / "week09.md", "A new note about enthalpy.")
        original = store._index_file

        def explode(db, source_id, *args, **kwargs):
            if source_id == self.source:
                raise RuntimeError("boom")
            return original(db, source_id, *args, **kwargs)

        with patch.object(store, "_index_file", side_effect=explode):
            report = self.run_sync()
        item = self.item(report, "source_failed")
        self.assertIn("boom", item["detail"])
        self.assertTrue(self.passages("enthalpy"))
        self.assertEqual(len(self.rows()), 12)
        self.assertEqual(self.run_sync()["changes"]["phys101"], {"new": ["week12.md"]})

    def test_a_failing_move_is_an_item_and_the_rest_is_synced(self):
        other, _ = self.course_of("CHEM", "titration")
        self.run_sync()
        self.course.rename(self.base / "desk" / "Physics")
        self.write(other / "week09.md", "A new note about enthalpy.")
        with patch.object(store, "_point", side_effect=ValueError("no entry")):
            report = self.run_sync()
        self.assertIn("no entry", self.item(report, "source_failed")["detail"])
        self.assertNotIn("followed_moves", report)
        self.assertTrue(self.passages("enthalpy"))
        self.assertEqual(len(self.rows()), 12)

    def test_following_a_move_that_another_run_already_followed_is_harmless(self):
        self.run_sync()
        place = self.base / "desk" / "Physics"
        self.course.rename(place)
        planned = Barrier(2)
        original = store.relocate_sources

        def simultaneous(*args):
            planned.wait(timeout=10)
            return original(*args)

        with patch.object(store, "relocate_sources", side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            reports = list(pool.map(lambda _: self.run_sync(), range(2)))
        self.assertTrue(all(self.item(report, "source_failed") is None for report in reports))
        self.assertEqual({passage["source"] for passage in self.passages()}, {str(place)})
        self.assertEqual(len(self.rows()), 12)


class MissingDocumentTests(SafetyCase):
    def missing(self, source=None):
        with store.connect(self.kag) as db:
            return {row["id"]: (store._original_path(row), row["sha256"], row["missing_since"])
                    for row in db.execute("SELECT * FROM document WHERE source = ? AND missing_since IS NOT NULL",
                                          (source or self.source,))}

    def test_new_files_never_discard_missing_documents(self):
        for size, additions in ((5, 1), (12, 36)):
            with self.subTest(size=size):
                folder, source = self.course_of(f"Small{size}", "entropy", files=size)
                self.run_sync()
                self.wipe(folder)
                report = self.run_sync()
                self.assertIn(f"{size} of {size}", report["changes"][f"small{size}"]["many_files_gone"][0])
                missing = self.missing(source)
                for number in range(additions):
                    self.write(folder / f"new{number:02}.txt", f"Fresh topic {number}.")
                for _ in range(2):
                    self.run_sync()
                    self.assertEqual(self.missing(source), missing)
                self.assertFalse(self.passages("entropy", f"small{size}"))
                self.assertEqual(len(self.rows(source)), size + additions)

    def test_files_return_in_their_own_rows_without_extraction(self):
        self.run_sync()
        path = self.course / "week01.md"
        restored = self.course / "New folder" / "one.txt"
        content = path.read_text(encoding="utf-8")
        path.unlink()
        self.run_sync()
        old_id = next(iter(self.missing()))
        self.write(path, "Different document occupying the same path.")
        self.run_sync()
        self.assertIn(old_id, self.missing())
        self.write(restored, content)
        with patch.object(extract, "extract", side_effect=AssertionError("did not need extraction")):
            report = self.run_sync()
        self.assertEqual(report["changes"]["phys101"]["moved"], ["week01.md -> New folder/one.txt"])
        self.assertEqual(self.missing(), {})
        with store.connect(self.kag) as db:
            self.assertEqual(db.execute("SELECT relpath FROM document WHERE id = ?", (old_id,)).fetchone()[0],
                             "New folder/one.txt")
        self.assertEqual(self.passages("occupying")[0]["locator"], "week01.md")

    def test_unreadable_subfolder_and_offline_source_preserve_missing_rows_until_readable(self):
        folder = self.course / "closed"
        folder.mkdir()
        for number in range(11):
            (self.course / f"week{number:02}.md").rename(folder / f"week{number:02}.md")
        self.run_sync()
        self.wipe(folder)
        self.run_sync()
        with store.connect(self.kag, write=True) as db:
            db.execute("UPDATE document SET missing_since = '2000-01-01' WHERE missing_since IS NOT NULL")
        (self.course / "week11.md").unlink()
        with patch_scandir(folder):
            report = self.run_sync()
        self.assertEqual(self.item(report, "unreadable_folders")["names"], [str(folder)])
        self.assertEqual(len(self.missing()), 12)
        offline = self.base / "desk" / ".offline"
        self.course.rename(offline)
        self.assertIsNotNone(self.item(self.run_sync(), "folder_missing"))
        self.assertEqual(len(self.missing()), 12)
        offline.rename(self.course)
        self.run_sync()
        self.assertEqual(len(self.missing()), 1)

    def test_unreadable_root_keeps_rows_and_other_sources_refresh(self):
        other, _ = self.course_of("CHEM", "entropy")
        self.run_sync()
        (self.course / "week01.md").unlink()
        self.write(other / "more.md", "Enthalpy")
        with patch_scandir(self.course):
            report = self.run_sync()
        self.assertEqual(self.item(report, "unreadable_folders")["names"], [str(self.course)])
        self.assertEqual(len(self.passages("momentum")), 12)
        self.assertTrue(self.passages("enthalpy"))
        self.assertFalse(self.missing())

    def test_optional_corrupt_profile_does_not_suppress_a_report(self):
        profile = self.write(self.base / "state" / "profile.sqlite3", "not a database")
        self.run_sync()
        self.wipe(self.course)
        self.write(self.course / "readme.txt", "unrelated")
        report = self.run_sync(profile_db=profile, everything=True)
        self.assertEqual(len(report["changes"]["phys101"]["removed"]), 12)
        self.assertIsNotNone(self.item(report, "profile_unreadable"))
        self.assertEqual(len(self.missing()), 12)
        self.assertTrue(self.passages("unrelated"))
        self.assertIsNotNone(self.item(self.run_sync(profile_db=profile), "profile_unreadable"))

    def test_zero_file_number_still_indexes_a_folder(self):
        with patch.object(store, "folder_identity", return_value=None):
            report = self.run_sync()
            self.assertIsNone(self.item(report, "folder_missing"))
            self.assertTrue(self.passages())
            self.assertEqual(self.run_sync()["status"], "clean")

    def test_cross_source_move_or_copy_retains_original_rows(self):
        for size, copies in ((5, 1), (12, 12)):
            with self.subTest(size=size):
                origin, source = self.course_of(f"A{size}", f"origin{size}", files=size)
                target, _ = self.course_of(f"B{size}", "other", files=1)
                self.run_sync()
                for file in list(origin.iterdir())[:copies]:
                    shutil.copy2(file, target / f"copied-{file.name}")
                self.wipe(origin)
                report = self.run_sync(everything=True)
                self.assertEqual(len(report["changes"][f"a{size}"]["removed"]), size)
                self.assertEqual(len(self.missing(source)), size)
                self.assertFalse(self.passages(f"origin{size}", f"a{size}"))
                self.assertTrue(self.passages(f"origin{size}", f"b{size}"))

    def test_pdf_rule_does_not_remove_or_purge_missing_rows(self):
        folder = self.base / "desk" / "SCANS"
        for number in range(12):
            self.write(folder / f"p{number}.pdf", f"not really a pdf {number}")
        source = store.add_source(self.kag, folder, "course", "scans")["id"]
        self.run_sync()
        self.wipe(folder)
        for file in folder.glob("*.pdf"):
            file.unlink()
        self.run_sync()
        self.assertEqual(len(self.missing(source)), 12)
        with store.connect(self.kag, write=True) as db:
            db.execute("UPDATE document SET missing_since = '2000-01-01' WHERE source = ?", (source,))
        transcribe.override(self.kag, "*.pdf", "require")
        self.assertEqual(len(self.rows(source)), 12)
        self.run_sync()
        self.assertEqual(len(self.rows(source)), 0)


class ReplacedFolderTests(SafetyCase):  # I1
    def test_swapped_folders_are_followed_as_two_moves(self):
        first, first_id = self.course_of("AAA", "alpha")
        second, second_id = self.course_of("BBB", "bravo")
        self.run_sync()
        first.rename(self.base / "desk" / "tmp")
        second.rename(first)
        (self.base / "desk" / "tmp").rename(second)
        self.assertEqual(store.ingest(self.kag)["changed"], 0)  # a plain ingest does not read the wrong folder
        report = self.run_sync()
        self.assertEqual(sorted(report["followed_moves"]), [f"{first} -> {second}", f"{second} -> {first}"])
        self.assertNotIn("changes", report)
        self.assertEqual({p["source"] for p in self.passages("alpha", "aaa")}, {str(second)})
        self.assertEqual(self.passages("bravo", "aaa"), [])
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_a_renamed_folder_with_a_new_one_in_its_place_is_followed(self):
        self.run_sync()
        old = self.base / "desk" / "PHYS101 2025"
        self.course.rename(old)
        self.course.mkdir()
        report = self.run_sync()
        self.assertIn(f"{self.course} -> {old}", report["followed_moves"][0])
        self.assertIn("not attached", report["followed_moves"][0])
        for number in range(40):
            self.write(self.course / f"new{number:02}.md", f"Next year {number}.")
        self.run_sync()
        self.run_sync()
        self.assertEqual(len(self.rows()), 12)
        self.assertEqual({p["source"] for p in self.passages("momentum")}, {str(old)})

    def test_a_distant_replacement_is_rejected_until_explicitly_attached(self):
        self.run_sync()
        distant = self.base / "desk" / "archive" / "2025" / "fall" / "classes" / "PHYS"
        distant.parent.mkdir(parents=True)
        self.course.rename(distant)
        self.course.mkdir()
        self.assertIsNotNone(self.item(self.run_sync(), "folder_replaced"))
        for number in range(12):
            self.write(self.course / f"week{number:02}.md", f"Counterpoint {number}.")
        self.assertEqual(store.ingest(self.kag)["replaced"][0]["source"], self.source)
        item = self.item(self.run_sync(), "folder_replaced")
        self.assertIn(f'relocate {self.source} "{self.course}" --force', item["action"])
        self.assertTrue(self.passages("momentum", "phys101"))
        self.assertFalse(self.passages("counterpoint", "phys101"))
        store.relocate_source(self.kag, str(self.source), self.course, force=True)
        self.assertIsNone(self.item(self.run_sync(), "folder_replaced"))
        self.assertTrue(self.passages("counterpoint", "phys101"))

    def test_a_recreated_folder_with_half_the_known_paths_and_sizes_is_read(self):
        self.run_sync()
        (self.course / "week00.md").unlink()
        self.run_sync()
        old = self.base / "desk" / ".old"
        self.course.rename(old)
        self.course.mkdir()
        self.write(self.course / "week00.md", "Lecture 0 about momentum and energy.")
        for number in range(1, 6):
            name = f"week{number:02}.md"
            shutil.copy2(old / name, self.course / name)
        self.write(self.course / "new.md", "Restored backup.")
        self.assertIsNone(self.item(self.run_sync(), "folder_replaced"))
        self.assertTrue(self.passages("restored", "phys101"))

    def test_a_known_foreign_folder_stays_foreign_after_removing_its_source(self):
        first, first_id = self.course_of("AAA", "alpha")
        second, second_id = self.course_of("BBB", "bravo")
        self.run_sync()
        second.rename(self.base / "desk" / ".stored-B")
        first.rename(second)
        report = self.run_sync()
        self.assertIn(f"kag sources remove {second_id}", self.item(report, "folder_replaced")["action"])
        self.assertEqual(self.passages("alpha", "bbb"), [])
        self.assertTrue(self.passages("bravo", "bbb"))
        store.remove_source(self.kag, str(first_id))
        self.assertIsNotNone(self.item(self.run_sync(), "folder_replaced"))
        self.assertFalse(self.passages("alpha", "bbb"))
        self.assertTrue(self.passages("bravo", "bbb"))

    def test_identities_written_by_another_python_still_match_on_windows(self):
        with patch.object(store.os, "name", "nt"):
            self.assertTrue(store.same_identity(f"{(7 << 32) + 5}:99", "5:99"))
            self.assertFalse(store.same_identity("5:99", "5:100"))


class FirstRunAfterUpgradeTests(SafetyCase):
    def forget_identity(self):  # what an index written by 1.4.0 looks like
        with closing(sqlite3.connect(self.kag)) as db, db:
            db.execute("UPDATE source SET identity = NULL")

    def test_an_edited_course_is_still_its_own_folder(self):
        self.run_sync()
        self.forget_identity()
        for path in sorted(self.course.glob("*.md")):
            path.write_text("Entirely rewritten notes about torque and rotation.", encoding="utf-8")
        report = self.run_sync()
        self.assertIsNone(self.item(report, "folder_replaced"))
        self.assertTrue(self.found("torque"))

    def test_a_different_course_is_still_refused(self):
        self.run_sync()
        self.forget_identity()
        self.wipe(self.course)
        for name in ("a.md", "b.md", "c.md"):
            self.write(self.course / name, "counterpoint")
        self.assertIsNotNone(self.item(self.run_sync(), "folder_replaced"))
        self.assertFalse(self.found("counterpoint"))

    def test_a_file_that_could_not_be_read_is_tried_again(self):
        self.run_sync()
        locked = self.write(self.course / "locked.md", "A lecture about gyroscopes.")
        real = store._open_regular

        def busy(path, info):
            if path.name == "locked.md":
                raise PermissionError("in use by another program")
            return real(path, info)

        with patch.object(store, "_open_regular", side_effect=busy):
            self.assertIsNotNone(self.item(self.run_sync(), "unreadable_files"))
            report = self.run_sync()
            self.assertEqual((report["status"], report["still_open"]), ("clean", {"unreadable_files": 1}))
        self.run_sync()
        self.assertEqual(self.found("gyroscopes"), [str(locked.parent)])
        self.assertNotIn("still_open", self.run_sync())


class LinkingTests(SafetyCase):
    def test_linking_catches_up_without_a_file_change(self):
        self.run_sync()
        profile = self.base / "state" / "profile.sqlite3"
        db = profile_store.open_store(profile, backup_dir=self.base / "backups")
        try:
            profile_store.admit_node(db, "concept", "mom", "momentum", "synthetic", "retrieval", [])
            db.commit()
        finally:
            db.close()
        self.assertNotIn("changes", self.run_sync(profile_db=profile))
        with closing(sqlite3.connect(self.kag)) as index:
            self.assertGreater(index.execute("SELECT count(*) FROM kag_mention").fetchone()[0], 0)


class AcceptanceTests(SafetyCase):  # I2 and I3
    def test_urgent_items_cannot_be_accepted(self):
        self.run_sync()
        offline = self.base / "desk" / ".offline"
        self.course.rename(offline)
        missing = self.item(self.run_sync(), "folder_missing")
        with self.assertRaisesRegex(ValueError, "kag sources relocate"):
            self.run_sync(accept=[missing["id"]])
        offline.rename(self.course)
        self.assertIsNone(self.item(self.run_sync(), "folder_missing"))
        self.course.rename(offline)
        self.assertIsNotNone(self.item(self.run_sync(), "folder_missing"))

    def test_all_lists_every_name_and_accept_counts_them(self):
        for number in range(9):
            self.write(self.vault / "00 Inbox" / f"idea{number}.md", "loose")
        item = self.item(self.run_sync(), "unfiled_notes")
        self.assertEqual(item["names"][-1], "and 4 more")
        report = self.run_sync(accept=[item["id"]])
        self.assertEqual(report["accepted"], {item["id"]: 5})
        self.assertEqual(report["accept_remaining"], {item["id"]: 4})
        self.assertEqual(len(self.item(report, "unfiled_notes")["names"]), 4)
        self.assertEqual(len(self.item(self.run_sync(everything=True), "unfiled_notes")["names"]), 4)
        report = self.run_sync(accept=[item["id"]])
        self.assertEqual(report["accepted"], {item["id"]: 9})
        self.assertNotIn("still_open", report)

    def test_a_long_item_is_described_once_and_not_continued_in_every_session(self):
        for number in range(9):
            self.write(self.vault / "00 Inbox" / f"idea{number}.md", "loose")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"][-1], "and 4 more")
        report = self.run_sync()
        self.assertEqual((report["status"], report["still_open"]), ("clean", {"unfiled_notes": 9}))
        self.write(self.vault / "00 Inbox" / "new.md", "loose")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"], ["00 Inbox/new.md"])

    def test_broken_links_show_each_name_before_it_can_be_accepted(self):
        for number in range(9):
            self.write(self.vault / "targets" / f"target{number}.md", "resolved")
        self.write(self.vault / "Home.md", "\n".join(f"[[target{number}]]" for number in range(9)))
        self.run_sync()
        self.wipe(self.vault / "targets")
        item = self.item(self.run_sync(), "broken_links")
        self.assertEqual(item["names"][-1], "and 4 more")
        report = self.run_sync(accept=[item["id"]], everything=True)
        self.assertEqual(report["accepted"], {item["id"]: 5})
        self.assertEqual(report["accept_remaining"], {item["id"]: 4})
        self.assertEqual(len(self.item(report, "broken_links")["names"]), 4)

    def test_items_cut_by_the_limit_are_not_counted_as_reported(self):
        folders = [self.course_of(f"C{number:02}", "topic", files=1)[0] for number in range(13)]
        self.write(self.vault / "00 Inbox" / "idea.md", "loose")
        self.run_sync()
        for folder in folders:
            shutil.rmtree(folder)
        self.write(self.course / "note.sync-conflict-20260101.md", "conflicting external copy")
        (self.vault / "00 Inbox" / "second.md").write_text("new", encoding="utf-8")
        first = self.run_sync()
        self.assertEqual(len(first["attention"]), sync.MAX_ITEMS)
        everything = self.run_sync(everything=True, dry_run=True)
        self.assertNotIn("more_attention", everything)
        self.assertEqual(sum(item["kind"] == "folder_missing" for item in everything["attention"]), 13)
        second = self.run_sync()
        seen = {name for report in (first, second) for item in report["attention"] for name in item["names"]}
        self.assertTrue({str(folder) for folder in folders} <= seen)
        self.assertIn("00 Inbox/second.md", seen)
        self.assertIn(str(self.course / "note.sync-conflict-20260101.md"), seen)
        self.assertFalse(self.passages("conflicting"))


class TrashTests(SafetyCase):  # I4
    def test_a_deleted_folder_is_never_followed_into_a_trash_or_system_place(self):
        for place in ("$Recycle.Bin/S-1-5-21-1/$RAB12CD", "$RECYCLE.BIN/$RAB", "System Volume Information/kept",
                      ".Trash-1000/files/PHYS101", ".local/share/Trash/files/PHYS101"):
            with self.subTest(place=place):
                self.run_sync()
                target = self.base / "desk" / place
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(self.course, target.parent / "copy")  # a look-alike there is not suggested
                self.course.rename(target)
                report = self.run_sync(everything=True)
                self.assertNotIn("followed_moves", report)
                detail = self.item(report, "folder_missing")["detail"]
                self.assertNotIn("Similar", detail)
                target.rename(self.course)
                shutil.rmtree(target.parent / "copy")

    def test_the_temporary_folder_is_trash_for_folders_that_were_elsewhere(self):
        self.run_sync()
        temporary = self.base / "desk" / "Temp"
        temporary.mkdir()
        self.course.rename(temporary / "PHYS101")
        with patch.object(sync, "_temp_folders", return_value=[temporary]):
            report = self.run_sync()
        self.assertNotIn("followed_moves", report)
        self.assertIsNotNone(self.item(report, "folder_missing"))


class LinkTests(SafetyCase):  # I5
    def test_indented_code_after_a_list_item_has_no_link_history(self):
        self.write(self.vault / "Home.md", "- A list item\n\n      [[match]]\n\t[[match]]\n    - [[actual]]")
        (self.vault / "match.md").touch()
        (self.vault / "actual.md").touch()
        self.run_sync()
        (self.vault / "match.md").unlink()
        (self.vault / "actual.md").unlink()
        self.assertEqual(self.item(self.run_sync(), "broken_links")["names"], ["Home.md -> actual"])

    def test_unreadable_vault_suppresses_broken_links_without_forgetting_them(self):
        folder = self.vault / "target"
        file = self.write(folder / "Example.md", "Example")
        self.write(self.vault / "Home.md", "[[Example]]")
        self.run_sync()
        with patch_scandir(folder):
            report = self.run_sync(everything=True)
            self.assertIsNone(self.item(report, "broken_links"))
            self.assertEqual(self.item(report, "unreadable_folders")["names"], [str(folder)])
        self.assertIsNone(self.item(self.run_sync(), "broken_links"))
        file.unlink()
        self.assertEqual(self.item(self.run_sync(), "broken_links")["names"], ["Home.md -> Example"])

    def test_moving_the_linking_note_preserves_its_resolved_history(self):
        source, target = self.vault / "Home.md", self.note / "Lectures" / "week one.md"
        self.write(source, "[[week one]]")
        self.run_sync()
        source.rename(self.vault / "Renamed source.md")
        target.rename(target.with_name("Renamed target.md"))
        report = self.run_sync(everything=True)
        self.assertIn("Renamed source.md -> week one", self.item(report, "broken_links")["names"])

    def test_only_a_link_that_worked_before_can_be_broken(self):
        note = self.note / "PHYS101 Physics.md"
        self.write(note, "[[week one]] and [[a note I will write later]]")
        self.run_sync()
        self.assertIsNone(self.item(self.run_sync(everything=True), "broken_links"))
        (self.note / "Lectures" / "week one.md").unlink()
        self.assertEqual(self.item(self.run_sync(), "broken_links")["names"],
                         ["01 Projects/PHYS101 Physics/PHYS101 Physics.md -> week one"])
        self.assertIsNotNone(self.item(self.run_sync(everything=True), "broken_links"))
        self.write(note, "nothing here")
        self.run_sync()
        self.write(note, "[[week one]]")  # written anew, it is a planned note again
        self.assertIsNone(self.item(self.run_sync(everything=True), "broken_links"))

    def test_code_and_math_are_not_links(self):
        text = ("- item\n\n      ```bash\n      if [[ -f a ]]\n      ```\n"
                "> [!note]\n> ```python\n> df[[\"b\"]]\n> ```\n\ntext\n\n    [[c]] = 1\n\n``x `[[d]]` y`` "
                "$$\n[[e]]\n$$ and $[[f]]$ \\[[g]] <!-- [[h]] -->\n- list\n    - [[nested]]\n\n    [[in list]]\n"
                "costs $5, see [[priced]] for $10\n> quoted [[quoted]]\n")
        self.assertEqual(sorted(sync._links(text)), ["nested", "priced", "quoted"])

    def test_vault_folders_and_unicode_names(self):
        self.write(self.vault / "Build" / "bridge.md", "b")
        self.write(self.vault / "Target" / "cell.md", "t")
        self.write(self.vault / unicodedata.normalize("NFD", "Ölçüm.md"), "o")
        self.write(self.note / "PHYS101 Physics.md",
                   f"[[bridge]] [[Target/cell]] [[{unicodedata.normalize('NFC', 'Ölçüm')}]]")
        self.write(self.vault / "01 Projects" / "Target" / "plan.md", "p")
        self.run_sync()
        with store.connect(self.kag) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sync_link WHERE note LIKE '01%'").fetchone()[0], 3)
        report = self.run_sync(everything=True)
        self.assertIsNone(self.item(report, "broken_links"))
        # `kag sources add` refuses these folder names, so no item may ask for it
        self.assertIsNone(self.item(report, "vault_areas_not_indexed"))
        self.assertIsNone(self.item(report, "vault_folder_not_attached"))


class VaultTests(SafetyCase):  # I6
    def setUp(self):
        super().setUp()
        store.remove_source(self.kag, str(self.note))
        self.run_sync(vault=self.vault)

    def test_a_renamed_vault_is_followed(self):
        place = self.base / "Brain"
        self.vault.rename(place)
        report = self.run_sync()
        self.assertEqual((report["vault"], report["followed_moves"]), (str(place), [f"{self.vault} -> {place}"]))
        self.assertEqual(self.run_sync()["status"], "clean")

    def test_a_vault_that_is_gone_stays_urgent_until_settled(self):
        shutil.rmtree(self.vault)
        for _ in range(2):
            report = self.run_sync()
            self.assertEqual(report["status"], "attention")
            item = self.item(report, "vault_missing")
            self.assertIn("sync --forget-vault", item["action"])
        with self.assertRaisesRegex(ValueError, "sync --vault"):
            self.run_sync(accept=[item["id"]])
        self.assertIsNone(self.item(self.run_sync(forget_vault=True), "vault_missing"))

    def test_a_replacement_at_the_remembered_vault_path_does_not_prevent_following(self):
        old = self.base / "Vault old"
        self.vault.rename(old)
        (self.vault / ".obsidian").mkdir(parents=True)
        self.write(old / "Note.sync-conflict-20260101.md", "conflict")
        report = self.run_sync(everything=True)
        self.assertEqual(report["vault"], str(old))
        self.assertEqual(self.item(report, "sync_conflicts")["names"], ["Note.sync-conflict-20260101.md"])

    def test_unrelated_vault_with_reused_identity_is_not_followed(self):
        self.vault.rename(self.base / ".original")
        other = self.base / "Unrelated"
        (other / ".obsidian").mkdir(parents=True)
        self.write(other / "Home.md", "new home")
        identity = store.folder_identity
        old_identity = identity(self.base / ".original")
        with patch.object(store, "folder_identity",
                          side_effect=lambda folder: old_identity if Path(folder) == other else identity(folder)):
            self.assertIsNotNone(self.item(self.run_sync(), "vault_missing"))


class SearchTests(SafetyCase):
    def test_a_similar_folder_is_suggested_when_its_files_arrive(self):
        self.run_sync()
        self.course.rename(self.base / "desk" / ".original")
        copy = self.base / "desk" / "Copy"
        copy.mkdir()
        self.assertNotIn(str(copy), self.item(self.run_sync(), "folder_missing")["detail"])
        for number in range(12):
            self.write(copy / f"week{number:02}.md", f"Lecture {number} about momentum and energy.")
        self.assertIn(str(copy), self.item(self.run_sync(), "folder_missing")["detail"])
        self.assertIn(str(copy), self.item(self.run_sync(), "folder_missing")["detail"])


if __name__ == "__main__":
    unittest.main()
