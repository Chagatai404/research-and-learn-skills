"""Convert supported documents into text pages without writing to their roots."""

import json
import re
import shutil
import string
import subprocess
import threading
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
MiB = 1024 * 1024
# Resource limits. They are generous (a 700-page, 100 MB textbook PDF is far below every one) and
# only stop pathological or runaway inputs. A file over a limit gets a per-file error.
INPUT_LIMITS = {                      # bytes read from one file, by format
    "plain": 64 * MiB, "html": 64 * MiB, "notebook": 256 * MiB,
    "pdf": 1024 * MiB, "docx": 256 * MiB, "pptx": 256 * MiB, "odt": 256 * MiB,
}
MAX_TOOL_OUTPUT = 256 * MiB           # bytes of stdout accepted from pdftotext, pandoc, pdfinfo
MAX_STDERR = 64 * 1024                # bytes of stderr kept for error messages
MAX_TEXT_CHARS = 128_000_000          # decoded characters in one document
MAX_PAGES = 20_000                    # PDF pages (or other page units) in one document
MAX_CHUNKS = 250_000                  # passages kept for one document
MAX_NOTEBOOK_CELLS = 100_000          # cells in one notebook
TOOL_TIMEOUT = 120                    # seconds per subprocess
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


def read_limited(stream, limit, what="file"):
    """Read at most ``limit`` bytes in bounded steps; fail rather than buffer more."""
    parts, total = [], 0
    while True:
        part = stream.read(min(MiB, limit + 1 - total))
        if not part:
            return b"".join(parts)
        parts.append(part)
        total += len(part)
        if total > limit:
            raise ValueError(f"{what} exceeds the {limit}-byte input limit")


def copy_limited(source, target, limit):
    total = 0
    while True:
        part = source.read(min(MiB, limit + 1 - total))
        if not part:
            return total
        total += len(part)
        if total > limit:
            raise ValueError(f"file exceeds the {limit}-byte input limit")
        target.write(part)


def _run(tool: str, args: list[str], stream=None, *, limit=None, input_limit=None, timeout=None) -> str:
    """Run a tool, streaming stdin and capping stdout, stderr and elapsed time."""
    limit = MAX_TOOL_OUTPUT if limit is None else limit
    timeout = TOOL_TIMEOUT if timeout is None else timeout
    process = subprocess.Popen([tool, *args], stdin=subprocess.DEVNULL if stream is None else subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    problems, output, errors = [], bytearray(), bytearray()

    def kill(reason):
        problems.append(reason)
        process.kill()

    def feed():
        sent = 0
        cap = input_limit if input_limit is not None else INPUT_LIMITS["pdf"]
        try:
            while True:
                part = stream.read(min(MiB, cap + 1 - sent))
                if not part:
                    break
                sent += len(part)
                if sent > cap:
                    kill(f"input exceeds the {cap}-byte input limit")
                    break
                process.stdin.write(part)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def drain(pipe, buffer, cap, reason):
        while True:
            part = pipe.read(65536)
            if not part:
                return
            if len(buffer) <= cap:
                buffer.extend(part[:cap - len(buffer) + 1])
                if reason and len(buffer) > cap:
                    kill(reason)

    threads = [threading.Thread(target=drain, args=(process.stdout, output, limit,
                                                    f"output exceeds the {limit}-byte limit"), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, errors, MAX_STDERR, None), daemon=True)]
    if stream is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for thread in threads:
        thread.start()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise
    finally:
        for thread in threads:
            thread.join(5)
        for pipe in (process.stdout, process.stderr):
            pipe.close()
    if problems:
        raise ValueError(f"{Path(tool).name}: {problems[0]}")
    if process.returncode:
        reason = bytes(errors).decode("utf-8", errors="replace").strip()[:1000]
        raise ValueError(reason or f"exited with status {process.returncode}")
    return bytes(output).decode("utf-8", errors="replace")


def _notebook_text(text: str) -> str:
    parts = []
    cells = json.loads(text)["cells"]
    if len(cells) > MAX_NOTEBOOK_CELLS:
        raise ValueError(f"notebook has more than {MAX_NOTEBOOK_CELLS} cells")
    for cell in cells:
        if cell["cell_type"] == "markdown":
            parts.append("".join(cell["source"]))
    markdown = "\n\n".join(parts)
    if len(markdown) > MAX_TEXT_CHARS:
        raise ValueError(f"notebook text exceeds the {MAX_TEXT_CHARS}-character limit")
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
                    copy_limited(stream, target, INPUT_LIMITS["pdf"])
                text = _run(tools["pdftotext"], ["-l", str(MAX_PAGES + 1), "-layout", "-enc", "UTF-8",
                                                 str(copy), "-"])
                pages = tuple(text.removesuffix("\f").split("\f"))
                if len(pages) > MAX_PAGES:
                    raise ValueError(f"document has more than {MAX_PAGES} pages")
                if pdf_mode == "require":
                    pending = suppressed = frozenset(range(1, len(pages) + 1))
                elif pdf_mode == "auto":
                    raster, scanner = _ocr_signals(copy, tools, len(pages))
                    suppressed = frozenset(number for number, text in enumerate(pages, 1)
                                           if _bad_ocr(text, number in raster, scanner))
                    pending = suppressed | frozenset(number for number, text in enumerate(pages, 1)
                                                     if sparse_page(text))
        elif kind in OFFICE:
            pages = (_run(tools[name], ["-f", kind, "-t", "plain", "-"], stream,
                          input_limit=INPUT_LIMITS[kind]),)
        else:
            text = read_limited(stream, INPUT_LIMITS[kind]) \
                .decode("utf-8-sig", errors="replace")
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
    problem = check_output(pages)
    if problem:
        return Extraction("error", name, error=problem)
    status = "ok"
    if kind == "pdf" and len(pending) * 2 > len(pages):
        status = "needs_transcription"
    return Extraction(status, name, pages, pending_pages=pending, suppressed_pages=suppressed)


def check_output(pages):
    """Return an error message when decoded text or the passage count exceeds a limit."""
    total = sum(map(len, pages))
    if total > MAX_TEXT_CHARS:
        return f"decoded text has {total} characters; the limit is {MAX_TEXT_CHARS}"
    if len(pages) > MAX_PAGES:
        return f"document has {len(pages)} pages; the limit is {MAX_PAGES}"
    step = CHUNK_SIZE - OVERLAP - 100  # boundary search can shorten a chunk by up to 100 characters
    estimate = sum(-(-len(page) // step) for page in pages)
    if estimate > MAX_CHUNKS:
        return f"document would need about {estimate} chunks; the limit is {MAX_CHUNKS}"
    return None


def input_limit(suffix):
    """Byte limit for a file with this extension (without the dot)."""
    return INPUT_LIMITS.get(FORMATS.get(suffix), INPUT_LIMITS["plain"])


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
