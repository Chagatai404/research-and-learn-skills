"""Sync follows what a user does to folders and notes, without a model and without touching their files."""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.kag import store, sync, transcribe  # noqa: E402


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
        shutil.rmtree(self.course)
        other = self.base / "desk" / "Holiday"
        self.write(other / "packing.md", "socks")
        with closing(sqlite3.connect(self.kag)) as db, db:
            db.execute("UPDATE source SET identity = ? WHERE id = ?", (store.folder_identity(other), self.source))
        report = self.run_sync()
        self.assertNotIn("followed_moves", report)
        self.assertIsNotNone(self.item(report, "folder_missing"))
        self.assertTrue(self.found("momentum"))
        self.assertFalse(self.found("socks"))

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
        self.assertIn("11 of 12 files", item["detail"])
        self.assertEqual(item["names"][-1], "and 6 more")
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

    def test_relocate_accepts_the_same_folder_whatever_is_inside_and_names_the_force_command(self):
        self.run_sync()
        place = self.base / "desk" / "Physics"
        self.course.rename(place)
        self.wipe(place)
        wrong = self.base / "desk" / "Other"
        self.write(wrong / "x.md", "unrelated")
        with self.assertRaisesRegex(ValueError, "kag sources relocate .* --force"):
            store.relocate_source(self.kag, str(self.source), wrong)
        store.relocate_source(self.kag, str(self.source), place)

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
        self.assertEqual(store.relocate_sources(self.kag, {self.source: place}), {})
        self.assertEqual(store.relocate_sources(self.kag, {self.source: place}), {})


class HeldRemovalTests(SafetyCase):  # B2
    def assert_held(self, report, count):
        self.assertIn(f"{count} of ", self.item(report, "many_files_gone")["detail"])

    def test_new_files_never_release_a_held_removal(self):
        folder, source = self.course_of("SMALL", "entropy", files=5)
        self.run_sync()
        self.wipe(folder)
        self.assert_held(self.run_sync(), 5)
        self.write(folder / "readme.txt", "unrelated")
        for _ in range(3):
            self.assert_held(self.run_sync(), 5)
        self.assertEqual(len(self.rows(source)), 6)

    def test_many_new_files_never_release_a_held_removal(self):
        self.run_sync()
        self.wipe(self.course)
        self.run_sync()
        for number in range(36):
            self.write(self.course / f"new{number:02}.md", f"Fresh topic {number}.")
        self.run_sync()
        self.assert_held(self.run_sync(), 12)
        self.assertEqual(len(self.rows()), 48)
        self.assertEqual(store.ingest(self.kag)["removed"], 0)

    def test_nothing_else_is_dropped_while_a_removal_is_held(self):
        self.run_sync()
        for number in range(11):
            (self.course / f"week{number:02}.md").unlink()
        self.run_sync()
        for number in range(36):
            self.write(self.course / f"new{number:02}.md", f"Fresh topic {number}.")
        self.run_sync()
        (self.course / "week11.md").unlink()
        self.assert_held(self.run_sync(), 12)

    def test_a_held_file_that_returns_is_released(self):
        self.run_sync()
        saved = {file.name: file.read_text(encoding="utf-8") for file in self.course.glob("*.md")}
        self.wipe(self.course)
        self.run_sync()
        for name, text in saved.items():
            self.write(self.course / name, text)
        self.assertIsNone(self.item(self.run_sync(), "many_files_gone"))
        (self.course / "week01.md").unlink()
        self.assertEqual(self.run_sync()["changes"]["phys101"], {"removed": ["week01.md"]})

    def test_a_pdf_rule_does_not_drop_held_rows(self):
        folder = self.base / "desk" / "SCANS"
        for number in range(4):
            self.write(folder / f"p{number}.pdf", f"not really a pdf {number}")
        source = store.add_source(self.kag, folder, "course", "scans")["id"]
        self.run_sync()
        for file in folder.glob("*.pdf"):
            file.unlink()
        self.run_sync()
        transcribe.override(self.kag, "*.pdf", "require")
        self.assertEqual(len(self.rows(source)), 4)

    def test_confirmation_takes_a_source_id_or_an_unambiguous_scope_id(self):
        self.run_sync()
        with self.assertRaisesRegex(ValueError, "No source or scope"):
            self.run_sync(confirm_removals=["99"])
        with self.assertRaisesRegex(ValueError, "source ID"):
            self.run_sync(confirm_removals=["phys101"])  # two folders, nothing held
        self.wipe(self.course)
        report = self.run_sync()
        self.assertIn(f"sync --confirm-removals {self.source}", self.item(report, "many_files_gone")["action"])
        self.assertIsNone(self.item(self.run_sync(confirm_removals=["phys101"]), "many_files_gone"))
        self.assertEqual(self.rows(), [])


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

    def test_a_recreated_folder_is_the_same_source_and_the_hold_applies(self):
        self.run_sync()
        shutil.rmtree(self.course)
        self.course.mkdir()
        self.assertIsNotNone(self.item(self.run_sync(), "many_files_gone"))
        self.write(self.course / "week00.md", "Lecture 0 about momentum and energy.")
        self.assertIn("11 of 12", self.item(self.run_sync(), "many_files_gone")["detail"])
        self.assertEqual(len(self.rows()), 12)

    def test_a_folder_that_took_another_ones_place_is_not_read_under_its_course(self):
        first, first_id = self.course_of("AAA", "alpha")
        second, second_id = self.course_of("BBB", "bravo")
        self.run_sync()
        shutil.move(second, self.base / "desk" / ".gone")  # out of reach, as if deleted
        first.rename(second)
        report = self.run_sync()
        self.assertIn(f"kag sources remove {second_id}", self.item(report, "folder_taken")["action"])
        self.assertEqual(self.passages("alpha", "bbb"), [])
        self.assertTrue(self.passages("bravo", "bbb"))
        store.remove_source(self.kag, str(second_id))
        self.assertEqual(self.run_sync()["followed_moves"], [f"{first} -> {second}"])

    def test_identities_written_by_another_python_still_match_on_windows(self):
        with patch.object(store.os, "name", "nt"):
            self.assertTrue(store.same_identity(f"{(7 << 32) + 5}:99", "5:99"))
            self.assertFalse(store.same_identity("5:99", "5:100"))


class AcceptanceTests(SafetyCase):  # I2 and I3
    def test_urgent_items_cannot_be_accepted(self):
        self.run_sync()
        self.wipe(self.course)
        item = self.item(self.run_sync(), "many_files_gone")
        with self.assertRaisesRegex(ValueError, "sync --confirm-removals"):
            self.run_sync(accept=[item["id"]])
        with store.connect(self.kag, write=True) as db:  # muted by the previous build
            db.executemany("INSERT INTO sync_accepted VALUES (?, ?, 'then')",
                           [(item["id"], member) for member in self.rows()])
        self.assertIsNotNone(self.item(self.run_sync(), "many_files_gone"))
        shutil.rmtree(self.course)
        missing = self.item(self.run_sync(), "folder_missing")
        with self.assertRaisesRegex(ValueError, "kag sources relocate"):
            self.run_sync(accept=[missing["id"]])

    def test_all_lists_every_name_and_accept_counts_them(self):
        for number in range(9):
            self.write(self.vault / f"idea{number}.md", "loose")
        item = self.item(self.run_sync(), "unfiled_notes")
        self.assertEqual(item["names"][-1], "and 4 more")
        self.assertEqual(len(self.item(self.run_sync(everything=True), "unfiled_notes")["names"]), 9)
        report = self.run_sync(accept=[item["id"]])
        self.assertEqual(report["accepted"], {item["id"]: 9})
        self.assertNotIn("still_open", report)

    def test_items_cut_by_the_limit_are_not_counted_as_reported(self):
        folders = [self.course_of(f"C{number:02}", "topic", files=1)[0] for number in range(13)]
        self.write(self.vault / "idea.md", "loose")
        self.run_sync()
        for folder in folders:
            shutil.rmtree(folder)
        (self.vault / "second.md").write_text("new", encoding="utf-8")
        first = self.run_sync()
        self.assertEqual(len(first["attention"]), sync.MAX_ITEMS)
        everything = self.run_sync(everything=True, dry_run=True)
        self.assertNotIn("more_attention", everything)
        self.assertEqual(sum(item["kind"] == "folder_missing" for item in everything["attention"]), 13)
        second = self.run_sync()
        seen = {name for report in (first, second) for item in report["attention"] for name in item["names"]}
        self.assertTrue({str(folder) for folder in folders} <= seen)
        self.assertIn("second.md", seen)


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
        self.assertEqual(sorted(sync._links(text)), ["in list", "nested", "priced", "quoted"])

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


class SearchTests(SafetyCase):
    def test_a_search_that_found_nothing_is_not_repeated_until_the_folders_change(self):
        self.run_sync()
        shutil.rmtree(self.course)
        with patch.object(sync, "_looks_like", wraps=sync._looks_like) as looked:
            self.run_sync()
            first = looked.call_count
            self.assertGreater(first, 0)
            self.run_sync()
            self.assertEqual(looked.call_count, first)
            copy = self.base / "desk" / "Copy"
            for number in range(12):
                self.write(copy / f"week{number:02}.md", f"Lecture {number} about momentum and energy.")
            report = self.run_sync()
            self.assertGreater(looked.call_count, first)
        self.assertIn(str(copy), self.item(report, "folder_missing")["detail"])
        self.assertIn(str(copy), self.item(self.run_sync(), "folder_missing")["detail"])


if __name__ == "__main__":
    unittest.main()
