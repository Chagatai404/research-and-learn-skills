import argparse
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from runtime.kag import commands, extract, store


class KAGTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "sources"
        self.root.mkdir()
        self.db = self.base / "local" / "kag.sqlite3"
        self.parser = argparse.ArgumentParser()
        commands.add_commands(self.parser.add_subparsers(dest="cmd", required=True))

    def run_cli(self, *args):
        return commands.dispatch(self.parser.parse_args(["kag", "--kag-db", str(self.db), *args]))

    def add(self, root=None, scope="PHYS101", *options):
        return self.run_cli("sources", "add", str(root or self.root),
                            "--scope", "course", "--id", scope, *options)

    def write(self, relative, text, root=None):
        file = (root or self.root) / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def test_incremental_content_and_deleted_files(self):
        markdown = self.write("notes/concepts.md", "# Bernoulli sampling")
        self.write("exercise.txt", "Sampling exercise")
        self.write("lecture.html", "<h1>Conditional variance</h1><script>scriptmarker</script>")
        self.add()
        with patch.object(extract, "extract", wraps=extract.extract) as extractor:
            initial = self.run_cli("ingest")
            self.assertEqual((initial["new"], initial["extractions"], extractor.call_count), (3, 3, 3))
            unchanged = self.run_cli("ingest")
            self.assertEqual((unchanged["unchanged"], unchanged["extractions"], extractor.call_count),
                             (3, 0, 3))
            previous = markdown.stat()
            os.utime(markdown, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
            self.assertEqual(self.run_cli("ingest")["unchanged"], 3)
            self.assertEqual(extractor.call_count, 3)
            self.write("notes/concepts.md", "# Poisson processes and rates")
            dry_run = self.run_cli("ingest", "--dry-run")
            self.assertEqual((dry_run["changed"], dry_run["extractions"]), (1, 0))
            self.assertTrue(self.run_cli("ask", "Bernoulli")["passages"])
            edited = self.run_cli("ingest")
            self.assertEqual((edited["changed"], edited["extractions"], extractor.call_count), (1, 1, 4))
        self.assertEqual(self.run_cli("ask", "Bernoulli")["passages"], [])
        self.assertEqual(self.run_cli("ask", "Poisson")["passages"][0]["locator"], "notes/concepts.md")
        self.assertEqual(self.run_cli("ask", "variance")["passages"][0]["locator"], "lecture.html")
        self.assertEqual(self.run_cli("ask", "scriptmarker")["passages"], [])
        markdown.unlink()
        self.assertEqual(self.run_cli("ingest")["removed"], 1)
        self.assertEqual(self.run_cli("ask", "Poisson")["passages"], [])

    def test_hard_exclusions_are_never_opened(self):
        marker = "NeverReadThisMarker"
        hidden = [".env", ".env.txt", "project-secret.md", ".git/notes.md", "build/info.md",
                  ".hidden/notes.txt", "node_modules/README.md", "keys/id_rsa-notes.txt"]
        for name in hidden:
            self.write(name, marker)
        self.write("allow/.reading/notes.md", "intendedcontent")
        self.write("allow/.reading/excluded.md", marker)
        self.write("allow/.reading/program.py", marker)
        self.add(self.root, "Demo", "--include", "**/.reading/**", "--include", "*.md",
                 "--include", "*.txt", "--exclude", "excluded.md")
        with patch.object(store, "_open_regular", wraps=store._open_regular) as open_file:
            self.assertEqual(self.run_cli("ingest")["new"], 1)
            self.assertEqual(open_file.call_count, 1)
            self.assertEqual(open_file.call_args.args[0].name, "notes.md")
        self.assertNotIn(marker.encode(), self.db.read_bytes())
        self.assertEqual(self.run_cli("ask", marker)["passages"], [])

    def test_source_scope_and_cross_root_deduplication(self):
        second = self.base / "second"
        second.mkdir()
        self.write("one.md", "ortak öğrenme çözümlemesi")
        self.write("other/two.txt", "ortak öğrenme çözümlemesi", second)
        first = self.add()
        self.add(second, "STAT202")
        self.assertEqual(len(self.run_cli("sources", "list")["sources"]), 2)
        with patch.object(extract, "extract", wraps=extract.extract) as extractor:
            result = self.run_cli("ingest")
            self.assertEqual((result["new"], result["extractions"], extractor.call_count), (2, 1, 1))
        for query in ("öğrenme", "ogrenme"):
            both, = self.run_cli("ask", query)["passages"]  # identical files: one passage, two locations
            self.assertEqual(sorted([both["locator"], *both["duplicate_locators"]]), ["one.md", "other/two.txt"])
            passage, = self.run_cli("ask", query, "--scope-id", "STAT202")["passages"]
            self.assertEqual(passage["locator"], "other/two.txt")
            self.assertEqual(passage["source"], str(second.resolve()))
            self.assertEqual(passage["scope"], {"kind": "course", "id": "STAT202"})
            self.assertEqual(passage["transcription"], "text-layer")
        self.run_cli("sources", "remove", str(first["id"]))
        self.assertEqual(len(self.run_cli("ask", "ogrenme")["passages"]), 1)

    def test_database_boundary_and_unsafe_roots(self):
        unsafe = self.root / "new-state" / "kag.sqlite3"
        with self.assertRaisesRegex(ValueError, "source roots"):
            store.add_source(unsafe, self.root, "course", "Demo")
        self.assertFalse(unsafe.parent.exists())
        self.add()
        relocated = self.root / "kag.sqlite3"
        shutil.copyfile(self.db, relocated)
        with self.assertRaisesRegex(ValueError, "source roots"):
            store.ingest(relocated)
        (self.base / ".obsidian").mkdir()
        with self.assertRaisesRegex(ValueError, "vault"):
            self.run_cli("status")
        for root in (Path.home(), Path(self.root.anchor)):
            with self.assertRaisesRegex(ValueError, "filesystem root or home"):
                self.add(root)

    def test_unreadable_document_records_error_and_ingest_continues(self):
        self.write("readable.md", "normal reading")
        blocked = self.write("denied.md", "blocked reading")
        self.add()
        original = store._open_regular

        def open_regular(path, info):
            if path == blocked.resolve():
                raise PermissionError("permission denied")
            return original(path, info)

        with patch.object(store, "_open_regular", side_effect=open_regular):
            self.assertEqual(self.run_cli("ingest")["errors"], 1)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT error FROM document WHERE relpath = 'denied.md'").fetchone(),
                             ("permission denied",))
        self.assertEqual(self.run_cli("status")["documents"]["ok"], 1)

    def test_links_are_not_indexed(self):
        outside = self.write("outside.md", "linktargetmarker", self.base)
        try:
            (self.root / "link.md").symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"Cannot create fixture symlinks: {exc}")
        self.add()
        self.assertEqual(self.run_cli("ingest")["new"], 0)
        self.assertEqual(self.run_cli("ask", "linktargetmarker")["passages"], [])

    def test_missing_fts_uses_like(self):
        self.write("fallback.md", "istatistik ve öğrenme")
        class NoFTSConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql == store.FTS:
                    raise sqlite3.OperationalError("no such module: fts5")
                return super().execute(sql, parameters)

        connect = sqlite3.connect
        with patch.object(sqlite3, "connect", side_effect=lambda *a, **kw:
                          connect(*a, **kw, factory=NoFTSConnection)):
            self.add()
        self.run_cli("ingest")
        self.assertEqual(self.run_cli("status")["search"], "like")
        self.assertEqual(self.run_cli("ask", "ogrenme")["passages"][0]["locator"], "fallback.md")

    def test_notebook_indexes_markdown_and_legacy_is_unsupported(self):
        self.write("work.ipynb", '{"cells": [{"cell_type": "code", "source": ["codemarker"]},'
                   '{"cell_type": "markdown", "source": ["# Notebook notes"]}]}')
        self.write("archive.ppt", "legacy")
        self.add()
        result = self.run_cli("ingest")
        self.assertEqual((result["new"], result["unsupported"]), (2, 1))
        self.assertEqual(self.run_cli("ask", "Notebook")["passages"][0]["locator"], "work.ipynb")
        self.assertEqual(self.run_cli("ask", "codemarker")["passages"], [])
        with closing(sqlite3.connect(self.db)) as db:
            reason, = db.execute("SELECT error FROM document WHERE kind = 'ppt'").fetchone()
        self.assertEqual(reason, "install LibreOffice to convert")

    @unittest.skipUnless(shutil.which("pandoc"), "DOCX fixture requires pandoc")
    def test_pandoc_docx(self):
        subprocess.run(["pandoc", "-f", "markdown", "-o", str(self.root / "handout.docx")],
                       input=b"# Likelihood estimates\n\nMaximum likelihood fixture.", check=True, timeout=60)
        self.add()
        result = self.run_cli("ingest")
        self.assertEqual((result["new"], result["errors"], result["extractions"]), (1, 0, 1))
        self.assertEqual(self.run_cli("ask", "likelihood")["passages"][0]["locator"], "handout.docx")

    @unittest.skipUnless(shutil.which("pdftotext") and (shutil.which("lualatex") or shutil.which("typst")),
                         "PDF fixture requires pdftotext and lualatex or typst")
    def test_pdf_page_locator_and_sparse_pages(self):
        text = "This fixture has enough characters for a substantial text layer."
        if shutil.which("lualatex"):
            input_file = self.write("lecture.tex", "\\documentclass{article}\n\\begin{document}\n"
                                    "\\pagestyle{empty}\nShort\\newpage\n"
                                    f"Posterior {text}\\newpage\nBrief\n\\end{{document}}", self.base)
            command = ["lualatex", "-interaction=nonstopmode", "-halt-on-error", input_file.name]
        else:
            input_file = self.write("lecture.typ", f"Short #pagebreak() Posterior {text} "
                                    "#pagebreak() Brief", self.base)
            command = ["typst", "compile", input_file.name]
        subprocess.run(command, cwd=self.base.resolve(), check=True, capture_output=True, timeout=90)
        shutil.move(self.base / "lecture.pdf", self.root / "lecture.pdf")
        self.add()
        result = self.run_cli("ingest")
        with closing(sqlite3.connect(self.db)) as db:
            reason, = db.execute("SELECT error FROM document WHERE kind = 'pdf'").fetchone()
        self.assertEqual((result["needs_transcription"], result["errors"]), (1, 0), reason)
        state = self.run_cli("status")
        self.assertEqual((state["pages"], state["pages_needing_transcription"]), (3, 2))
        self.assertEqual(self.run_cli("ask", "Posterior")["passages"][0]["locator"], "lecture.pdf#page=2")
        self.assertEqual(self.run_cli("ask", "Short Posterior")["passages"], [])
