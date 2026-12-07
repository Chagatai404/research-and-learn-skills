"""Filing uses local scratch vaults and an external temporary journal."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from runtime.documents import finenotes
from runtime.kag import store, sync
from runtime.workspace import filing, vault


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "workspace.py"
COURSE = "01 Projects/QC101 Kuantum Çalışmaları"
PROJECT = "01 Projects/Énergie Études"


class Crash(BaseException):
    """Interrupt a transaction without entering its ordinary error handler."""


class FilingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "Vault"
        (self.root / ".obsidian").mkdir(parents=True)
        self.state = self.base / "filing"
        self.db = self.base / "kag.sqlite3"
        self.enterContext(patch.object(filing, "HOLD_SECONDS", 0))
        self.put(f"{COURSE}/Kuantum.md", "Course material")
        self.put(f"{COURSE}/QC101 Kuantum Çalışmaları.md", "---\ncode: QTECH\n---\n# Quantum\n")
        self.put(f"{PROJECT}/Énergie Études.md", "Research project")
        self.sources = [dict(root=str(self.root / COURSE), scope_kind="course", scope_id="quantum"),
                        dict(root=str(self.root / PROJECT), scope_kind="project", scope_id="energy-study")]

    def filer(self):
        return filing.Filing(self.root, self.state, self.sources)

    def put(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode("utf-8") if isinstance(value, str) else value)
        return path

    def tree(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes() for path in self.root.rglob("*")
                if path.is_file() and not path.is_symlink()}

    def notebook(self, relative, label, background=None, image=None):
        page = {"id": "p1", "kind": "ink"}
        if background:
            page["backdrop"] = {"kind": "pdf", "path": background, "page": 0}
        if image:
            page["images"] = [{"id": "image.1", "path": image}]
        text = finenotes._encode({"pages": [page]}, f"v2+device-pages={label}")
        self.put(relative, f"# El yazısı\n\n%%goodobsidian\n{text}\n%%\n")
        parent = Path(relative).parent.as_posix()
        prefix = "" if parent == "." else parent + "/"
        return f"{prefix}Pages/{label}"

    def sidecars(self, home, rev=1, *, write_page=True, write_meta=True, device="tablet", page="p1"):
        payload = finenotes._encode({"dev": device, "page": page, "rev": rev}, "v2")
        data = finenotes._encode({"dev": device, "files": {page: {"rev": rev, "hash": finenotes._fnv(payload)}}}, "v2")
        p = f"{home}/{page}.{device}.md"
        m = f"{home}/_meta.{device}.md"
        if write_page:
            self.put(p, f"%%finenotes-page\n{payload}\n%%\n")
        if write_meta:
            self.put(m, f"%%finenotes-meta\n{data}\n%%\n")
        return p, m

    def move(self, source, destination=f"{COURSE}/Notes", **kwargs):
        return self.filer().move(source, destination, reason="User's organizational choice", **kwargs)

    def test_every_inbox_and_own_folder_are_filed_and_other_folders_remain(self):
        notes = {"QC101 Root.md": f"{COURSE}/Notes/QC101 Root.md",
                 "00 Inbox/one/two/QC101 Nested.md": f"{COURSE}/Notes/QC101 Nested.md",
                 "FineNotes inbox/one/two/QC101 Second.md": f"{COURSE}/Notes/QC101 Second.md",
                 "01 Projects/QC101 Loose.md": f"{COURSE}/Notes/QC101 Loose.md"}
        for relative in notes:
            self.put(relative, "Personal note\n")
        for relative in ("Home.md", "02 Knowledge/QC101 Filed.md", "Personal/QC101 Existing.md", "90 Templates/QC101.md",
                         "99 Archive/QC101 Old.md", "99 Attachments/QC101 Image.md", "Research and Learn/QC101.md"):
            self.put(relative, "# QC101\n")
        standalone = {"Tablet Notebook/QC101 Sketch.notebook.md": f"{COURSE}/Notebooks/Tablet Notebook/QC101 Sketch.notebook.md",
                      "00 Inbox/Week 3/QC101 El Yazısı.notebook.md": f"{COURSE}/Notebooks/Week 3/QC101 El Yazısı.notebook.md"}
        for index, relative in enumerate(standalone):
            self.notebook(relative, f"sketch{index}")
        before = self.tree()
        preview = self.filer().auto(dry_run=True)
        self.assertEqual(len(preview["filed"]) + preview["more_filed"], 6)
        self.assertTrue(all(item["id"] is None for item in preview["filed"]))
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.state.exists())
        self.filer().auto()
        for source, target in (notes | standalone).items():
            old = before.pop(source)
            before[target] = (old if filing._notebook(source) else
                              '---\ntype: note\ncourse: "[[QC101 Kuantum Çalışmaları]]"\n---\n'.encode() + old)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.root / "Tablet Notebook").exists())
        self.assertTrue((self.root / "00 Inbox").is_dir())
        self.assertTrue((self.root / "FineNotes inbox").is_dir())

    def test_signals_disagree_or_are_only_in_the_body(self):
        self.put("00 Inbox/Conflict QC101.md", '---\nproject: "[[Énergie Études]]"\n---\n')
        self.put("00 Inbox/Body Only.md", "A note about QC101 and energy-study. " + "ç" * 400)
        self.put("00 Inbox/Not a match QC1010.md", "A generic note")
        self.put("00 Inbox/Course Link.md", f'---\ncourse: "[[{COURSE}/QC101 Kuantum Çalışmaları]]"\ntype: lecture\n---\n')
        self.put("00 Inbox/Topic.md", '---\ntype: topic\n---\n# energy-study week 5\n')
        self.put("00 Inbox/Recorded.md", '# QTECH Special Topics\n')
        result = self.filer().auto()
        self.assertEqual({item["to"] for item in result["filed"]},
                         {f"{COURSE}/Lectures/Course Link.md", f"{PROJECT}/Topics/Topic.md", f"{COURSE}/Notes/Recorded.md"})
        undecided = {item["title"]: item for item in result["undecided"]}
        self.assertEqual(undecided["Conflict QC101"]["candidates"], [f"{COURSE}/Notes", f"{PROJECT}/Notes"])
        self.assertEqual(len(undecided["Body Only"]["excerpt"]), 200)
        self.assertEqual(undecided["Body Only"]["candidates"], [f"{COURSE}/Notes", f"{PROJECT}/Notes"])
        self.assertEqual(undecided["Not a match QC1010"]["candidates"], [])

    def test_global_folders_and_source_types(self):
        (self.root / "02 Knowledge/İstatistik").mkdir(parents=True)
        self.put("2026-12-07.md", "Diary\n")
        self.put("00 Inbox/Karar.md", "---\ntype: decision\n---\nText\n")
        self.put("00 Inbox/Arxiv.md", "---\ntype: paper\n---\nText\n")
        self.put("00 Inbox/Kavram.md", "---\ntype: concept\ndomain: İstatistik # annotation\n---\nText\n")
        self.put("00 Inbox/QC101 Sınav.docx", b"Synthetic Office bytes")
        self.put("00 Inbox/Domain missing.md", "---\ntype: concept\ndomain: new domain\n---\n")
        self.put("2026-02-30.md", "Not a calendar day\n")
        result = self.filer().auto()
        self.assertEqual({item["to"] for item in result["filed"]}, {"05 Daily/2026-12-07.md", "04 Decisions/Karar.md",
                         "03 Sources/Papers/Arxiv.md", "02 Knowledge/İstatistik/Kavram.md", f"{COURSE}/Sources/QC101 Sınav.docx"})
        self.assertEqual(len(result["undecided"]), 2)

    def test_repository_names_and_aliases_select_the_same_attached_project(self):
        self.put(f"{PROJECT}/Repositories/Ölçüm Engine.md", '---\naliases: ["Butterfly, µ", Azimuth]\n---\nPurpose\n')
        self.put(f"{PROJECT}/Repositories/Converter.md", "---\naliases:\n  - 'Dönüştürücü' # comment\n---\nPurpose\n")
        self.put("00 Inbox/First.md", "# Ölçüm Engine measurements\n")
        self.put("00 Inbox/Second.md", "# Results from Butterfly, µ\n")
        self.put("00 Inbox/Third.md", "# Dönüştürücü notes\n")
        self.put("00 Inbox/Uncertain.md", "# Neutral title\n\nDönüştürücü output\n")
        self.put("00 Inbox/Partial.md", "# Azimuthal angles\n")
        report = self.filer().auto()
        self.assertEqual({item["to"] for item in report["filed"]},
                         {f"{PROJECT}/Notes/{note}.md" for note in ("First", "Second", "Third")})
        undecided = {item["path"]: item["candidates"] for item in report["undecided"]}
        self.assertEqual(undecided, {"00 Inbox/Partial.md": [], "00 Inbox/Uncertain.md": [f"{PROJECT}/Notes"]})

    def test_links_rename_and_undo_preserve_exact_bytes(self):
        source = "00 Inbox/Çözüm.md"
        destination = f"{COURSE}/Notes"
        target = f"{destination}/Başka Çözüm.md"
        self.put("00 Inbox/Görsel.png", b"Image")
        body = '\ufeff---\r\n# first\r\ntags: [practice]\r\n---\r\n[image](G%C3%B6rsel.png)\r\n'
        self.put(source, body)
        comment = '# Leave [[00 Inbox/Çözüm]] in this comment\n'
        links = ('---\nrelated: "[[00 Inbox/Çözüm#Heading]]" # stay\n' + comment + '---\n'
                 '[[Çözüm]] ![[00 Inbox/Çözüm#^block]] [[00 Inbox/Çözüm\\|Alias]]\n'
                 '[here](<00 Inbox/Çözüm.md#Heading>) [other](00%20Inbox/%C3%87%C3%B6z%C3%BCm.md "title")\n'
                 '[ref]: <00 Inbox/Çözüm.md#ref>\n\n'
                 '```md\n[[Çözüm]]\n```\n\n    [[Çözüm]]\n\n`[[Çözüm]]`\n')
        self.put("Links.md", links)
        canvas = '{ "nodes": [{"type":"file", "file":"00 Inbox/Çözüm.md", "subpath":"#Heading"}], "edges": [] }\n'
        self.put("Map.canvas", canvas)
        self.put("Research and Learn/Keep.md", links)
        before = self.tree()
        result = self.move(source, destination, name="Başka Çözüm")
        expected = before.copy()
        expected.pop(source)
        expected[target] = body.replace('tags: [practice]\r\n', 'tags: [practice]\r\ntype: note\r\n'
                                        'course: "[[QC101 Kuantum Çalışmaları]]"\r\n').replace(
                                            '(G%C3%B6rsel.png)', '(../../../00%20Inbox/G%C3%B6rsel.png)').encode()
        expected["Links.md"] = links.replace("[[Çözüm]] !", "[[Başka Çözüm]] !").replace(
            "00 Inbox/Çözüm", f"{destination}/Başka Çözüm").replace(
                "00%20Inbox/%C3%87%C3%B6z%C3%BCm.md", "01%20Projects/QC101%20Kuantum%20%C3%87al%C4%B1%C5%9Fmalar%C4%B1/Notes/Ba%C5%9Fka%20%C3%87%C3%B6z%C3%BCm.md").replace(
                    comment.replace("00 Inbox/Çözüm", f"{destination}/Başka Çözüm"), comment).encode()
        expected["Map.canvas"] = canvas.replace(source, target).encode()
        self.assertEqual(self.tree(), expected)
        self.assertEqual(self.filer().undo(result["id"])["status"], "undone")
        self.assertEqual(self.tree(), before)

    def test_plain_wiki_link_survives_and_newer_link_edits_are_preserved(self):
        source = "00 Inbox/Note.md"
        self.put(source, "Body\n")
        self.put("Unchanged.md", "[[Note]]\n")
        link = self.put("Fixed.md", "[[00 Inbox/Note]]\n")
        result = self.move(source)
        self.assertEqual((self.root / "Unchanged.md").read_bytes(), b"[[Note]]\n")
        self.put("Fixed.md", link.read_bytes() + b"Later edit\n")
        self.put(result["to"], (self.root / result["to"]).read_bytes() + b"Later content\n")
        undone = self.filer().undo(result["id"])
        self.assertEqual({item["path"] for item in undone["skipped_edits"]}, {"Fixed.md", source})
        self.assertTrue((self.root / source).read_bytes().endswith(b"Later content\n"))
        self.assertTrue(link.read_bytes().endswith(b"Later edit\n"))

    def test_collision_refusal_and_explicit_moves(self):
        self.put("Existing/Note.md", "One\n")
        self.put("Outside/Note.md", "Two\n")
        before = self.tree()
        with self.assertRaisesRegex(ValueError, "--asked"):
            self.move("Outside/Note.md", name="Unique")
        with self.assertRaisesRegex(ValueError, "ambiguous.*--name"):
            self.move("Outside/Note.md", asked=True)
        with self.assertRaisesRegex(ValueError, "canonical"):
            self.move("Outside/Note.md", "99 Archive", asked=True)
        self.assertEqual(self.tree(), before)
        result = self.move("Outside/Note.md", name="Unique", asked=True)
        self.assertTrue((self.root / result["to"]).is_file())
        self.assertEqual(self.filer().undo(result["id"])["status"], "undone")
        self.assertEqual(self.tree(), before)

    def test_undo_cannot_overwrite_a_new_file(self):
        source = "00 Inbox/Conflict undo.md"
        self.put(source, "Old\n")
        result = self.move(source)
        self.put(source, "Newer\n")
        before = self.tree()
        undo = self.filer().undo(result["id"])
        self.assertEqual(undo["status"], "undo_partial")
        self.assertIn("another file", undo["waiting"][0]["reason"])
        self.assertEqual(self.tree(), before)

    def test_returned_notes_are_never_refiled_by_hash_or_identity(self):
        a, b, c = (f"00 Inbox/QC101 {name}.md" for name in ("Undone", "Hash", "Identity"))
        for path in (a, b, c):
            self.put(path, path + "\n")
        undone, returned_hash, returned_identity = self.filer().auto()["filed"]
        records = {row["from"]: row for row in (undone, returned_hash, returned_identity)}
        self.filer().undo(records[a]["id"])
        with (self.root / a).open("ab") as handle:
            handle.write(b"Learner annotation after undo\n")
        self.put(b, (self.root / records[b]["to"]).read_bytes())
        (self.root / records[c]["to"]).rename(self.root / c)
        with (self.root / c).open("ab") as handle:
            handle.write(b"Learner annotation after returning\n")
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(report["filed"], [])
        self.assertEqual({item["path"] for item in report["waiting"]}, {a, b, c})
        self.assertTrue(all("Previously filed" in item["reason"] for item in report["waiting"]))
        self.assertEqual(self.tree(), before)
        with (self.root / b).open("ab") as handle:
            handle.write(b"Learner annotation after copying it back\n")
        self.assertIn(b, {item["path"] for item in self.filer().auto()["waiting"]})

    def test_timestamps_and_syncthing_conflicts_wait(self):
        note = self.put("00 Inbox/QC101 Old mtime.md", "Just arrived")
        old = time.time() - 3600
        os.utime(note, (old, old))
        with patch.object(filing, "HOLD_SECONDS", 1800):
            self.assertIn("arrived within 30 minutes", self.filer().auto()["waiting"][0]["reason"])
        for marker in (".syncthing.Arrival.tmp", "~syncthing~Another.tmp", "note.sync-conflict-thing.md"):
            with self.subTest(marker=marker):
                path = self.put(f"00 Inbox/{marker}", "partial\n")
                before = self.tree()
                self.assertIn("Syncthing", self.filer().auto()["waiting"][0]["reason"])
                self.assertEqual(self.tree(), before)
                path.unlink()
        other = self.put("00 Inbox/QC101 Future mtime.md", "Future")
        later = time.time() + 3600
        os.utime(other, (later, later))
        self.assertIn("within 30 minutes", next(item["reason"] for item in self.filer().auto()["waiting"]
                                              if "Future" in item["path"]))

    def test_recheck_detects_a_change_immediately_before_the_move(self):
        source = "00 Inbox/QC101 Recheck.md"
        self.put(source, "Old bytes\n")
        mkdir = filing.Filing._mkdir

        def changed(filer, path, record):
            mkdir(filer, path, record)
            self.put(source, "Concurrent learner change\n")

        with patch.object(filing.Filing, "_mkdir", changed):
            with self.assertRaisesRegex(ValueError, "source unit changed.*undo"):
                self.move(source)
        receipt = self.filer().list()["moves"][0]["id"]
        self.assertEqual(self.filer().undo(receipt)["status"], "undone")
        self.assertEqual((self.root / source).read_bytes(), b"Concurrent learner change\n")

    def test_notebooks_share_a_folder_without_sharing_sidecars(self):
        pdf = f"{COURSE}/Sources/Background.pdf"
        image = "00 Inbox/yerleştirilen.png"
        self.put(pdf, b"%PDF-1.7\n")
        self.put(image, b"Placed image bytes")
        first = "FineNotes inbox/Çalışma.notebook.md"
        second = "FineNotes inbox/QC101 İkinci.notebook.md"
        one = self.notebook(first, "one", pdf, image)
        two = self.notebook(second, "two")
        self.sidecars(one)
        self.sidecars(two)
        before = self.tree()
        result = self.filer().auto()
        chosen = {item["from"]: item for item in result["filed"]}
        self.assertEqual(set(chosen), {first, second})
        self.assertIn("PDF background", chosen[first]["because"])
        self.assertEqual(result["waiting"], [{"path": image, "reason": "A FineNotes notebook refers to this file by path"}])
        expected = {path.replace("FineNotes inbox/", f"{COURSE}/Notebooks/") if path in {first, second}
                    or path.startswith((one + "/", two + "/")) else path: content for path, content in before.items()}
        self.assertEqual(self.tree(), expected)
        self.filer().undo(chosen[first]["id"])
        self.filer().undo(chosen[second]["id"])
        self.assertEqual(self.tree(), before)

    def test_incomplete_and_conflicting_notebook_waits(self):
        cases = (("missing", dict(write_page=False), "is missing"),
                 ("pending", dict(write_meta=False), "metadata is pending"),
                 ("conflict", {}, "different hash"))
        for label, options, expected in cases:
            source = f"00 Inbox/QC101 {label}.notebook.md"
            home = self.notebook(source, label)
            _, meta = self.sidecars(home, **options)
            if label == "conflict":
                raw = finenotes._encode({"dev": "tablet", "files": {"p1": {"rev": 1, "hash": "bad"}}}, "v2")
                self.put(meta, f"%%finenotes-meta\n{raw}\n%%\n")
            before = self.tree()
            report = self.filer().auto()
            reason = next(item["reason"] for item in report["waiting"] if item["path"] == source)
            self.assertIn(expected, reason)
            self.assertEqual(self.tree(), before)

    def test_asset_references_to_pdfs_prevent_manual_and_automatic_moves(self):
        source = "00 Inbox/QC101 PDF.pdf"
        self.put(source, b"%PDF-1.7\n")
        self.notebook(f"{COURSE}/Notebooks/Reference.notebook.md", "reference", source)
        before = self.tree()
        waiting = self.filer().auto()["waiting"]
        self.assertEqual(waiting, [{"path": source, "reason": "A FineNotes notebook refers to this file by path"}])
        with self.assertRaisesRegex(ValueError, "refers.*by path"):
            self.move(source)
        self.assertEqual(self.tree(), before)

    def test_a_unit_waits_if_it_contains_a_path_referenced_asset(self):
        source = "00 Inbox/QC101 Asset.notebook.md"
        image = "00 Inbox/Pages/with-asset/Placed.png"
        self.put(image, b"An image inside the unit")
        self.notebook(source, "with-asset", image=image)
        before = self.tree()
        result = self.filer().auto()
        self.assertEqual(result["filed"], [])
        self.assertEqual(result["waiting"][0]["path"], source)
        self.assertIn("refers to this file by path", result["waiting"][0]["reason"])
        self.assertEqual(self.tree(), before)

    def test_late_sync_and_explicit_reunion_only_change_admissible_files(self):
        source = "FineNotes inbox/QC101 Offline.notebook.md"
        home = self.notebook(source, "offline")
        original_page, original_meta = self.sidecars(home)
        filed = self.move(source, f"{COURSE}/Notebooks")
        new_home = f"{COURSE}/Notebooks/Pages/offline"
        new_page = f"{new_home}/p1.tablet.md"
        original_new = (self.root / new_page).read_bytes()
        late_anchor = self.put(source, "Different notebook at its old path\n")
        self.sidecars(home, 2)
        novel, _ = self.sidecars(home, 3, page="offline", write_meta=False)
        late_bytes = (self.root / original_page).read_bytes()
        before = self.tree()
        report = sync.sync(self.db, vault=self.root, state_dir=self.state)
        item = next(item for item in report["attention"] if item["kind"] == "late_edits")
        self.assertEqual(len(item["names"]), 4)
        self.assertTrue(all(filed["id"] in name for name in item["names"]))
        self.assertEqual(sync.sync(self.db, state_dir=self.state, accept=[item["id"]])["attention"][0]["kind"], "late_edits")
        self.assertEqual(self.tree(), before)
        reunited = self.filer().reunite(filed["id"])
        self.assertEqual({item["from"] for item in reunited["reunited"]}, {original_page, novel})
        self.assertEqual({item["path"] for item in reunited["waiting"]}, {source, original_meta})
        expected = before.copy()
        expected[new_page] = expected.pop(original_page)
        expected[f"{new_home}/offline.tablet.md"] = expected.pop(novel)
        self.assertEqual(self.tree(), expected)
        self.assertEqual((self.root / new_page).read_bytes(), late_bytes)
        self.assertEqual(self.filer()._read_backup(vault.digest(original_new)), original_new)
        self.assertTrue(late_anchor.is_file())
        self.assertEqual(set(filing.late_edits(self.root, self.state)[filed["id"]]), {source, original_meta})

    def test_protected_paths_and_symlinks_are_refused(self):
        self.put("99 Archive/QC101 Archived.md", "Protected\n")
        self.put(".hidden/QC101 Hidden.md", "Protected\n")
        external = self.base / "external"
        external.mkdir()
        self.put("00 Inbox/QC101 Move.md", "Source\n")
        for source in ("99 Archive/QC101 Archived.md", ".hidden/QC101 Hidden.md"):
            with self.assertRaisesRegex(ValueError, "Protected"):
                self.move(source, asked=True)
        link = self.root / COURSE / "Notes"
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError:
            return  # Windows can disable symlink creation for unprivileged accounts.
        before = self.tree()
        with self.assertRaisesRegex(ValueError, "Linked path"):
            self.move("00 Inbox/QC101 Move.md")
        self.assertEqual(self.tree(), before)
        self.assertEqual(list(external.iterdir()), [])

    def test_cli_resolves_the_same_vault_as_sync_and_lists_receipts(self):
        store.add_source(self.db, self.root / COURSE, "course", "quantum")
        command = [sys.executable, str(SCRIPT)]
        flags = ["--kag-db", str(self.db), "--state-dir", str(self.state)]
        sync_run = subprocess.run(command + ["sync", "--vault", str(self.root)] + flags,
                                  capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(Path(json.loads(sync_run.stdout)["vault"]), self.root)
        source = self.put("00 Inbox/QC101 Preview.md", "A note")
        run = subprocess.run(command + ["file"] + flags + ["auto", "--dry-run"],
                             capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(json.loads(run.stdout)["waiting"][0]["path"], source.relative_to(self.root).as_posix())
        after = self.move(source.relative_to(self.root).as_posix())
        run = subprocess.run(command + ["file", "list", "--limit", "1"] + flags,
                             capture_output=True, text=True, encoding="utf-8", check=True)
        self.assertEqual(json.loads(run.stdout)["moves"][0]["id"], after["id"])

    def test_every_journal_and_vault_mutation_can_be_interrupted_and_undone(self):
        source = "00 Inbox/Own/Notes.notebook.md"
        destination = "04 Decisions"
        target = f"{destination}/Own/Notes.notebook.md"
        original_root, original_state = self.root, self.state
        self.addCleanup(setattr, self, "root", original_root)
        self.addCleanup(setattr, self, "state", original_state)

        def run(location, interruption=None):
            self.root, self.state = location / "Vault", location / "State"
            (self.root / ".obsidian").mkdir(parents=True)
            home = self.notebook(source, "recovery")
            files = [source, *self.sidecars(home)]
            self.put("Backlink.md", "[[00 Inbox/Own/Notes.notebook]]\n")
            before = self.tree()
            events = []

            def intercept(original, event, *, move_link=False):
                def instrumented(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if not move_link or "src_dir_fd" in kwargs:
                        events.append(event)
                        if len(events) == interruption:
                            raise Crash(event)
                    return result
                return instrumented

            filer = filing.Filing(self.root, self.state)
            with ExitStack() as stack:
                for module, method in ((vault, "write"), (filing, "make_dirs"), (filing, "_transfer"),
                                       (filing, "_replace_edit"), (Path, "rmdir")):
                    stack.enter_context(patch.object(module, method, intercept(getattr(module, method), method)))
                if os.name != "nt":
                    stack.enter_context(patch.object(os, "link", intercept(os.link, "link-before-unlink", move_link=True)))
                if interruption is None:
                    filer.move(source, destination, reason="Recovery baseline")
                else:
                    with self.assertRaises(Crash):
                        filer.move(source, destination, reason="Interrupt a move")
            for relative in files:
                moved = relative.replace("00 Inbox/Own/", f"{destination}/Own/")
                self.assertTrue((self.root / relative).is_file() or (self.root / moved).is_file())
            journal = filer.list()["moves"]
            if journal:
                self.assertEqual(filer.undo(journal[0]["id"])["status"], "undone")
            self.assertEqual(self.tree(), before)
            self.assertFalse((self.root / target).exists())
            return events

        events = run(self.base / "Baseline")
        self.assertIn("write", events)
        self.assertIn("_transfer", events)
        self.assertIn("rmdir", events)
        for index, event in enumerate(events, 1):
            with self.subTest(step=index, event=event):
                run(self.base / f"Interrupted {index}", index)

    def test_undo_cleans_a_partially_written_link_stage(self):
        source = "00 Inbox/QC101 Draft.md"
        self.put(source, "Body\n")
        self.put("Reference.md", "[[00 Inbox/QC101 Draft]]\n")
        before = self.tree()

        def writing(path, content, expected, receipt):
            filing._edit_temporary(path, receipt).write_bytes(content[:4])
            raise Crash("staged only a prefix")

        with patch.object(filing, "_replace_edit", writing), self.assertRaises(Crash):
            self.move(source)
        receipt = self.filer().list()["moves"][0]["id"]
        self.assertEqual(self.filer().undo(receipt)["status"], "undone")
        self.assertEqual(self.tree(), before)

    def test_two_processes_contend_for_one_vault_lock(self):
        source = "00 Inbox/QC101 Shared.md"
        self.put(source, "Before lock\n")
        ready, release = self.base / "ready", self.base / "release"
        code = '''import sys, time
from pathlib import Path
from runtime.workspace import filing
from scripts.workspace import main

filing.HOLD_SECONDS = 0
ready, release = map(Path, sys.argv[1:3])
transfer = filing._transfer
if sys.argv[3] == "owner":
    def hold(*args):
        ready.touch()
        deadline = time.monotonic() + 15
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not release.exists():
            raise RuntimeError("test gate was not released")
        return transfer(*args)
    filing._transfer = hold
main(sys.argv[4:])
'''
        command = [sys.executable, "-c", code, str(ready), str(release)]
        args = ["file", "move", source, "04 Decisions", "--reason", "Test lock", "--vault", str(self.root),
                "--state-dir", str(self.state), "--kag-db", str(self.db)]
        with subprocess.Popen(command + ["owner", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8") as owner:
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and owner.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                before = self.tree()
                contender = subprocess.run(command + ["contender", *args], capture_output=True, text=True,
                                           encoding="utf-8", timeout=10)
                self.assertNotEqual(contender.returncode, 0)
                self.assertIn("holds the state lock", contender.stderr)
                self.assertEqual(self.tree(), before)
            finally:
                release.touch()
            stdout, stderr = owner.communicate(timeout=10)
            self.assertEqual(owner.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout)["to"], "04 Decisions/QC101 Shared.md")
        self.assertEqual(len(self.filer().list()["moves"]), 1)
