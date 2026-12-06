"""Convert supported documents into text pages without writing to their roots."""

import json
import re
import shutil
import string
import subprocess
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory

FORMATS = {
    "md": "plain", "txt": "plain", "tex": "plain", "html": "html", "htm": "html",
    "ipynb": "notebook", "pdf": "pdf", "docx": "docx", "pptx": "pptx", "odt": "odt",
    "doc": "legacy", "ppt": "legacy",
}
OFFICE = {"docx", "pptx", "odt"}
CHUNK_SIZE = 1200
OVERLAP = 200
PDF_EXTRACTOR_VERSION = 2
_SCANNER = re.compile(r"scanner pro|camscanner|adobe scan|samsung notes|microsoft lens|genius scan",
                      re.IGNORECASE)
_PAGE_SIZE = re.compile(r"^Page\s*(\d*)\s+size:\s*([\d.]+)\s+x\s+([\d.]+)\s+pts", re.MULTILINE)
_VOWELS = frozenset("aeıioöuüâîûáéíóúàèìòùäëïöü")


@dataclass(frozen=True)
class Extraction:
    status: str
    extractor: str
    pages: tuple[str, ...] = ()
    error: str | None = None
    pending_pages: frozenset[int] = frozenset()
    suppressed_pages: frozenset[int] = frozenset()


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif tag in {"br", "div", "p", "li", "tr", "td", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag in {"script", "style"}:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def detect_tools() -> dict[str, str | None]:
    return {name: shutil.which(name) for name in ("pdftotext", "pandoc", "pdfinfo", "pdfimages")}


def pdf_extractor(tools, mode):
    if not tools.get("pdftotext"):
        return "pdftotext"
    signals = "raster" if tools.get("pdfinfo") and tools.get("pdfimages") else "text"
    return f"pdftotext/{PDF_EXTRACTOR_VERSION}/{signals}/{mode}"


def unavailable(kind: str, tools: dict) -> Extraction | None:
    if kind == "legacy":
        return Extraction("unsupported", "legacy", error="install LibreOffice to convert")
    tool = "pdftotext" if kind == "pdf" else "pandoc"
    if (kind == "pdf" or kind in OFFICE) and not tools[tool]:
        return Extraction("unsupported", tool, error=f"install {tool} to extract text")
    return None


def sparse_page(text: str) -> bool:
    return sum(not char.isspace() for char in text) < 40


def _run(tool: str, args: list[str], stream=subprocess.DEVNULL) -> str:
    result = subprocess.run([tool, *args], stdin=stream, capture_output=True, timeout=120)
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()[:1000]
        raise ValueError(reason or f"exited with status {result.returncode}")
    return result.stdout.decode("utf-8", errors="replace")


def _notebook_text(text: str) -> str:
    parts = []
    for cell in json.loads(text)["cells"]:
        if cell["cell_type"] == "markdown":
            parts.append("".join(cell["source"]))
    markdown = "\n\n".join(parts)
    # JSON escape sequences can decode to lone surrogates that SQLite cannot store.
    markdown.encode("utf-8")
    return markdown


def _word_like(token):
    if len(token) == 1:
        return token.casefold() in {"a", "i", "o"} or token in "ıİ"
    parts = re.split(r"['’\-]", unicodedata.normalize("NFC", token))
    for index, part in enumerate(parts):
        if not (part.islower() or part.isupper() or part.istitle()):
            return False
        part = part.lower().replace("i\u0307", "i")
        if not 2 <= len(part) <= 28 or not part.isalpha() or not any(char in _VOWELS for char in part):
            # Common contraction endings can lack a vowel.
            if len(parts) == 2 and index == 1 and part in {"s", "t", "d", "ll", "ve", "re", "m"}:
                continue
            if len(parts) == 2 and index == 0 and part == "i":
                continue
            return False
    return True


def _word_quality(text):
    candidates = [token.strip(string.punctuation + "“”‘’«»…—–") for token in text.split()]
    words = [token for token in candidates if any(char.isalpha() for char in token)]
    if not words:
        return 0, 0
    return len(words), sum(map(_word_like, words)) / len(words)


def _bad_ocr(text, full_page, scanner_metadata):
    if not full_page:
        return False
    scanner = scanner_metadata or bool(_SCANNER.search(text))
    count, score = _word_quality(_SCANNER.sub(" ", text))
    return count >= 8 and score < (0.80 if scanner else 0.60)


def _ocr_signals(copy, tools, pages):
    if not (tools.get("pdfinfo") and tools.get("pdfimages")):
        return set(), False
    try:
        info = _run(tools["pdfinfo"], ["-f", "1", "-l", str(pages), str(copy)])
        images = _run(tools["pdfimages"], ["-list", str(copy)])
    except (OSError, ValueError, subprocess.SubprocessError):
        return set(), False
    sizes = {int(number or 1): (float(width), float(height))
             for number, width, height in _PAGE_SIZE.findall(info)}
    scanner = any(_SCANNER.search(line) for line in info.splitlines()
                  if line.startswith(("Creator:", "Producer:")))
    full_page = set()
    for line in images.splitlines():
        columns = line.split()
        if len(columns) < 16 or columns[2] != "image":
            continue
        try:
            number, width, height = map(int, (columns[0], columns[3], columns[4]))
            x_ppi, y_ppi = map(float, columns[-4:-2])
            page_width, page_height = sizes[number]
            image_width, image_height = 72 * width / x_ppi, 72 * height / y_ppi
        except (ValueError, KeyError, ZeroDivisionError):
            continue
        for x, y in ((page_width, page_height), (page_height, page_width)):
            if 0.8 * x <= image_width <= 1.3 * x and 0.8 * y <= image_height <= 1.3 * y:
                full_page.add(number)
                break
    return full_page, scanner


def extract(kind: str, stream, tools: dict, scratch: Path, *, pdf_mode="auto") -> Extraction:
    blocked = unavailable(kind, tools)
    if blocked:
        return blocked
    name = pdf_extractor(tools, pdf_mode) if kind == "pdf" else "pandoc" if kind in OFFICE else kind
    pending = suppressed = frozenset()
    try:
        if kind == "pdf":
            # Some pdftotext distributions require a file path as input.
            with TemporaryDirectory(prefix="kag-", dir=scratch) as temporary:
                copy = Path(temporary) / "input.pdf"
                with copy.open("wb") as target:
                    shutil.copyfileobj(stream, target)
                text = _run(tools["pdftotext"], ["-layout", "-enc", "UTF-8", str(copy), "-"])
                pages = tuple(text.removesuffix("\f").split("\f"))
                if pdf_mode == "require":
                    pending = suppressed = frozenset(range(1, len(pages) + 1))
                elif pdf_mode == "auto":
                    raster, scanner = _ocr_signals(copy, tools, len(pages))
                    suppressed = frozenset(number for number, text in enumerate(pages, 1)
                                           if _bad_ocr(text, number in raster, scanner))
                    pending = suppressed | frozenset(number for number, text in enumerate(pages, 1)
                                                     if sparse_page(text))
        elif kind in OFFICE:
            pages = (_run(tools[name], ["-f", kind, "-t", "plain", "-"], stream),)
        else:
            text = stream.read().decode("utf-8-sig", errors="replace")
            if kind == "html":
                parser = _HTMLText()
                parser.feed(text)
                parser.close()
                text = "".join(parser.parts)
            elif kind == "notebook":
                text = _notebook_text(text)
            pages = (text,)
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError,
            subprocess.SubprocessError) as exc:
        return Extraction("error", name, error=str(exc))
    status = "ok"
    if kind == "pdf" and len(pending) * 2 > len(pages):
        status = "needs_transcription"
    return Extraction(status, name, pages, pending_pages=pending, suppressed_pages=suppressed)


def chunks(text: str):
    text = unicodedata.normalize("NFC", text).strip()
    start = 0
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        if end < len(text):
            boundary = max(text.rfind(" ", end - 100, end), text.rfind("\n", end - 100, end))
            if boundary != -1:
                end = boundary
        chunk = text[start:end].strip()
        if chunk:
            yield chunk
        if end == len(text):
            break
        start = end - OVERLAP
