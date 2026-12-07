"""Sync follows what a user does to folders and notes, without a model and without touching their files."""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.kag import store, sync, transcribe  # noqa: E402


class SyncTests(unittest.TestCase):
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

    def test_a_copy_is_only_suggested_and_relocate_checks_the_content(self):
        self.run_sync()
        copy = self.base / "desk" / "Copy"
        shutil.copytree(self.course, copy)
        shutil.rmtree(self.course)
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

    def test_mass_deletion_is_held_until_confirmed(self):
        self.run_sync()
        for number in range(11):
            (self.course / f"week{number:02}.md").unlink()
        item = self.item(self.run_sync(), "many_files_gone")
        self.assertEqual(item["names"], ["11 of 12 files"])
        self.assertEqual(len(store.ask(self.kag, "momentum", limit=20)["passages"]), 12)
        report = self.run_sync(confirm_removals=[str(self.source)])
        self.assertIsNone(self.item(report, "many_files_gone"))
        self.assertEqual(len(store.ask(self.kag, "momentum", limit=20)["passages"]), 1)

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
        self.write(self.vault / "quick idea.md", "loose")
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
        self.write(self.vault / "idea.md", "kept here on purpose")
        item = self.item(self.run_sync(), "unfiled_notes")
        self.assertEqual(self.run_sync(accept=[item["id"]])["status"], "clean")
        self.assertEqual(self.run_sync()["status"], "clean")
        self.write(self.vault / "second.md", "new")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"], ["second.md"])
        with self.assertRaisesRegex(ValueError, "No open item"):
            self.run_sync(accept=["ffffffff"])

    def test_open_items_are_described_once_and_then_only_counted(self):
        self.write(self.vault / "idea.md", "loose")
        self.assertEqual(self.run_sync(dry_run=True)["attention"][0]["names"], ["idea.md"])
        self.assertEqual(self.run_sync()["attention"][0]["names"], ["idea.md"])
        report = self.run_sync()
        self.assertEqual((report["status"], report["still_open"]), ("clean", {"unfiled_notes": 1}))
        self.assertNotIn("attention", report)
        self.assertEqual(self.item(self.run_sync(everything=True), "unfiled_notes")["names"], ["idea.md"])
        (self.vault / "idea.md").unlink()
        self.assertNotIn("still_open", self.run_sync())
        self.write(self.vault / "idea.md", "it is back")
        self.assertEqual(self.item(self.run_sync(), "unfiled_notes")["names"], ["idea.md"])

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


if __name__ == "__main__":
    unittest.main()
