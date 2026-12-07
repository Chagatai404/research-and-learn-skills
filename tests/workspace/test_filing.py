"""Filing uses local scratch vaults and an external temporary journal."""

import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, suppress
from datetime import date
from pathlib import Path
from unittest.mock import patch

from runtime.documents import finenotes
from runtime.kag import store, sync
from runtime.workspace import filing, vault


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "workspace.py"
COURSE = "01 Projects/QC101 Kuantum Çalışmaları"
MATH = "01 Projects/MATH 120 Calculus"
PROJECT = "01 Projects/Énergie Études"
ILIMNI = "01 Projects/Ilimni"
COMMAND = "python scripts/workspace.py file"


def added(destination=COURSE, kind="note", scope="course", newline="\n"):
    rows = ["---", f"type: {kind}", f'{scope}: "[[{destination.rsplit("/", 1)[-1]}]]"', "---", ""]
    return newline.join(rows)


class Crash(BaseException):
    """Interrupt a transaction without entering its ordinary error handler."""


class Vault(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "Vault"
        (self.root / ".obsidian").mkdir(parents=True)
        self.state = self.base / "filing"
        self.db = self.base / "kag.sqlite3"
        self.enterContext(patch.object(filing, "HOLD_SECONDS", 0))
        self.sources = []
        self.scope(COURSE, "course", "quantum", "---\ncode: QTECH\n---\n# Quantum\n")
        self.scope(MATH, "course", "math120")
        self.scope(PROJECT, "project", "energy-study")
        self.scope(ILIMNI, "project", "ilimni")

    def scope(self, folder, kind, scope_id, main="Main note\n"):
        self.put(f"{folder}/{folder.rsplit('/', 1)[-1]}.md", main)
        self.sources.append(dict(root=str(self.root / folder), scope_kind=kind, scope_id=scope_id))

    def filer(self):
        return filing.Filing(self.root, self.state, self.sources)

    def put(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode("utf-8") if isinstance(value, str) else value)
        return path

    def get(self, relative):
        return (self.root / relative).read_bytes().decode("utf-8")

    def append(self, relative, text):
        with (self.root / relative).open("ab") as handle:
            handle.write(text.encode("utf-8"))

    def tree(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes() for path in self.root.rglob("*")
                if path.is_file() and not path.is_symlink()}

    def move(self, source, destination=f"{COURSE}/Notes", **kwargs):
        return self.filer().move(source, destination, reason="User's organizational choice", **kwargs)

    def receipts(self):
        return self.filer().list(50)["moves"]

    def targets(self, report):
        return {line.split(" -> ")[1].rsplit(" [", 1)[0] for line in report["filed"]}

    def ids(self, report):
        return {line.split(" -> ")[0]: line.rsplit("[", 1)[1][:-1] for line in report["filed"]}

    def reasons(self, report):
        return {item["path"]: item["reason"] for item in report["waiting"]}

    def undecided(self, report):
        return {item["path"]: item for item in report["undecided"]}

    def item(self, report, kind):
        return next((item for item in report.get("attention", []) if item["kind"] == kind), None)

    def sync(self, **kwargs):
        return sync.sync(self.db, vault=self.root, state_dir=self.state, **kwargs)

    def notebook(self, relative, label, background=None, image=None):
        page = {"id": "p1", "kind": "ink"}
        if background:
            page["backdrop"] = {"kind": "pdf", "path": background, "page": 0}
        if image:
            page["images"] = [{"id": "image.1", "path": image}]
        text = finenotes._encode({"pages": [page]}, f"v2+device-pages={label}")
        self.put(relative, f"# El yazısı\n\n%%goodobsidian\n{text}\n%%\n")
        parent = Path(relative).parent.as_posix()
        return f"{'' if parent == '.' else parent + '/'}Pages/{label}"

    def sidecars(self, home, rev=1, *, write_page=True, write_meta=True, device="tablet", page="p1"):
        payload = finenotes._encode({"dev": device, "page": page, "rev": rev}, "v2")
        data = finenotes._encode({"dev": device, "files": {page: {"rev": rev, "hash": finenotes._fnv(payload)}}}, "v2")
        files = f"{home}/{page}.{device}.md", f"{home}/_meta.{device}.md"
        if write_page:
            self.put(files[0], f"%%finenotes-page\n{payload}\n%%\n")
        if write_meta:
            self.put(files[1], f"%%finenotes-meta\n{data}\n%%\n")
        return files


class PlaceTests(Vault):
    def test_every_inbox_is_filed_and_other_folders_remain(self):
        self.filer().auto()
        notes = {"QC101 Root.md": f"{COURSE}/Notes/QC101 Root.md",
                 "00 Inbox/one/two/QC101 Nested.md": f"{COURSE}/Notes/QC101 Nested.md",
                 "FineNotes inbox/one/two/QC101 Second.md": f"{COURSE}/Notes/QC101 Second.md",
                 "01 Projects/QC101 Loose.md": f"{COURSE}/Notes/QC101 Loose.md"}
        for relative in notes:
            self.put(relative, "Personal note\n")
        for relative in ("Home.md", "02 Knowledge/QC101 Filed.md", "Personal/QC101 Existing.md", "90 Templates/QC101.md",
                         "99 Archive/QC101 Old.md", "99 Attachments/QC101 Image.md", "Research and Learn/QC101.md"):
            self.put(relative, "# QC101\n")
        standalone = {"Tablet Notebook/QC101 Sketch.notebook.md":
                      f"{COURSE}/Notebooks/Tablet Notebook/QC101 Sketch.notebook.md",
                      "00 Inbox/Week 3/QC101 El Yazısı.notebook.md":
                      f"{COURSE}/Notebooks/Week 3/QC101 El Yazısı.notebook.md"}
        for index, relative in enumerate(standalone):
            self.notebook(relative, f"sketch{index}")
        before = self.tree()
        preview = self.filer().auto(dry_run=True)
        self.assertEqual(self.targets(preview), set(notes.values()))
        self.assertEqual(len(preview["ready_notebooks"]), 2)
        self.assertEqual(self.tree(), before)
        report = self.filer().auto()
        self.assertEqual(self.targets(report), set(notes.values()))
        self.assertEqual({line.split(" -> ")[0] for line in report["ready_notebooks"]}, set(standalone))
        self.assertEqual(self.targets(self.filer().auto(tablet_synced=True)), set(standalone.values()))
        for source, target in notes.items():
            before[target] = added().encode() + before.pop(source)
        for source, target in standalone.items():
            before[target] = before.pop(source)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.root / "Tablet Notebook").exists())
        self.assertTrue((self.root / "00 Inbox").is_dir() and (self.root / "FineNotes inbox").is_dir())

    def test_an_older_notebook_folder_at_the_root_is_left_alone(self):
        self.notebook("Personal/QC101 Sketch.notebook.md", "old")
        time.sleep(0.05)
        self.filer().auto()  # the first use, after the notebook existed
        before = self.tree()
        report = self.filer().auto(tablet_synced=True)
        self.assertEqual((report["filed"], report.get("ready_notebooks", [])), ([], []))
        self.assertEqual(self.tree(), before)

    def test_older_root_files_are_never_touched_or_reported(self):
        old = ("README.md", "Project Inventory.md", "Ilimni - roadmap.md", "2026-01-02.md", "QC101 dashboard.md")
        for name in old:
            self.put(name, "long standing\n")
        before = self.tree()
        self.assertEqual(self.filer().auto(dry_run=True)["filed"], [])  # nothing recorded yet
        self.assertFalse(self.state.exists())
        for _ in range(2):
            report = self.filer().auto()
            self.assertEqual((report["filed"], report["undecided"], report["waiting"]), ([], [], []))
            self.append("QC101 dashboard.md", "edited later\n")
        before["QC101 dashboard.md"] += b"edited later\nedited later\n"
        self.assertEqual(self.tree(), before)
        with self.assertRaisesRegex(ValueError, "--asked"):
            self.move("QC101 dashboard.md")
        (self.root / "README.md").rename(self.root / "QC101 renamed.md")  # still the old file
        self.assertEqual(self.filer().auto()["filed"], [])
        self.put("QC101 fresh.md", "new\n")
        self.put("Fresh idea.md", "new\n")
        report = self.filer().auto()
        self.assertEqual(self.targets(report), {f"{COURSE}/Notes/QC101 fresh.md"})
        self.assertEqual(list(self.undecided(report)), ["Fresh idea.md"])

    def test_sync_stops_listing_the_root_files_that_filing_leaves_alone(self):
        self.put("Project Inventory.md", "long standing")
        self.assertEqual(self.item(self.sync(), "unfiled_notes")["names"], ["Project Inventory.md"])
        self.filer().auto()
        self.assertIsNone(self.item(self.sync(everything=True), "unfiled_notes"))
        self.put("Fresh idea.md", "new")
        self.assertEqual(self.item(self.sync(everything=True), "unfiled_notes")["names"], ["Fresh idea.md"])
        self.assertEqual(list(self.undecided(self.filer().auto())), ["Fresh idea.md"])

    def test_names_ids_headings_and_body_only_suggest(self):
        self.scope("01 Projects/AI Fundamentals", "course", "ai101")
        self.scope("01 Projects/Multiagentic Engineering", "project", "mae")
        self.scope("01 Projects/IST101 İstatistik", "course", "stats")
        self.put(f"{ILIMNI}/Repositories/ilimnilab.md", "# Overview\n")
        self.put(f"{ILIMNI}/Repositories/web.md", "---\naliases: [app, site]\n---\n# Notes\n")
        self.put(f"{PROJECT}/Repositories/Converter.md", "---\naliases:\n  - 'Dönüştürücü' # comment\n---\nPurpose\n")
        titles = ("Overview of the French Revolution", "Meeting notes", "Notes from my therapist",
                  "MAE vs RMSE for homework", "Ai Weiwei exhibition", "Phone app passwords hint",
                  "Quantum of Solace review", "Summary stats for my running log", "ilimnilab.com domain invoice",
                  "Ilimni roadmap", "QTECH Special Topics", "Dönüştürücü notes", "Did math 120 pushups",
                  "QC1010 not a course", "IST101 ve QC101 ortak")
        for title in titles:
            self.put(f"00 Inbox/{title}.md", "text\n")
        self.put("00 Inbox/Body only.md", "A note about QC101. " + "ç" * 400)
        self.put("00 Inbox/Wrong prop.md", '---\ncourse: "[[STAT303 Statistics]]"\n---\n# QC101 lab\n')
        self.put("00 Inbox/Conflict QC101.md", '---\nproject: "[[Énergie Études]]"\n---\n')
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(report["filed"], [])
        self.assertEqual(report["undecided_total"], len(titles) + 3)
        found = {}
        for offset in range(0, report["undecided_total"], 10):
            found.update(self.undecided(self.filer().auto(offset=offset)))
        self.assertEqual(len(found), len(titles) + 3)
        self.assertEqual(found["00 Inbox/Ilimni roadmap.md"]["candidates"], [f"{ILIMNI}/Notes"])
        # "Notes" heads one repository note and the alias belongs to another: both only suggest.
        self.assertEqual(found["00 Inbox/Dönüştürücü notes.md"]["candidates"], [f"{ILIMNI}/Notes", f"{PROJECT}/Notes"])
        self.assertEqual(len(found["00 Inbox/Body only.md"]["excerpt"]), 200)
        self.assertEqual(found["00 Inbox/Body only.md"]["candidates"], [f"{COURSE}/Notes"])
        self.assertEqual(found["00 Inbox/Conflict QC101.md"]["candidates"], [f"{COURSE}/Notes", f"{PROJECT}/Notes"])
        self.assertEqual(self.tree(), before)

    def test_certain_signals(self):
        (self.root / "02 Knowledge/İstatistik").mkdir(parents=True)
        cases = {"00 Inbox/qc101 lower.md": ("", f"{COURSE}/Notes"),
                 "00 Inbox/QC 101 spaced.md": ("", f"{COURSE}/Notes"),
                 "00 Inbox/MATH120 limits.md": ("", f"{MATH}/Notes"),
                 "00 Inbox/MATH 120 series.md": ("", f"{MATH}/Notes"),
                 "00 Inbox/Titled.md": ("# Énergie Études - meeting\n", f"{PROJECT}/Notes"),
                 "00 Inbox/Ilimni - plan.md": ("", f"{ILIMNI}/Notes"),
                 "00 Inbox/Prefixed.md": ("# Ilimni: launch\n", f"{ILIMNI}/Notes"),
                 "00 Inbox/Linked.md": (f'---\ncourse: "[[{COURSE}/QC101 Kuantum Çalışmaları]]"\ntype: lecture\n---\n',
                                        f"{COURSE}/Lectures"),
                 "00 Inbox/2026-12-07.md": ("Diary\n", "05 Daily"),
                 "00 Inbox/Karar.md": ("---\ntype: decision\n---\nText\n", "04 Decisions"),
                 "00 Inbox/Arxiv.md": ("---\ntype: paper\n---\nText\n", "03 Sources/Papers"),
                 "00 Inbox/Kavram.md": ("---\ntype: concept\ndomain: İstatistik # annotation\n---\n",
                                        "02 Knowledge/İstatistik"),
                 "00 Inbox/QC101 Sınav.docx": ("Synthetic Office bytes", f"{COURSE}/Sources")}
        for relative, (text, _) in cases.items():
            self.put(relative, text)
        self.put("00 Inbox/2026-02-30.md", "Not a calendar day\n")
        self.put("00 Inbox/Domain missing.md", "---\ntype: concept\ndomain: new domain\n---\n")
        report = self.filer().auto()
        self.assertEqual(self.targets(report),
                         {f"{folder}/{Path(source).name}" for source, (_, folder) in cases.items()})
        self.assertEqual(set(self.undecided(report)), {"00 Inbox/2026-02-30.md", "00 Inbox/Domain missing.md"})

    def test_a_section_heading_is_not_the_title(self):
        notes = {"00 Inbox/Weekly plan.md": "Buy milk.", "00 Inbox/Reading list.md": "Novels."}
        for relative, opening in notes.items():
            self.put(relative, chr(10).join((opening, "", "# QC101", "", "Homework", "", "# MATH120", "")))
        self.put("00 Inbox/Opens with it.md", chr(10).join(("", "# QC101 qubits", "", "Text")))
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(self.targets(report), {f"{COURSE}/Notes/Opens with it.md"})
        self.assertEqual(set(self.undecided(report)), set(notes))
        for relative in notes:
            self.assertEqual((self.root / relative).read_bytes(), before[relative])

    def test_todays_daily_note_waits_until_its_day_is_over(self):
        today, past = date.today().isoformat(), "2026-01-02"
        self.put(f"00 Inbox/{today}.md", "Still writing")
        self.put(f"00 Inbox/{past}.md", "Finished")
        report = self.filer().auto()
        self.assertEqual(self.targets(report), {f"05 Daily/{past}.md"})
        self.assertIn("still be in use", self.reasons(report)[f"00 Inbox/{today}.md"])

    def test_a_percentage_is_not_a_course_code(self):
        self.put("00 Inbox/QC 101% done.md", "Text")
        self.assertEqual(self.filer().auto()["filed"], [])

    def test_older_loose_files_in_projects_are_left_alone(self):
        self.put("01 Projects/QC101 overview.md", "long standing")
        before = self.tree()
        for _ in range(2):
            self.assertEqual(self.filer().auto()["filed"], [])
        self.assertEqual(self.tree(), before)

    def test_a_folder_name_inside_an_ordinary_title_is_only_a_candidate(self):
        name = Path(PROJECT).name
        titles = (f"{name} meeting venue", f"My {name} job interview", "About Ilimni and others")
        for title in titles:
            self.put(f"00 Inbox/{title}.md", "Text")
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(report["filed"], [])
        self.assertEqual(set(self.undecided(report)), {f"00 Inbox/{title}.md" for title in titles})
        self.assertEqual(self.undecided(report)[f"00 Inbox/{titles[0]}.md"]["candidates"], [f"{PROJECT}/Notes"])
        self.assertEqual(self.tree(), before)

    def test_latex_html_and_referenced_documents_wait_for_the_user(self):
        self.put("00 Inbox/QC101 hw.tex", "\\input{preamble}\n\\includegraphics{fig1}\n")
        self.put("00 Inbox/QC101 page.html", '<img src="QC101 page_files/a.png">')
        self.put("00 Inbox/QC101 linked.pdf", b"%PDF")
        self.put("00 Inbox/QC101 figure.pdf", b"%PDF")
        self.put("00 Inbox/QC101 free.pdf", b"%PDF")
        self.put("Reading.md", "![[QC101 linked.pdf]]\n")
        self.put("Paper/main.tex", "\\includegraphics{QC101 figure}\n")
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(self.targets(report), {f"{COURSE}/Sources/QC101 free.pdf"})
        self.assertEqual(set(self.reasons(report)), {"00 Inbox/QC101 hw.tex", "00 Inbox/QC101 page.html",
                                                     "00 Inbox/QC101 linked.pdf", "00 Inbox/QC101 figure.pdf"})
        before[f"{COURSE}/Sources/QC101 free.pdf"] = before.pop("00 Inbox/QC101 free.pdf")
        self.assertEqual(self.tree(), before)
        for source in self.reasons(report):
            with self.assertRaisesRegex(ValueError, "--asked"):
                self.move(source, f"{COURSE}/Sources")
        self.assertTrue(self.move("00 Inbox/QC101 linked.pdf", f"{COURSE}/Sources", asked=True)["id"])

    def test_name_clashes_and_explicit_moves(self):
        self.put("Existing/Note.md", "One\n")
        self.put("Outside/Note.md", "Two\n")
        before = self.tree()
        with self.assertRaisesRegex(ValueError, "--asked"):
            self.move("Outside/Note.md", name="Unique")
        with self.assertRaisesRegex(ValueError, "same name.*Existing/Note.md.*--name"):
            self.move("Outside/Note.md", asked=True)
        with self.assertRaisesRegex(ValueError, "canonical"):
            self.move("Outside/Note.md", "99 Archive", asked=True)
        self.assertEqual(self.tree(), before)
        result = self.move("Outside/Note.md", name="Unique", asked=True)
        self.assertEqual(self.filer().undo(result["id"])["status"], "undone")
        self.assertEqual(self.tree(), before)

    def test_a_rename_that_breaks_short_links_needs_the_user(self):
        self.put("00 Inbox/Draft.md", "Body\n")
        self.put("Ref.md", "[[Draft]]\n")
        with self.assertRaisesRegex(ValueError, "break these links: Ref.md: Draft"):
            self.move("00 Inbox/Draft.md", name="Final")
        self.assertEqual(self.move("00 Inbox/Draft.md", name="Final", asked=True)["broken_links"], ["Ref.md: Draft"])
        self.assertEqual(self.get("Ref.md"), "[[Draft]]\n")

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
        note.unlink()
        other = self.put("00 Inbox/QC101 Future mtime.md", "Future")
        later = time.time() + 3600
        os.utime(other, (later, later))
        self.assertIn("within 30 minutes", self.filer().auto()["waiting"][0]["reason"])


class LinkTests(Vault):
    def test_text_that_is_not_a_vault_path_link_is_never_changed(self):
        body = ("# QC101 notes\n\n"
                "Expectation: $\\mathbb{E}[X](\\omega)$ and $f \\in C[0,1](t)$.\n\n"
                "Claim.[^1] More.[^nc]\n\n"
                "[^1]: Nielsen and Chuang, p. 80\n[^nc]: See chapter two\n\n"
                "[TODO]: finish this proof\n\n"
                "Shortest path link: [Bell](Bell%20States.md) ![fig](circuit.png)\n"
                "Placeholder [later](url) [web](https://example.org/a) [abs](/02%20Knowledge/Physics/Bell%20States.md)\n")
        self.put("00 Inbox/QC101 week1.md", body)
        self.put("02 Knowledge/Physics/Bell States.md", "bell\n")
        self.put("99 Attachments/circuit.png", b"png")
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(report["waiting"], [])
        target = f"{COURSE}/Notes/QC101 week1.md"
        self.assertEqual(self.get(target), added() + body)
        self.append(target, "more\n")
        self.assertEqual(self.filer().undo(self.ids(report)["00 Inbox/QC101 week1.md"])["status"], "undone")
        before["00 Inbox/QC101 week1.md"] += b"more\n"
        self.assertEqual(self.tree(), before)

    def test_a_markdown_link_that_would_stop_working_holds_the_move(self):
        self.put("00 Inbox/QC101 out.md", "[pic](./p.png)\n")
        self.put("00 Inbox/p.png", b"x")
        self.put("00 Inbox/QC101 in.md", "target\n")
        self.put("Ref.md", "[here](00%20Inbox/QC101%20in.md#part)\n")
        self.put("00 Inbox/QC101 archived.md", "target\n")
        self.put("99 Archive/Old.md", "[[00 Inbox/QC101 archived]]\n")  # never edited, so it would break
        self.put("00 Inbox/sub/QC101 partial.md", "target\n")
        self.put("Partial.md", "[[sub/QC101 partial]]\n")
        before = self.tree()
        reasons = self.reasons(self.filer().auto())
        self.assertEqual(set(reasons), {"00 Inbox/QC101 out.md", "00 Inbox/QC101 in.md",
                                        "00 Inbox/QC101 archived.md", "00 Inbox/sub/QC101 partial.md"})
        self.assertIn("./p.png", reasons["00 Inbox/QC101 out.md"])
        self.assertIn("Ref.md", reasons["00 Inbox/QC101 in.md"])
        self.assertEqual(self.tree(), before)
        with self.assertRaisesRegex(ValueError, "break these links.*--asked"):
            self.move("00 Inbox/QC101 out.md")
        result = self.move("00 Inbox/QC101 out.md", asked=True)
        self.assertEqual(result["broken_links"], ["00 Inbox/QC101 out.md: ./p.png"])
        self.assertEqual(self.get(result["to"]), added() + "[pic](./p.png)\n")

    def test_exact_path_wiki_links_are_rewritten_and_undone_byte_for_byte(self):
        source, target = "00 Inbox/QC101 s.md", f"{COURSE}/Notes/QC101 s.md"
        old, new = source[:-3], target[:-3]
        body = ("---\nrelated:\n  - \"[[OLD]]\" # keep [[KEEP]] here\n---\n"
                "| a | b |\n|---|---|\n| [[OLD\\|al]] | ![[OLD#^b1]] |\n"
                "[[OLD.md#Heading|alias]] ![[OLD^b1]] ![[QC101 s]] [[QC101 s]]\n"
                "- item\n\n\t- nested [[OLD]]\n\n"
                "a stray ` backtick\n\nthen [[OLD]] and another ` here\n\n"
                "> [!note]\n> [[OLD]]\n\ncosts $5, see [[OLD]], not $10\n")
        untouched = ("`[[OLD]]` $[[OLD]]$ %% [[OLD]] %% <!-- [[OLD]] --> \\[[OLD]]\n\n$$\n[[OLD]]\n$$\n\n"
                     "```md\n[[OLD]]\n```\n\ntext\n\n    [[OLD]]\n\n- list\n\n  ~~~\n\n  [[OLD]]\n  ~~~\n\n"
                     "> ```\n> [[OLD]]\n> ```\n").replace("OLD", old)
        self.put(source, "x\n^b1\n")
        self.put("Links.md", body.replace("OLD", old).replace("KEEP", old) + untouched)
        canvas = ('{"nodes":[{"id":"1","type":"file","file":"' + source + '", "subpath":"#H"},'
                  '{"id":"2","type":"text","text":"file: \\"' + source + '\\""}],\n\t"edges":[]}')
        self.put("Map.canvas", canvas)
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual(self.get("Links.md"), body.replace("OLD", new).replace("KEEP", old) + untouched)
        self.assertEqual(self.get("Map.canvas"), canvas.replace('"file":"' + source, '"file":"' + target))
        self.filer().undo(self.ids(report)[source])
        self.assertEqual(self.tree(), before)

    def test_randomized_notes_change_only_where_allowed_and_undo_restores_them(self):
        """The generator writes both the note and its expected bytes; it never asks filing what a link is."""
        random_ = random.Random(20261207)
        count = 30
        old = [f"00 Inbox/QC101 n{i}" for i in range(count)]
        new = [f"{COURSE}/Notes/QC101 n{i}" for i in range(count)]
        self.put("02 Knowledge/D/Unique fact.md", "fact\n")
        # `{L}` is a real link target and follows the move; `{S}` must stay exactly as written.
        linked = ["See [[{L}]].", "![[{L}.md]]", "[[{L}#Heading]] and [[{L}#^abc|alias]]",
                  "| h | i |\n|---|---|\n| [[{L}\\|cell]] | ![[{L}^abc]] |", "> [!tip] Title\n> [[{L}]]",
                  "- item\n\n    continued [[{L}]]", "Claim.[^{n}]\n\n[^{n}]: from [[{L}]], p. 80",
                  "It costs $5, see [[{L}]], not $10.", "a stray ` mark\n\n[[{L}]] and ` again"]
        other = ["$\\mathbb{{E}}[X](\\omega)$ with $f \\in C[0,1](t)$", "$$\n[[{S}]]\n\n[a](b)\n$$", "$[[{S}]]$ math",
                 "`[[{S}]]` and ``a ` [[{S}]]``", "```python\nx = '[[{S}]]'\n\n[y]: z\n```", "~~~\n[[{S}]]\n~~~",
                 "> ```\n> [[{S}]]\n> ```", "Code:\n\n    [[{S}]]\n    [md](./nothing)", "%% [[{S}]] %%",
                 "<!--\n[[{S}]]\n-->", "\\[[{S}]] plain {S}.md", "[TODO]: finish this proof", "[^{n}x]: Smith, p. 3",
                 "[later](url) [web](https://example.org/{n}) <https://example.org>",
                 "[fact](Unique%20fact.md) [abs](/02%20Knowledge/D/Unique%20fact.md)", "[[Unique fact]] Türkçe İ ğ"]
        originals, expected = {}, {}
        for index in range(count + 4):
            moved = index < count
            pieces = [random_.choice(linked) for _ in range(random_.randrange(1, 5))]
            pieces += [random_.choice(other) for _ in range(random_.randrange(2, 7))]
            random_.shuffle(pieces)
            raw, wanted = [], []
            for number, piece in enumerate(pieces):
                chosen = random_.randrange(count)
                raw.append(piece.format(L=old[chosen], S=old[chosen], n=f"{index}-{number}"))
                wanted.append(piece.format(L=new[chosen], S=old[chosen], n=f"{index}-{number}"))
            newline = random_.choice(["\n", "\r\n"])
            ending = random_.choice(["\n", ""])
            front = head = ""
            if random_.random() < 0.4:
                chosen = random_.randrange(count)
                front = f'---\ntags: [a]\nrelated: "[[{old[chosen]}]]"\n---\n'
                head = f'---\ntags: [a]\nrelated: "[[{new[chosen]}]]"\n---\n'
            if moved:  # the missing rows go before the closing fence, or into a new block
                head = head[:-4] + added().split("\n", 1)[1] if head else added()
            bom = random_.choice(["", "\ufeff"])
            name = f"{old[index]}.md" if moved else f"02 Knowledge/D/k{index}.md"
            originals[name] = (bom + (front + "\n\n".join(raw) + ending).replace("\n", newline)).encode()
            target = f"{new[index]}.md" if moved else name
            expected[target] = (bom + (head + "\n\n".join(wanted) + ending).replace("\n", newline)).encode()
        for name, content in originals.items():
            self.put(name, content)
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual((report["waiting"], report["undecided"], len(report["filed"])), ([], [], count))
        after = self.tree()
        self.assertEqual({name: after[name] for name in expected}, expected)
        self.assertEqual({name: value for name, value in after.items() if name not in expected},
                         {name: value for name, value in before.items() if name not in originals})
        ids = list(self.ids(report).values())
        random_.shuffle(ids)
        for receipt in ids:
            self.assertEqual(self.filer().undo(receipt)["status"], "undone")
        self.assertEqual(self.tree(), before)


    def test_filing_a_linked_note_does_not_block_the_undo_of_the_first(self):
        for name, other in (("a", "b"), ("b", "a")):
            self.put(f"00 Inbox/QC101 {name}.md", f"[[00 Inbox/QC101 {other}]]\n")
        before = self.tree()
        ids = self.ids(self.filer().auto())
        with (self.root / COURSE / "Notes/QC101 a.md").open("ab") as handle:  # in place, after both filings
            handle.write(b"mine\n")
        for receipt in ids.values():
            self.assertEqual(self.filer().undo(receipt)["status"], "undone")
        before["00 Inbox/QC101 a.md"] += b"mine\n"
        self.assertEqual(self.tree(), before)


class ReturnedTests(Vault):
    def file_one(self, relative, text):
        self.put(relative, text)
        report = self.filer().auto()
        self.assertEqual(len(report["filed"]), 1, report)
        return next(iter(self.targets(report))), self.ids(report)[relative]

    def assertReturned(self, relative):
        journal = {path.name: path.read_bytes() for path in self.state.rglob("*.json")}
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual((report["filed"], report["waiting"]), ([], []))
        self.assertIs(self.undecided(report)[relative]["returned"], True)
        self.assertEqual(self.tree(), before)
        self.assertEqual({path.name: path.read_bytes() for path in self.state.rglob("*.json")}, journal)
        with self.assertRaisesRegex(ValueError, "came back.*--asked"):
            self.move(relative)

    def test_a_note_dragged_back_stays(self):
        source = "00 Inbox/QC101 scratch.md"
        target, _ = self.file_one(source, "mine\n")
        (self.root / target).rename(self.root / source)
        self.assertIsNone(self.item(self.sync(), "late_edits"))
        self.assertReturned(source)
        self.assertTrue(self.move(source, asked=True)["id"])

    def test_a_new_note_where_a_filed_one_was_renamed_is_asked_about(self):
        target, _ = self.file_one("00 Inbox/Untitled.md", "# QC101 qubits\n")
        (self.root / target).rename((self.root / target).with_name("QC101 Qubits.md"))
        self.put("00 Inbox/Untitled.md", "Dear diary, unrelated QC101 text\n")
        self.assertIsNone(self.item(self.sync(), "late_edits"))
        item = self.undecided(self.filer().auto())["00 Inbox/Untitled.md"]
        self.assertNotIn("returned", item)  # every new note starts with this name

    def test_copy_and_delete_then_edit_is_still_returned(self):
        source = "00 Inbox/QC101 a.md"
        target, _ = self.file_one(source, "abc\n")
        content = (self.root / target).read_bytes()
        (self.root / target).unlink()
        self.put(source, content + b"edited on tablet\n")
        self.assertReturned(source)

    def test_an_undone_note_stays_even_after_an_edit(self):
        source = "00 Inbox/QC101 undone.md"
        _, receipt = self.file_one(source, "text\n")
        self.filer().undo(receipt)
        self.append(source, "annotation\n")
        self.assertReturned(source)

    def test_long_equal_content_is_returned_under_another_name(self):
        target, _ = self.file_one("00 Inbox/QC101 long.md", "A long original sentence. " * 20)
        self.put("00 Inbox/Copy of it.md", (self.root / target).read_bytes())
        self.assertReturned("00 Inbox/Copy of it.md")

    def test_empty_and_template_notes_are_not_returned(self):
        template = "---\ntags: [lecture]\n---\n## Summary\n\n## Questions\n"
        self.file_one("00 Inbox/QC101 lecture 1.md", "")
        self.file_one("00 Inbox/MATH120 lecture 1.md", "")
        self.file_one("00 Inbox/QC101 week 2.md", template)
        self.file_one("00 Inbox/2026-12-07.md", template)


class UndoTests(Vault):
    SOURCE = "00 Inbox/QC101 n.md"

    def filed(self):
        self.put(self.SOURCE, "text\n")
        self.put("Ref.md", "[[00 Inbox/QC101 n]]\n")
        report = self.filer().auto()
        return self.ids(report)[self.SOURCE], f"{COURSE}/Notes/QC101 n.md"

    def assertRefused(self, receipt, reason):
        before = self.tree()
        result = self.filer().undo(receipt)
        self.assertEqual(result["status"], "refused")
        self.assertIn(reason, result["waiting"][0]["reason"])
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.receipts()[0]["status"], "filed")
        self.assertEqual(self.get("Ref.md"), f"[[{COURSE}/Notes/QC101 n]]\n")

    def test_a_replaced_file_keeps_its_links(self):
        receipt, target = self.filed()
        temporary = self.put("tmp.bin", self.get(target) + "tablet edit\n")
        os.replace(temporary, self.root / target)
        self.assertRefused(receipt, "different file")

    def test_a_renamed_moved_or_deleted_filed_note_keeps_its_links(self):
        receipt, target = self.filed()
        (self.root / target).rename((self.root / target).with_name("better.md"))
        self.assertRefused(receipt, "renamed, moved or deleted")

    def test_a_new_file_at_the_old_place_is_not_overwritten(self):
        receipt, _ = self.filed()
        self.put(self.SOURCE, "Newer\n")
        self.assertRefused(receipt, "another file")

    def test_edits_are_kept_and_filing_changes_reverted(self):
        receipt, target = self.filed()
        self.append(target, "Later content\n")
        self.append("Ref.md", "Later edit\n")
        result = self.filer().undo(receipt)
        self.assertEqual((result["status"], sorted(result["kept_edits"])), ("undone", [self.SOURCE, "Ref.md"]))
        self.assertEqual(self.get(self.SOURCE), "text\nLater content\n")
        self.assertEqual(self.get("Ref.md"), "[[00 Inbox/QC101 n]]\nLater edit\n")

    def test_a_property_the_user_changed_is_kept(self):
        receipt, target = self.filed()
        with (self.root / target).open("r+b") as handle:  # in place, like an editor that keeps the file
            content = handle.read().replace(b"type: note", b"type: lecture")
            handle.seek(0)
            handle.write(content)
        self.filer().undo(receipt)
        self.assertEqual(self.get(self.SOURCE), "---\ntype: lecture\n---\ntext\n")


class NotebookTests(Vault):
    def test_notebooks_move_only_after_the_tablet_is_confirmed(self):
        pdf = f"{COURSE}/Sources/Background.pdf"
        image = "00 Inbox/yerleştirilen.png"
        self.put(pdf, b"%PDF-1.7\n")
        self.put(image, b"Placed image bytes")
        first = "FineNotes inbox/Çalışma.notebook.md"
        second = "FineNotes inbox/QC101 İkinci.notebook.md"
        one, two = self.notebook(first, "one", pdf, image), self.notebook(second, "two")
        self.sidecars(one)
        self.sidecars(two)
        before = self.tree()
        report = self.filer().auto()
        self.assertEqual((report["filed"], report["waiting"]), ([], []))  # the placed image is not a question
        self.assertEqual(len(report["ready_notebooks"]), 2)
        with self.assertRaisesRegex(ValueError, "--tablet-synced"):
            self.move(first, f"{COURSE}/Notebooks", asked=True)
        self.assertEqual(self.tree(), before)
        report = self.filer().auto(tablet_synced=True)
        self.assertEqual(set(self.ids(report)), {first, second})
        expected = {path.replace("FineNotes inbox/", f"{COURSE}/Notebooks/") if path in {first, second}
                    or path.startswith((one + "/", two + "/")) else path: content for path, content in before.items()}
        self.assertEqual(self.tree(), expected)
        for receipt in self.ids(report).values():
            self.assertEqual(self.filer().undo(receipt)["status"], "undone")
        self.assertEqual(self.tree(), before)

    def test_incomplete_and_conflicting_notebooks_wait(self):
        for label, options, expected in (("missing", dict(write_page=False), "is missing"),
                                         ("pending", dict(write_meta=False), "metadata is pending"),
                                         ("conflict", {}, "different hash")):
            source = f"00 Inbox/QC101 {label}.notebook.md"
            home = self.notebook(source, label)
            _, meta = self.sidecars(home, **options)
            if label == "conflict":
                raw = finenotes._encode({"dev": "tablet", "files": {"p1": {"rev": 1, "hash": "bad"}}}, "v2")
                self.put(meta, f"%%finenotes-meta\n{raw}\n%%\n")
            before = self.tree()
            self.assertIn(expected, self.reasons(self.filer().auto(tablet_synced=True))[source])
            self.assertEqual(self.tree(), before)

    def test_referenced_assets_never_move(self):
        source = "00 Inbox/QC101 PDF.pdf"
        self.put(source, b"%PDF-1.7\n")
        self.notebook(f"{COURSE}/Notebooks/Reference.notebook.md", "reference", source)
        inside = "00 Inbox/QC101 Asset.notebook.md"
        self.put("00 Inbox/Pages/with-asset/Placed.png", b"An image inside the unit")
        self.notebook(inside, "with-asset", image="00 Inbox/Pages/with-asset/Placed.png")
        before = self.tree()
        reasons = self.reasons(self.filer().auto(tablet_synced=True))
        self.assertEqual(set(reasons), {source, inside})
        self.assertTrue(all("refers to this file by path" in reason for reason in reasons.values()))
        with self.assertRaisesRegex(ValueError, "refers.*by path"):
            self.move(source, asked=True)
        self.assertEqual(self.tree(), before)

    def test_an_asked_move_of_a_lone_notebook_does_not_nest_folders(self):
        source = f"{COURSE}/Notebooks/ink.notebook.md"
        self.sidecars(self.notebook(source, "Z"))
        result = self.move(source, f"{MATH}/Notebooks", asked=True, tablet_synced=True)
        self.assertEqual(result["to"], f"{MATH}/Notebooks/ink.notebook.md")
        domain = "02 Knowledge/Physics/drawn.notebook.md"
        self.notebook(domain, "Y")
        self.assertEqual(self.move(domain, f"{MATH}/Notebooks", asked=True, tablet_synced=True)["to"],
                         f"{MATH}/Notebooks/drawn.notebook.md")

    def test_late_tablet_pages_are_reported_and_nothing_is_merged(self):
        source = "FineNotes inbox/QC101 Offline.notebook.md"
        home = self.notebook(source, "offline")
        self.sidecars(home)
        receipt = self.move(source, f"{COURSE}/Notebooks", tablet_synced=True)["id"]
        self.put(source, "A new file at the old anchor path\n")
        self.assertIsNone(self.item(self.sync(), "late_edits"))  # an anchor alone is just a new note
        self.sidecars(home, 2)
        before = self.tree()
        item = self.item(self.sync(), "late_edits")
        self.assertEqual(item["names"], [f"{receipt}: {home}/_meta.tablet.md", f"{receipt}: {home}/p1.tablet.md"])
        self.assertIn("Both copies exist", item["detail"])
        self.assertIsNone(self.item(self.sync(accept=[item["id"]]), "late_edits"))
        self.assertIsNone(self.item(self.sync(everything=True), "late_edits"))
        self.filer().auto(tablet_synced=True)
        self.assertEqual(self.filer().undo(receipt)["status"], "refused")
        self.assertEqual(self.tree(), before)
        self.assertFalse(hasattr(filing.Filing, "reunite"))


class OutputTests(Vault):
    def test_every_result_is_reachable(self):
        for index in range(60):
            self.put(f"00 Inbox/QC101 new {index:02}.md", "fresh\n")
        for index in range(25):
            self.put(f"00 Inbox/Idea {index:02}.md", f"idea {index}\n")
        report = self.filer().auto()
        self.assertEqual((len(report["filed"]), report["remaining"] > 0), (50, True))
        report = self.filer().auto()
        self.assertEqual((len(report["filed"]), report.get("remaining")), (10, None))
        seen = []
        for offset in (0, 10, 20):
            page = self.filer().auto(offset=offset)
            self.assertEqual(page["undecided_total"], 25)
            seen += list(self.undecided(page))
        self.assertEqual(len(set(seen)), 25)
        listed = [move["id"] for offset in (0, 50) for move in self.filer().list(50, offset)["moves"]]
        self.assertEqual((len(set(listed)), self.filer().list()["total"]), (60, 60))

    def test_the_run_stops_cleanly_at_its_time_limit(self):
        for index in range(3):
            self.put(f"00 Inbox/QC101 {index}.md", "text\n")
        before = self.tree()
        with patch.object(filing, "TIME_LIMIT", 0):
            report = self.filer().auto()
        self.assertEqual((report["filed"], report["remaining"]), ([], 3))
        self.assertEqual((self.tree(), self.receipts()), (before, []))

    def test_sync_and_the_guides_mean_the_same(self):
        self.notebook("QC101 Sketch/QC101 Sketch.notebook.md", "S")
        self.put("00 Inbox/idea.md", "x\n")
        report = self.sync()
        item = self.item(report, "unfiled_notes")
        self.assertEqual(item["names"], ["00 Inbox/idea.md", "QC101 Sketch/QC101 Sketch.notebook.md"])
        self.assertIsNone(self.item(report, "vault_areas_not_indexed"))
        command = f"`{COMMAND} auto`"
        self.assertIn(command, item["action"])
        references = SCRIPT.parents[1] / "references"
        self.assertIn(command, (references / "session-start.md").read_text(encoding="utf-8"))
        guide = (references / "vault-structure.md").read_text(encoding="utf-8")
        for word in ("undecided", "waiting", "ready_notebooks", "returned", "--tablet-synced", f"{COMMAND} undo ID"):
            self.assertIn(word, guide)


class RecoveryTests(Vault):
    def test_a_change_immediately_before_the_move_changes_nothing(self):
        source = "00 Inbox/QC101 Recheck.md"
        self.put(source, "Old bytes\n")
        mkdir = filing.Filing._mkdir

        def changed(filer, path, record):
            mkdir(filer, path, record)
            self.put(source, "Concurrent learner change\n")

        with patch.object(filing.Filing, "_mkdir", changed):
            with self.assertRaisesRegex(ValueError, "source unit changed.*Nothing was changed"):
                self.move(source)
        self.assertEqual(self.receipts()[0]["status"], "cancelled")
        self.assertEqual(self.get(source), "Concurrent learner change\n")
        self.assertEqual(len(self.filer().auto()["filed"]), 1)

    def test_sync_names_the_command_and_auto_files_after_a_crash(self):
        source = "00 Inbox/QC101 n.md"
        self.put(source, "text\n")
        with patch.object(filing, "_transfer", side_effect=Crash), self.assertRaises(Crash):
            self.filer().auto()
        receipt = self.receipts()[0]["id"]
        item = self.item(self.sync(), "unfinished_filing")
        self.assertEqual(item["names"], [f"{COMMAND} undo {receipt} ({source})"])
        self.assertIsNotNone(self.item(self.sync(), "unfinished_filing"))  # urgent: repeated until settled
        with suppress(ValueError):  # accepting an urgent item may be refused outright
            self.sync(accept=[item["id"]])
        self.assertIsNotNone(self.item(self.sync(), "unfinished_filing"))
        with self.assertRaisesRegex(ValueError, f"unfinished.*{receipt}"):
            self.move(source)
        self.assertIn(receipt, self.reasons(self.filer().auto(dry_run=True))[source])
        report = self.filer().auto()
        self.assertEqual((len(report["recovered"]), len(report["filed"])), (1, 1))
        self.assertIsNone(self.item(self.sync(), "unfinished_filing"))

    def test_an_unfinished_filing_whose_files_the_user_removed_can_be_closed(self):
        source = "00 Inbox/QC101 gone.md"
        self.put(source, "text\n")
        with patch.object(filing, "_transfer", side_effect=Crash), self.assertRaises(Crash):
            self.filer().auto()
        (self.root / source).unlink()
        self.assertEqual(self.filer().undo(self.receipts()[0]["id"])["status"], "cancelled")
        self.assertIsNone(self.item(self.sync(), "unfinished_filing"))

    def interrupted(self, location, *, undoing, step=None, settle="undo"):
        """Move or undo a notebook with sidecars and a backlink, stopping after the given step."""
        source, destination = "00 Inbox/Own/Notes.notebook.md", "04 Decisions"
        self.root, self.state = location / "Vault", location / "State"
        (self.root / ".obsidian").mkdir(parents=True)
        files = [source, *self.sidecars(self.notebook(source, "recovery"))]
        self.put("Backlink.md", "[[00 Inbox/Own/Notes.notebook]]\n")
        before, events, armed = self.tree(), [], [False]

        def intercept(original, event, *, move_link=False):
            def instrumented(*args, **kwargs):
                result = original(*args, **kwargs)
                if armed[0] and (not move_link or "src_dir_fd" in kwargs):
                    events.append(event)
                    if len(events) == step:
                        raise Crash(event)
                return result
            return instrumented

        filer = filing.Filing(self.root, self.state)

        def move():
            return filer.move(source, destination, reason="Recovery", tablet_synced=True)

        receipt = move()["id"] if undoing else None
        with ExitStack() as stack:
            for module, method in ((vault, "write"), (filing, "make_dirs"), (filing, "_transfer"),
                                   (filing, "_replace_edit"), (Path, "rmdir")):
                stack.enter_context(patch.object(module, method, intercept(getattr(module, method), method)))
            if os.name != "nt":
                stack.enter_context(patch.object(os, "link", intercept(os.link, "link", move_link=True)))
            armed[0] = True
            operation = (lambda: filer.undo(receipt)) if undoing else move
            if step is None:
                operation()
                return events
            with self.assertRaises(Crash):
                operation()
        for relative in files:
            moved = relative.replace("00 Inbox/Own/", f"{destination}/Own/")
            self.assertTrue((self.root / relative).is_file() or (self.root / moved).is_file())
        journal = filer.list()["moves"]
        pending = [entry["id"] for entry in journal if entry["status"] in {"prepared", "undoing"}]
        self.assertEqual(list(filing.unfinished(self.root, self.state)), pending)
        if settle == "auto":
            filer.auto(tablet_synced=True)
        if journal and filer.list()["moves"][0]["status"] not in {"undone", "cancelled"}:
            self.assertIn(filer.undo(journal[0]["id"])["status"], {"undone", "cancelled"})
        self.assertEqual(filing.unfinished(self.root, self.state), {})
        self.assertEqual(self.tree(), before)
        return events

    def test_every_step_of_a_move_and_of_an_undo_can_be_interrupted(self):
        original = self.root, self.state
        self.addCleanup(lambda: (setattr(self, "root", original[0]), setattr(self, "state", original[1])))
        for undoing in (False, True):
            events = self.interrupted(self.base / f"Baseline{undoing:d}", undoing=undoing)
            self.assertLessEqual({"write", "_transfer", "rmdir"}, set(events))
            for index, event in enumerate(events, 1):
                for settle in ("undo", "auto"):
                    with self.subTest(undoing=undoing, step=index, event=event, settle=settle):
                        self.interrupted(self.base / f"{undoing:d}-{index}-{settle}", undoing=undoing,
                                         step=index, settle=settle)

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
        self.assertEqual(self.filer().undo(self.receipts()[0]["id"])["status"], "cancelled")
        self.assertEqual(self.tree(), before)


class CommandTests(Vault):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args, "--kag-db", str(self.db),
                               "--state-dir", str(self.state)], capture_output=True, text=True, encoding="utf-8")

    def test_cli_resolves_the_same_vault_as_sync(self):
        store.add_source(self.db, self.root / COURSE, "course", "quantum")
        synced = self.run_cli("sync", "--vault", str(self.root))
        self.assertEqual(Path(json.loads(synced.stdout)["vault"]), self.root)
        self.put("00 Inbox/QC101 Preview.md", "A note")
        # The child process keeps the real 30-minute hold.
        preview = json.loads(self.run_cli("file", "auto", "--dry-run", "--offset", "0").stdout)
        self.assertIn("30 minutes", preview["waiting"][0]["reason"])
        receipt = self.move("00 Inbox/QC101 Preview.md")["id"]
        listed = json.loads(self.run_cli("file", "list", "--limit", "1", "--offset", "0").stdout)
        self.assertEqual(listed["moves"][0]["id"], receipt)
        self.assertEqual(json.loads(self.run_cli("file", "undo", receipt).stdout)["status"], "undone")
        self.assertNotEqual(self.run_cli("file", "reunite", receipt).returncode, 0)

    def test_a_note_the_user_accepted_in_sync_is_not_filed(self):
        store.add_source(self.db, self.root / COURSE, "course", "quantum")
        self.put("00 Inbox/QC101 stays here.md", "On purpose")
        item = self.item(self.sync(), "unfiled_notes")
        self.sync(accept=[item["id"]])
        self.put("00 Inbox/QC101 new.md", "Not seen yet")
        args = argparse.Namespace(vault=self.root, kag_db=self.db, state_dir=self.state, action="auto",
                                  dry_run=False, tablet_synced=False, offset=0)
        self.assertEqual(self.targets(filing.dispatch(args)), {f"{COURSE}/Notes/QC101 new.md"})
        self.assertTrue((self.root / "00 Inbox/QC101 stays here.md").is_file())

    def test_undo_survives_renaming_the_vault(self):
        store.add_source(self.db, self.root / COURSE, "course", "quantum")
        self.put("00 Inbox/QC101 idea.md", "Text")
        self.sync()
        receipt = self.move("00 Inbox/QC101 idea.md")["id"]
        self.sync()
        renamed = self.base / "Renamed Vault"
        self.root.rename(renamed)
        self.assertEqual(Path(sync.sync(self.db, state_dir=self.state)["vault"]), renamed)
        self.assertEqual(filing.Filing(renamed, self.state).undo(receipt)["status"], "undone")
        self.assertTrue((renamed / "00 Inbox/QC101 idea.md").is_file())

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
                self.assertEqual(filing.unfinished(self.root, self.state), {})  # still running, not unfinished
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
        self.assertEqual(len(self.receipts()), 1)


if __name__ == "__main__":
    unittest.main()
