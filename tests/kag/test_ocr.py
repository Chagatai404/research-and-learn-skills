import shutil
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from runtime.kag import extract, store, transcribe

GARBLED = "Suppose th3 sample is eizarane e2Tiq where we aSsme it cn estimate Jtatc corrspad'g valus"
ENGLISH = "The measured sample estimates the population mean and the corresponding standard deviation."
TURKISH = "İstanbul’da gözlemlerin dağılımı değiştikçe öğrenme sürecini yeniden değerlendiriyoruz."
EQUATIONS = "x2 + y3 = z4; E[X] = sum p_i x_i; f(x)=f'(x); y1 y2 z3 z4 t5 q6"


def _ocr_pdf(path, text, *, image):
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    paint = b"q 120 0 0 90 0 0 cm /Im0 Do Q\n" if image else b""
    content = paint + f"BT /F1 2 Tf 3 Tr 3 45 Td ({escaped}) Tj ET".encode("ascii")
    pixels = zlib.compress(b"\xec" * (120 * 90))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 120 90] "
        b"/Resources << /Font << /F1 5 0 R >> /XObject << /Im0 6 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /XObject /Subtype /Image /Width 120 /Height 90 /ColorSpace /DeviceGray "
        + f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(pixels)} >>\nstream\n".encode()
        + pixels + b"\nendstream",
        b"<< /Creator (Scanner Pro) >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
    start = len(data)
    data.extend(b"xref\n0 8\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size 8 /Root 1 0 R /Info 7 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    path.write_bytes(data)


class OCRTests(unittest.TestCase):
    def test_quality_signals_distinguish_ocr_from_clean_text_and_digital_math(self):
        self.assertTrue(extract._bad_ocr(GARBLED, full_page=True, scanner_metadata=True))
        self.assertTrue(extract._bad_ocr(GARBLED + " Scanner Pro", full_page=True, scanner_metadata=False))
        for text in (ENGLISH, TURKISH):
            self.assertFalse(extract._bad_ocr(text, full_page=True, scanner_metadata=True))
        self.assertFalse(extract._bad_ocr(EQUATIONS, full_page=False, scanner_metadata=True))
        self.assertFalse(extract._bad_ocr(GARBLED, full_page=False, scanner_metadata=True))
        self.assertTrue(extract._bad_ocr("b34 c92 t1g gVc tXj vrw a3q h44 smv dFv", True, False))

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("pdftotext", "pdfimages", "pdfinfo")),
                         "OCR fixtures require pdftotext, pdfimages, and pdfinfo")
    def test_upgrade_drops_garbage_and_overrides_persist(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "src"
            root.mkdir()
            scan = root / "handwritten.pdf"
            _ocr_pdf(scan, GARBLED, image=True)
            _ocr_pdf(root / "printed.pdf", ENGLISH, image=True)
            _ocr_pdf(root / "equations.pdf", EQUATIONS, image=False)
            index = base / "index" / "kag.sqlite3"
            store.add_source(index, root, "course", "ocr")
            with patch.object(extract, "PDF_EXTRACTOR_VERSION", 1), patch.object(
                    extract, "_ocr_signals", return_value=(set(), False)):
                store.ingest(index)
                self.assertEqual(store.ask(index, "eizarane")["passages"][0]["transcription"], "text-layer")
            result = store.ingest(index)
            self.assertEqual((result["changed"], result["extractions"], result["needs_transcription"]), (3, 3, 1))
            self.assertEqual(store.ask(index, "eizarane")["passages"], [])
            self.assertEqual(store.ask(index, "population")["passages"][0]["locator"], "printed.pdf#page=1")
            self.assertEqual(store.ask(index, "sum")["passages"][0]["locator"], "equations.pdf#page=1")
            self.assertEqual(store.ingest(index)["extractions"], 0)
            transcribe.override(index, str(scan), "ignore")
            self.assertEqual(transcribe.status(index)["pending"], 0)
            self.assertTrue(store.ask(index, "eizarane")["passages"])
            transcribe.override(index, "**/printed.pdf", "require")
            self.assertEqual(transcribe.status(index)["pending"], 1)
            self.assertEqual(store.ask(index, "population")["passages"], [])
            self.assertEqual(store.ingest(index)["extractions"], 0)
            self.assertEqual(transcribe.status(index)["pending"], 1)
