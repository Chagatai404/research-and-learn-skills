import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.contracts import payload_hash
from runtime.documents import _limits, _paths, finenotes, snapshot, worksheet
from tests.documents.test_worksheet import SPEC


def payload(data, label="v2"):
    compressor = zlib.compressobj(wbits=-15)
    content = compressor.compress(json.dumps(data).encode()) + compressor.flush()
    return label + ":" + base64.b64encode(content).decode()


def sidecar(path, kind, data):
    encoded = payload(data)
    path.write_text(f"%%finenotes-{kind}\n{encoded}\n%%\n", encoding="utf-8")
    result = 0xcbf29ce484222325
    for byte in encoded.encode():
        result = ((result ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return f"{result:016x}"


def write_pdf(path, rgb):
    stream = f"{rgb} rg 0 0 100 100 re f".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Resources << >> /Contents 4 0 R >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    path.write_bytes(data)


class FineNotesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.pdf = self.vault / "sheet.pdf"
        self.pdf.write_bytes(b"%PDF-1.7\nSynthetic local fixture")
        files = finenotes.create_notebook(self.vault, "Exercise", "sheet.pdf", 2, "Kinematics")
        self.assertEqual(files, ["Exercise/Exercise.notebook.md"])
        self.note = self.vault / files[0]
        label = self.note.read_text(encoding="utf-8").split("v2+device-pages=", 1)[1].split(":", 1)[0]
        self.devices = self.note.parent / "Pages" / label

    def test_snapshot_verifies_approved_input(self):
        approved = hashlib.sha256(self.pdf.read_bytes()).hexdigest()
        self.pdf.write_bytes(b"%PDF-replacement")
        dest = self.root / "stale"
        with self.assertRaisesRegex(ValueError, "expected|approved"):
            snapshot.take(self.vault, "Exercise", dest, expected={"sheet.pdf": approved}, images=False)
        self.assertFalse(dest.exists())

    def test_newer_sidecar_awaits_metadata(self):
        self.devices.mkdir(parents=True)
        sidecar(self.devices / "_meta.tablet.md", "meta",
                {"dev": "tablet", "pages": [], "files": {"p1": {"rev": 1, "hash": "old"}}})
        path = self.devices / "p1.tablet.md"
        sidecar(path, "page", {"dev": "tablet", "page": "p1", "rev": 2})
        status = snapshot.status(self.vault, "Exercise")
        self.assertEqual(status["awaiting_metadata"], [path.relative_to(self.vault).as_posix()])
        self.assertEqual(status["conflict_files"], [])
        with self.assertRaisesRegex(ValueError, "wait for sync"):
            snapshot.take(self.vault, "Exercise", self.root / "stale", images=False)
        for revision in (2, 3):
            sidecar(self.devices / "_meta.tablet.md", "meta",
                    {"dev": "tablet", "files": {"p1": {"rev": revision, "hash": "different"}}})
            status = snapshot.status(self.vault, "Exercise")
            self.assertEqual(status["awaiting_metadata"], [])
            self.assertTrue(status["conflict_files"])

    def test_budgets_reject_large_input(self):
        for module, name, value, message in [
            (finenotes, "MAX_NOTE_FILE_BYTES", 30, "FineNotes file bytes"),
            (finenotes, "MAX_INFLATED_BYTES", 30, "Inflated bytes"),
            (finenotes, "MAX_PAGES", 1, "Pages per notebook"),
            (_limits, "MAX_CAPTURE_BYTES", 400, "Notebook capture"),
        ]:
            with self.subTest(budget=name), patch.object(module, name, value), self.assertRaisesRegex(ValueError, message):
                snapshot.status(self.vault, "Exercise")
        self.devices.mkdir(parents=True)
        (self.devices / "p1.tablet.md").write_bytes(b"a" * 2048)
        with patch.object(finenotes, "MAX_NOTE_FILE_BYTES", 1024):
            with self.assertRaisesRegex(ValueError, "FineNotes file bytes"):
                finenotes.read_notebook(self.vault, "Exercise")

    def test_budgets_reject_large_render(self):
        page = {"geometry": {"width": 1000, "height": 2000},
                "strokes": [{"pts": [0, 0, 0.5]}, {"pts": [1, 1, 0.5]}]}
        for name, value, message in [
            ("MAX_STROKES_PER_PAGE", 1, "Strokes"),
            ("MAX_POINTS_PER_PAGE", 1, "Points"),
            ("MAX_PIXELS_PER_PAGE", 1000, "Rendered page pixels"),
        ]:
            with self.subTest(budget=name), patch.object(finenotes, name, value), self.assertRaisesRegex(ValueError, message):
                finenotes.render_page_svg(page, 1024)

    def test_causal_edit_can_supersede_the_original_device(self):
        self.devices.mkdir(parents=True)
        original = {"id": "tablet.1", "d": "tablet.1", "pts": [1, 2, 128], "color": "#123"}
        sidecar(self.devices / "p1.tablet.md", "page",
                {"dev": "tablet", "page": "p1", "rev": 1, "vv": {"tablet": 1}, "strokes": [original]})
        for vector, expected in [({"desk": 2}, "#123"), ({"desk": 2, "tablet": 1}, "#456")]:
            sidecar(self.devices / "p1.desk.md", "page",
                    {"dev": "desk", "page": "p1", "rev": 1, "vv": vector,
                     "strokes": [{**original, "d": "desk.2", "color": "#456"}]})
            strokes = finenotes.read_notebook(self.vault, "Exercise")["pages"][0]["strokes"]
            self.assertEqual([stroke["color"] for stroke in strokes], [expected])

    def _two_pdf_backdrops(self):
        write_pdf(self.pdf, "1 0 0")
        write_pdf(self.vault / "blue.pdf", "0 0 1")
        pages = [
            {"id": ident, "backdrop": {"kind": "pdf", "path": path, "page": 0},
             "strokes": [{"id": "pen", "pts": [30000, 40000, 128], "color": "#ffffff", "size": 10}]}
            for ident, path in [("red", "sheet.pdf"), ("blue", "blue.pdf")]
        ]
        body = payload({"pages": pages})
        self.note.write_text(f"# Two PDFs\n\n%%goodobsidian\n{body}\n%%\n", encoding="utf-8")

    def test_composite_hashes_and_asset_scoped_rasters(self):
        if not shutil.which("pdftoppm"):
            self.skipTest("pdftoppm is unavailable")
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is unavailable")
        self._two_pdf_backdrops()
        dest = self.root / "frozen"
        approved = hashlib.sha256(self.pdf.read_bytes()).hexdigest()
        manifest = snapshot.take(self.vault, "Exercise", dest, expected={"sheet.pdf": approved})
        self.assertEqual(manifest["hash"], payload_hash(
            {key: value for key, value in manifest.items() if key not in {"hash", "created"}}))
        self.assertEqual([row["page"] for row in manifest["images"]], [1, 2])
        for row, color in zip(manifest["images"], [(255, 0, 0), (0, 0, 255)], strict=True):
            image = dest / row["file"]
            self.assertEqual(row["sha256"], hashlib.sha256(image.read_bytes()).hexdigest())
            with Image.open(image) as composed:
                self.assertEqual(composed.getpixel((6, 6)), color)
                self.assertEqual(composed.getpixel((300, 400)), (255, 255, 255))
        self.assertFalse(list(dest.glob(".rl-stage-*")))

        # A later renderer error after one PNG was staged must leave no published path.
        raster = snapshot._rasterize
        def fail_blue(binary, source, number, target):
            if source.name == "blue.pdf":
                raise subprocess.CalledProcessError(1, [binary])
            return raster(binary, source, number, target)
        with patch.object(snapshot, "_rasterize", side_effect=fail_blue):
            with self.assertRaisesRegex(ValueError, "Could not rasterize"):
                snapshot.take(self.vault, "Exercise", self.root / "failed")
        self.assertFalse((self.root / "failed").exists())
        self.assertFalse(list(self.root.glob(".rl-stage-*")))

    def test_missing_renderer_records_reason(self):
        with patch.object(snapshot.shutil, "which", return_value=None):
            out = snapshot.take(self.vault, "Exercise", self.root / "no-renderer")
        self.assertEqual(out["images"], [])
        self.assertRegex(out["images_unavailable"], "Pillow|pdftoppm")

    def test_snapshot_is_repeatable_and_page_hashes_are_local(self):
        base = finenotes.read_notebook(self.vault, "Exercise")
        self.assertEqual(base["title"], "Kinematics")
        self.assertEqual(base["pages"][1]["backdrop"], {"kind": "pdf", "path": "sheet.pdf", "page": 1})
        initial = snapshot.take(self.vault, "Exercise", self.root / "initial", images=False)
        again = snapshot.take(self.vault, "Exercise", self.root / "again", images=False)
        self.assertEqual(initial["hash"], again["hash"])
        self.assertEqual(snapshot.status(self.vault, "Exercise")["revision"], initial["revision"])
        self.assertEqual((self.root / "initial" / "vault" / "sheet.pdf").read_bytes(),
                         self.pdf.read_bytes())
        self.devices.mkdir(parents=True)
        colour = "#102030"
        page = {"dev": "tablet", "page": "p1", "rev": 4, "vv": {"tablet": 1},
                "strokes": [{"id": "tablet.1", "d": "tablet.1", "color": colour,
                             "size": 3, "tool": "pen", "pts": [500, 1400, 255, 1300, 3500, 128]}],
                "extra_field": "ignored", "tomb": []}
        digest = sidecar(self.devices / "p1.tablet.md", "page", page)
        meta = {"dev": "tablet", "pages": [], "files": {"p1": {"rev": 4, "hash": digest}}}
        sidecar(self.devices / "_meta.tablet.md", "meta", meta)
        read = finenotes.read_notebook(self.vault, "Exercise")
        self.assertEqual(read["warnings"], [])
        first = read["pages"][0]
        self.assertEqual(first["strokes"][0]["pts"][:3], [5, 14, 1])
        svg = finenotes.render_page_svg(first, 300)
        ET.fromstring(svg)
        self.assertIn(colour, svg)
        updated = snapshot.take(self.vault, "Exercise", self.root / "updated", images=False)
        self.assertNotEqual(initial["hash"], updated["hash"])
        self.assertNotEqual(initial["pages"][0]["sha256"], updated["pages"][0]["sha256"])
        self.assertEqual(initial["pages"][1]["sha256"], updated["pages"][1]["sha256"])
        self.assertEqual(updated["pages"][0]["strokes"], 1)

        erased = {"dev": "desk", "page": "p1", "rev": 1, "vv": {"tablet": 1, "desk": 1},
                  "tomb": [{"id": "tablet.1", "l": "strokes", "d": "tablet.1"}]}
        digest = sidecar(self.devices / "p1.desk.md", "page", erased)
        sidecar(self.devices / "_meta.desk.md", "meta",
                {"dev": "desk", "pages": [], "files": {"p1": {"rev": 1, "hash": digest}}})
        self.assertEqual(finenotes.read_notebook(self.vault, "Exercise")["pages"][0]["strokes"], [])

    def test_kept_concurrent_ink_needs_an_explicit_choice(self):
        def device(name, number, **page):
            digest = sidecar(self.devices / f"p1.{name}.md", "page",
                             {"dev": name, "page": "p1", "rev": 1, **page})
            sidecar(self.devices / f"_meta.{name}.md", "meta",
                    {"dev": name, "pages": [], "files": {"p1": {"rev": 1, "hash": digest}}})

        self.devices.mkdir(parents=True)
        stroke = {"id": "a.1", "size": 3, "tool": "pen", "pts": [500, 1400, 255], "color": "#111111"}
        device("a", 2, vv={"a": 2}, strokes=[{**stroke, "d": "a.2"}])
        device("b", 2, vv={"a": 1, "b": 2}, strokes=[{**stroke, "d": "b.2", "color": "#222222"}])
        device("c", 1, vv={"a": 2, "c": 1}, tomb=[{"id": "a.1", "l": "strokes", "d": "a.2"}])
        state = snapshot.status(self.vault, "Exercise")
        self.assertEqual(state["conflict_files"], [])
        self.assertEqual(len(state["kept_ink"]), 1)
        with self.assertRaisesRegex(ValueError, "not a sync delay.*--accept-kept-ink"):
            snapshot.take(self.vault, "Exercise", self.root / "refused", images=False)
        self.assertFalse((self.root / "refused").exists())
        sealed = snapshot.take(self.vault, "Exercise", self.root / "accepted", images=False, accept_kept_ink=True)
        self.assertEqual(sealed["pages"][0]["strokes"], 1)
        # The choice covers kept ink only: a real gap still refuses the snapshot.
        (self.devices / "p1.b.md").unlink()
        with self.assertRaisesRegex(ValueError, "Incomplete local notebook"):
            snapshot.take(self.vault, "Exercise", self.root / "gap", images=False, accept_kept_ink=True)

    def test_partial_sync_and_missing_assets_block_snapshot(self):
        self.devices.mkdir(parents=True)
        sidecar(self.devices / "_meta.tablet.md", "meta",
                {"dev": "tablet", "pages": [], "files": {"p1": {"rev": 4, "hash": "missing"}}})
        self.pdf.unlink()
        status = snapshot.status(self.vault, "Exercise")
        self.assertEqual(status["missing_assets"], ["sheet.pdf"])
        self.assertTrue(any("p1" in flag and "missing" in flag for flag in status["conflict_files"]))
        dest = self.root / "capture"
        with self.assertRaises(ValueError):
            snapshot.take(self.vault, "Exercise", dest)
        self.assertFalse(dest.exists())

    def test_unsafe_paths_and_existing_destination(self):
        for folder in ("../out", "x/../out", "/out", "C:out", r"\\host\share", "file:stream"):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                finenotes.create_notebook(self.vault, folder, "sheet.pdf", 1, "Example")
        with self.assertRaises(FileExistsError):
            finenotes.create_notebook(self.vault, "Exercise", "sheet.pdf", 1, "Example")
        existing = self.root / "existing"
        existing.mkdir()
        with self.assertRaises(FileExistsError):
            snapshot.take(self.vault, "Exercise", existing)
        self.assertEqual(list(existing.iterdir()), [])

    def test_symlink_is_rejected(self):
        link = self.vault / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            self.skipTest("Windows symlink creation is unavailable to this user")
        with self.assertRaises(ValueError):
            finenotes.create_notebook(self.vault, "link/out", "sheet.pdf", 1, "Example")
        with self.assertRaises(ValueError):
            _paths.make_dirs(self.vault, "link/new/child")
        with patch.object(worksheet, "_engines", return_value=("latex", "unused", None)):
            with self.assertRaises(ValueError):
                worksheet.compile(SPEC, link)
        with self.assertRaises(ValueError):
            snapshot.take(self.vault, "Exercise", link / "outside")
        self.assertFalse((self.root / "out").exists())
        self.assertFalse((self.root / "new").exists())

    def test_make_dirs_reports_only_created_components(self):
        existing = self.vault / "existing"
        existing.mkdir()
        self.assertEqual(_paths.make_dirs(self.vault, "existing/new/child"),
                        [existing / "new", existing / "new" / "child"])
        self.assertEqual(_paths.make_dirs(self.vault, "existing/new/child"), [])
