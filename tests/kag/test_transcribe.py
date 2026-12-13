import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from runtime.documents import finenotes
from runtime.kag import queue, store, transcribe


def _make_scan(path, color="1 0 0"):
    content = f"{color} rg 0 0 120 90 re f".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 120 90] /Contents 4 0 R >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
    start = len(data)
    data.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    path.write_bytes(data)


def _write_payload(path, block, payload, label="v2"):
    encoded = finenotes._encode(payload, label)
    path.write_text(f"%%{block}\n{encoded}\n%%\n", encoding="utf-8")
    return finenotes._fnv(encoded)


class TranscriptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "source"
        self.root.mkdir()
        self.db = self.base / "state" / "kag.sqlite3"
        self.transcription_dir = self.base / "batches"
        default = patch.object(transcribe, "TRANSCRIBE_DIR", self.transcription_dir)
        default.start()
        self.addCleanup(default.stop)
        self.submission = self.base / "submission.json"

    def export(self, **kwargs):
        result = transcribe.next_batch(self.db, **kwargs)
        directory = Path(result["directory"])
        self.assertEqual(json.loads((directory / "batch.json").read_text(encoding="utf-8")),
                         result["batch"])
        for page in result["batch"]:
            self.assertTrue((directory / page["image"]).read_bytes().startswith(b"\x89PNG"))
        return directory, result["batch"]

    def submit(self, entries, **kwargs):
        self.submission.write_text(json.dumps(entries), encoding="utf-8")
        return transcribe.submit(self.db, self.submission, "fixture-vision", **kwargs)

    @staticmethod
    def row(page, text, confidence="medium", blank=False):
        return {"page_key": page["page_key"], "text": text, "confidence": confidence, "blank": blank}

    @unittest.skipUnless(shutil.which("pdftoppm") and shutil.which("pdftotext"),
                         "Scan fixture requires pdftoppm and pdftotext")
    def test_export_submit_search_revise_and_verify_duplicate_scan(self):
        scan = self.root / "lesson.pdf"
        _make_scan(scan)
        copies = self.base / "copies"
        copies.mkdir()
        shutil.copyfile(scan, copies / "duplicate.pdf")
        store.add_source(self.db, self.root, "course", "first")
        store.add_source(self.db, copies, "project", "second")
        self.assertEqual(store.ingest(self.db)["extractions"], 1)
        self.assertEqual(transcribe.status(self.db)["pending"], 2)
        directory, batch = self.export()
        self.assertEqual(len(batch), 1)
        self.assertEqual(directory.parent, self.transcription_dir)
        page, = batch
        self.assertEqual(page["locator"], "duplicate.pdf#page=1")
        row = dict(self.row(page, r"Gaussian derivation $x^2$"), lease=page["lease"])
        unknown = {**row, "page_key": "0" * 64}
        with self.assertRaisesRegex(ValueError, "Unknown"):
            self.submit([row, unknown])
        self.assertEqual(transcribe.status(self.db)["pending"], 2)
        self.assertEqual(self.submit([row]), {"submitted": 1, "unchanged": 0})
        self.assertEqual(self.submit([row]), {"submitted": 0, "unchanged": 1})
        hits = store.ask(self.db, "Gaussian")["passages"]
        hit, = hits  # the duplicate scan is the same document: one passage, the other location listed
        self.assertEqual(sorted([hit["locator"], *hit["duplicate_locators"]]),
                         ["duplicate.pdf#page=1", "lesson.pdf#page=1"])
        self.assertEqual({store.ask(self.db, "Gaussian", scope_id=scope)["passages"][0]["locator"]
                          for scope in ("first", "second")}, {"lesson.pdf#page=1", "duplicate.pdf#page=1"})
        self.assertTrue(all(hit["transcription"] == "machine, unverified" for hit in hits))
        self.assertTrue(all(hit["confidence"] == "medium" for hit in hits))
        self.assertEqual([(s["scope_id"], s["done"]) for s in transcribe.status(self.db)["scopes"]],
                         [("first", 1), ("second", 1)])
        transcribe.verify(self.db, page["page_key"])
        hit, = store.ask(self.db, "Gaussian", scope_id="first")["passages"]
        self.assertEqual(hit["transcription"], "verified")
        replacement = self.row(page, "Bayesian derivation", confidence="low")
        with self.assertRaisesRegex(ValueError, "verified"):
            self.submit([replacement])
        with self.assertRaisesRegex(ValueError, "verified"):
            self.submit([replacement], replace=True)
        self.submit([replacement], replace=True, replace_verified=True)
        hit, = store.ask(self.db, "Bayesian", scope_id="first")["passages"]
        self.assertEqual((hit["transcription"], hit["confidence"]), ("machine, unverified", "low"))
        self.assertEqual(store.ask(self.db, "Gaussian")["passages"], [])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT text, verified FROM transcript ORDER BY id").fetchall(),
                             [(r"Gaussian derivation $x^2$", 1), ("Bayesian derivation", 0)])
        self.assertEqual(store.ingest(self.db)["extractions"], 0)
        late = self.base / "late"
        late.mkdir()
        shutil.copyfile(scan, late / "late.pdf")
        store.add_source(self.db, late, "project", "late")
        self.assertEqual(store.ingest(self.db)["extractions"], 0)
        self.assertEqual(transcribe.status(self.db)["done"], 3)
        hit, = store.ask(self.db, "Bayesian")["passages"]  # three identical scans: one passage
        self.assertEqual(len(hit["duplicate_locators"]), 2)
        _make_scan(scan, "0 0 0")
        store.ingest(self.db)
        self.assertEqual(transcribe.status(self.db)["pending"], 1)
        self.assertEqual(store.ask(self.db, "Bayesian", scope_id="first")["passages"], [])
        self.assertEqual(transcribe.next_batch(self.db, scope_id="second")["batch"], [])
        _, changed = self.export(scope_id="first", limit=1)
        self.assertNotEqual(changed[0]["page_key"], page["page_key"])
        self.submit([self.row(changed[0], "", blank=True)])
        self.assertEqual(transcribe.status(self.db)["pending"], 0)
        store.remove_source(self.db, str(copies))
        self.assertEqual(len(store.ask(self.db, "Bayesian")["passages"]), 1)

    @unittest.skipUnless(shutil.which("pdftoppm") and importlib.util.find_spec("PIL"),
                         "FineNotes backdrop compositing requires pdftoppm and Pillow")
    def test_finenotes_sidecar_edit_only_invalidates_that_page(self):
        from PIL import Image

        _make_scan(self.root / "red.pdf")
        notebook = self.root / "Notebook"
        sidecars = notebook / "Pages" / "fixture"
        sidecars.mkdir(parents=True)
        note = notebook / "journal.notebook.md"
        geometry = {"width": 120, "height": 90}
        backdrop = {"kind": "pdf", "path": "red.pdf", "page": 0}
        stub = [{"id": f"p{number}", "geometry": geometry, "backdrop": backdrop} for number in (1, 2, 3)]
        _write_payload(note, "goodobsidian", {"pages": stub}, "v2+device-pages=fixture")
        os.utime(note, (time.time() - 3600,) * 2)
        file_hashes = {}

        def write_ink(number, revision):
            ident = f"p{number}"
            stroke = {"id": f"stroke{number}", "d": f"tablet.{revision}", "color": "#00ff00",
                      "size": 10, "pts": [6000 + 1000 * (number - 1), 4000 + 200 * revision, 255]}
            checksum = _write_payload(sidecars / f"{ident}.tablet.md", "finenotes-page",
                                      {"page": ident, "dev": "tablet", "rev": revision,
                                       "vv": {"tablet": revision}, "strokes": [stroke]})
            file_hashes[ident] = {"rev": revision, "hash": checksum}
            _write_payload(sidecars / "_meta.tablet.md", "finenotes-meta",
                           {"dev": "tablet", "files": file_hashes, "pages": []})

        write_ink(1, 1)
        write_ink(2, 1)
        store.add_source(self.db, self.root, "knowledge", "ink", exclude=["red.pdf"])
        self.assertEqual(store.ingest(self.db)["new"], 1)
        def wait_for_quiet():
            self.assertEqual(queue.plan(self.db, "ink")["pages"], [])
            self.assertGreater(queue.plan(self.db, "ink")["remaining"], 0)
            for sidecar in sidecars.iterdir():
                os.utime(sidecar, (time.time() - 3600,) * 2)
            store.ingest(self.db)

        wait_for_quiet()
        directory, pages = self.export(scope_id="ink")
        self.assertEqual([page["locator"] for page in pages],
                         ["Notebook/journal.notebook.md#page=1", "Notebook/journal.notebook.md#page=2"])
        with Image.open(directory / pages[0]["image"]) as page_image:
            self.assertEqual(page_image.getpixel((30, 30)), (255, 0, 0))
            self.assertEqual(page_image.getpixel((512, 358)), (0, 255, 0))
        single = queue.page(self.db, "Notebook/journal.notebook.md#page=3")
        self.assertFalse(single["submittable"])
        with Image.open(Path(single["directory"]) / single["image"]) as backdrop_image:
            self.assertEqual(backdrop_image.getpixel((30, 30)), (255, 0, 0))
        self.submit([self.row(pages[0], "First page theorem"), self.row(pages[1], "Stable second page")])
        self.assertEqual(store.ingest(self.db)["unchanged"], 1)
        write_ink(1, 2)
        self.assertEqual(store.ingest(self.db)["changed"], 1)
        wait_for_quiet()
        _, changed = self.export(scope_id="ink")
        self.assertEqual([page["locator"] for page in changed], ["Notebook/journal.notebook.md#page=1"])
        self.assertNotEqual(changed[0]["page_key"], pages[0]["page_key"])
        hit, = store.ask(self.db, "Stable")["passages"]
        self.assertEqual(hit["locator"], pages[1]["locator"])
        self.assertEqual(store.ask(self.db, "theorem")["passages"], [])

    def test_refuses_export_in_source_or_vault(self):
        store.add_source(self.db, self.root, "course", "first")
        vault = self.base / "vault"
        (vault / ".obsidian").mkdir(parents=True)
        for folder in (self.root / "images", vault / "images"):
            with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, "Transcription output"):
                transcribe.next_batch(self.db, out=folder)
            self.assertFalse(folder.exists())

    @unittest.skipUnless(shutil.which("pdftoppm"), "K1 migration fixture requires pdftoppm")
    def test_exports_existing_k1_scan_without_reingesting(self):
        scan = self.root / "existing.pdf"
        _make_scan(scan)
        self.db.parent.mkdir()
        with closing(sqlite3.connect(self.db)) as db, db:
            for statement in store.SCHEMA:
                db.execute(statement)
            db.execute(store.FALLBACK)
            db.execute("INSERT INTO source VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (1, str(self.root), "course", "old", "[]", "[]", "now"))
            digest = hashlib.sha256(scan.read_bytes()).hexdigest()
            db.execute("INSERT INTO document(id, source, relpath, kind, sha256, mtime, size, pages, status, extractor, error, indexed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (1, 1, scan.name, "pdf", digest, 0, 0, 1, "needs_transcription", "pdftotext", None, "now"))
            db.execute("INSERT INTO page VALUES (1, 1, 0, 1)")
        self.assertEqual(transcribe.status(self.db)["pending"], 1)
        custom = self.base / "custom"
        custom.mkdir()
        directory, batch = self.export(out=custom, holder="fixture")
        self.assertEqual(directory, custom)
        with store.connect(self.db, write=True) as db:
            db.execute("UPDATE transcribe_claim SET expires='2000-01-01T00:00:00+00:00'")
        with self.assertRaisesRegex(FileExistsError, "already exists"):
            transcribe.next_batch(self.db, out=custom, holder="fixture")
        self.submit([self.row(batch[0], "Existing scan")])
        self.assertEqual(store.ask(self.db, "existing")["passages"][0]["locator"], "existing.pdf#page=1")

    def test_submission_validation_precedes_mutation(self):
        key = {"page_key": "a" * 64}
        bad = (self.row(key, ""), self.row(key, "blank?", blank=True),
               self.row(key, "x" * (transcribe.MAX_TEXT_BYTES + 1)), self.row(key, "x", confidence="maybe"))
        for row in bad:
            with self.subTest(case=list(row)[:1]), self.assertRaises(ValueError):
                self.submit([row])
        self.assertFalse(self.db.exists())
