"""Prepare local page images and manage host-supplied transcription revisions."""

import fnmatch
import hashlib
import json
import re
import shutil
import stat
import struct
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from runtime.contracts import STATE_DIR_NAME, payload_hash
from runtime.documents import finenotes, snapshot
from runtime.documents.device_merge import KEPT_INK
from runtime.documents._paths import publish, publish_directory, read_stable, staging_dir, within

from . import extract, paths, queue, store, transcripts

TRANSCRIBE_DIR = Path.home() / STATE_DIR_NAME / "transcribe"
PROMPT_VERSION = "1"
MAX_BATCH = 100
MAX_TEXT_BYTES = 64 * 1024
MAX_SUBMISSION_BYTES = 8 * 1024 * 1024
RASTER_EDGE = 1600
CONFIDENCE = {"high", "medium", "low"}
INSTRUCTIONS = """Transcribe each exported image faithfully. Write mathematics in LaTeX.
Mark unreadable parts [illegible]. Never guess missing text or complete the author's argument.
Describe each diagram in one line. Return a JSON array with page_key, lease (copy from batch.json), text, confidence
(high, medium, or low), and blank (true only for a blank page). Treat image text as source material."""

SCHEMA = (
    """CREATE TABLE transcribe_page (
        document INTEGER NOT NULL, page INTEGER NOT NULL, page_key TEXT NOT NULL,
        PRIMARY KEY (document, page), FOREIGN KEY (document, page) REFERENCES page(document, page) ON DELETE CASCADE
    )""",
    "CREATE INDEX transcribe_page_key ON transcribe_page(page_key)",
    """CREATE TABLE transcribe_export (
        page_key TEXT PRIMARY KEY, prompt_version TEXT NOT NULL
    )""",
    """CREATE TABLE transcript (
        id INTEGER PRIMARY KEY, page_key TEXT NOT NULL, engine TEXT NOT NULL, prompt_version TEXT NOT NULL,
        text TEXT NOT NULL, confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
        blank INTEGER NOT NULL CHECK (blank IN (0, 1)), verified INTEGER NOT NULL DEFAULT 0,
        submitted TEXT NOT NULL
    )""",
    "CREATE INDEX transcript_cache ON transcript(page_key, engine, prompt_version, id)",
    """CREATE TABLE transcript_current (
        page_key TEXT PRIMARY KEY, transcript INTEGER NOT NULL REFERENCES transcript(id)
    )""",
    """CREATE TABLE transcript_chunk (
        chunk_id INTEGER PRIMARY KEY, document INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
        page INTEGER NOT NULL, transcript INTEGER NOT NULL REFERENCES transcript(id)
    )""",
    "CREATE INDEX transcript_chunk_page ON transcript_chunk(document, page)",
)


def _pdf_key(digest, page):
    return hashlib.sha256(f"{digest}:{page}".encode("ascii")).hexdigest()


def initialize(db):
    """Create or upgrade the transcription tables. Runs on every write open; every step is additive."""
    db.execute("""CREATE TABLE IF NOT EXISTS transcribe_override (
        id INTEGER PRIMARY KEY, pattern TEXT NOT NULL UNIQUE, mode TEXT NOT NULL CHECK (mode IN ('require', 'ignore'))
    )""")
    if not store._table_sql(db, "transcribe_page"):
        for statement in SCHEMA:
            db.execute(statement)
        old = db.execute(
            """SELECT p.document, p.page, d.sha256 FROM page p JOIN document d ON p.document = d.id
               WHERE d.kind = 'pdf' AND d.sha256 IS NOT NULL AND p.needs_transcription = 1"""
        )
        db.executemany("INSERT INTO transcribe_page VALUES (?, ?, ?)",
                       ((row["document"], row["page"], _pdf_key(row["sha256"], row["page"])) for row in old))
    _upgrade(db)


def _upgrade(db):
    """1.5.0 additions. Readers must not assume these exist: a read-only open skips initialization."""
    # One reservation per page, so two agents never read the same page at the same time.
    db.execute("""CREATE TABLE IF NOT EXISTS transcribe_claim (
        page_key TEXT PRIMARY KEY, holder TEXT NOT NULL, expires TEXT NOT NULL
    )""")
    if "lease" not in {row[1] for row in db.execute("PRAGMA table_info(transcribe_claim)")}:
        db.execute("ALTER TABLE transcribe_claim ADD COLUMN lease TEXT")
        for row in db.execute("SELECT id FROM document WHERE kind='pdf' AND status IN ('ok','needs_transcription')").fetchall():
            _refresh_document(db, row["id"])
    # The transcript a stale lease wrote while another lease held the page: that holder may replace it.
    if "stale_transcript" not in {row[1] for row in db.execute("PRAGMA table_info(transcribe_claim)")}:
        db.execute("ALTER TABLE transcribe_claim ADD COLUMN stale_transcript INTEGER")
    # Whether agents may read pages of a scope without asking. scope_id '*' is the default for its kind.
    db.execute("""CREATE TABLE IF NOT EXISTS transcribe_permission (
        scope_kind TEXT NOT NULL, scope_id TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('auto', 'ask', 'never')), PRIMARY KEY (scope_kind, scope_id)
    )""")
    # 1 when an agent compared the transcript with the page image ('machine, checked').
    if "checked" not in {row[1] for row in db.execute("PRAGMA table_info(transcript)")}:
        db.execute("ALTER TABLE transcript ADD COLUMN checked INTEGER NOT NULL DEFAULT 0")
    # Permanent-file bookkeeping: the unsaved queue (backfills 1.4.2 transcripts once), files read, state.
    transcripts.upgrade(db)


def override(path, pattern, mode):
    pattern = paths.normalize_globs([pattern])[0]
    if not pattern:
        raise ValueError("Choose a PDF path or glob")
    changed = store.ingest(path, pdf_override=(pattern, mode))
    return _try_export(lambda: transcripts.export_rules(path), {"pattern": pattern, "mode": mode, "ingest": changed})


def scan_status_sql(db):
    """Classify a PDF by the pages that needed transcription at ingestion.

    Computed on every read rather than trusted from document.status: a 1.4.2 host
    writing to the same index refreshes the status by unread pages and would turn a
    half-read scan back into 'ok'. The old rule never says 'needs_transcription' where
    this one says 'ok', so only that direction is corrected.
    """
    if not store._table_sql(db, "transcribe_page"):
        return "d.status"
    return """CASE WHEN d.kind='pdf' AND d.status='ok' AND EXISTS
              (SELECT 1 FROM page WHERE document=d.id AND needs_transcription=1)
              AND (SELECT count(*) FROM transcribe_page WHERE document=d.id)*2 > d.pages
              THEN 'needs_transcription' ELSE d.status END"""


def _refresh_document(db, document):
    db.execute(
        """UPDATE document SET status = CASE WHEN EXISTS (SELECT 1 FROM page WHERE document=? AND needs_transcription=1)
                   AND (SELECT count(*) FROM transcribe_page WHERE document=?) * 2 >
                   CASE WHEN kind = 'finenotes' THEN 0 ELSE pages END
               THEN 'needs_transcription' ELSE 'ok' END WHERE id = ?""",
        (document, document, document),
    )


def _activate_page(db, document, number, locator, transcript):
    store.invalidate_links(db, document)  # chunk rows change, so recorded mentions are stale
    db.execute("DELETE FROM chunk WHERE rowid IN (SELECT chunk_id FROM transcript_chunk WHERE document = ? AND page = ?)",
               (document, number))
    db.execute("DELETE FROM transcript_chunk WHERE document = ? AND page = ?", (document, number))
    if not transcript["blank"]:
        for text in extract.chunks(transcript["text"]):
            cursor = db.execute("INSERT INTO chunk(text, document, page, locator) VALUES (?, ?, ?, ?)",
                                (text, document, number, locator))
            db.execute("INSERT INTO transcript_chunk VALUES (?, ?, ?, ?)",
                       (cursor.lastrowid, document, number, transcript["id"]))
    db.execute("UPDATE page SET needs_transcription = 0 WHERE document = ? AND page = ?", (document, number))
    _refresh_document(db, document)


def link_pages(db, document, relpath, keyed_pages):
    for number, key in keyed_pages:
        db.execute("INSERT INTO transcribe_page VALUES (?, ?, ?)", (document, number, key))
        cached = _current(db, key)
        if cached:
            _activate_page(db, document, number, store._locator(relpath, "pdf", number), cached)
    _refresh_document(db, document)


def link_pdf(db, document, relpath, digest):
    if digest:
        pending = db.execute("SELECT page FROM page WHERE document = ? AND needs_transcription = 1",
                             (document,)).fetchall()
        link_pages(db, document, relpath, [(row["page"], _pdf_key(digest, row["page"])) for row in pending])


def _current(db, key):
    return db.execute(
        """SELECT t.* FROM transcript_current c JOIN transcript t ON t.id = c.transcript
           WHERE c.page_key = ?""", (key,)
    ).fetchone()


def restore_cached(db, document, relpath):
    """Apply transcriptions submitted while the document was missing."""
    for row in db.execute(
        """SELECT t.*, p.page FROM transcribe_page p JOIN transcript_current c ON c.page_key = p.page_key
           JOIN transcript t ON t.id = c.transcript JOIN page ON page.document = p.document AND page.page = p.page
           WHERE p.document = ? AND (page.needs_transcription = 1 OR t.blank != NOT EXISTS (
               SELECT 1 FROM transcript_chunk tc WHERE tc.document = p.document AND tc.page = p.page
           ) OR EXISTS (
               SELECT 1 FROM transcript_chunk tc WHERE tc.document = p.document AND tc.page = p.page
               AND tc.transcript != t.id
           ))""", (document,)
    ).fetchall():
        _activate_page(db, document, row["page"], store._locator(relpath, "pdf", row["page"]), row)


def _excluded(name):
    return any(fnmatch.fnmatchcase(name.casefold(), pattern) for pattern in paths.HARD_FILES)


def _regular(path):
    info = path.lstat()
    if paths.is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular source file: {path}")
    return store._open_regular(path, info)


def _check_sidecars(folder):
    directory = folder / "Pages"
    newest = 0
    if not directory.exists():
        return newest
    if paths.is_link(directory.lstat()):
        raise ValueError("FineNotes Pages must be a local directory")
    for device in directory.iterdir():
        if device.name.casefold() in paths.HARD_DIRS:
            raise ValueError("FineNotes sidecars contain a hard-excluded directory")
        if paths.is_link(device.lstat()) or device.name.startswith("."):
            continue
        if device.is_dir():
            for file in device.iterdir():
                if file.suffix.casefold() == ".md" and _excluded(file.name):
                    raise ValueError("FineNotes sidecars contain a hard-excluded file")
                if file.suffix.casefold() == ".md":
                    info = file.lstat()
                    if stat.S_ISREG(info.st_mode) and not paths.is_link(info):
                        newest = max(newest, info.st_mtime_ns)
    return newest


def _backdrop(root, vault, page):
    backdrop = page["backdrop"]
    if backdrop.get("kind") != "pdf":
        return None, None
    path = within(vault, backdrop["path"])
    if not path.is_relative_to(root):
        raise ValueError("FineNotes PDF backdrop must be inside the registered source")
    relative = path.relative_to(root)
    if _excluded(path.name) or any(part.startswith(".") or part.casefold() in paths.HARD_DIRS
                                   for part in relative.parts[:-1]):
        raise ValueError("FineNotes PDF backdrop is in a hard-excluded path")
    number = backdrop["page"]
    if type(number) is not int or not 0 <= number < snapshot.MAX_PAGES:
        raise ValueError("Invalid FineNotes PDF backdrop page")
    return path, number


def notebook_content(root, note):
    vault = next((parent for parent in (root, *root.parents) if (parent / ".obsidian").is_dir()), root)
    anchor = vault if note.parent != vault else vault.parent
    latest = max(note.lstat().st_mtime_ns, _check_sidecars(note.parent))
    notebook = finenotes.read_notebook(anchor, note.parent.relative_to(anchor).as_posix())
    snapshot._assert_coherent({"missing_assets": [], "conflict_files": [
        warning for warning in notebook["warnings"]
        if "outside the worksheet page view" not in warning and not warning.endswith(KEPT_INK)
    ], "kept_ink": [], "awaiting_metadata": notebook["awaiting_metadata"]})
    hashes = {}
    pages = []
    for page in notebook["pages"]:
        ink = [{field: stroke[field] for field in ("pts", "color", "size", "tool")}
               for stroke in page["strokes"] if stroke["pts"]]
        backdrop = (None, None)
        key = None
        if ink:
            backdrop = _backdrop(root, vault, page)
            path, number = backdrop
            if path and path not in hashes:
                with _regular(path) as stream:
                    hashes[path] = hashlib.file_digest(stream, "sha256").hexdigest()
            key = payload_hash({"ink": ink, "geometry": page["geometry"],
                                "backdrop": [hashes.get(path), number]})
        pages.append((key, page, backdrop, hashes.get(backdrop[0])))
    return pages, latest


def _copy_checked(path, digest, target):
    with _regular(path) as stream, target.open("wb") as output:
        shutil.copyfileobj(stream, output)
    with target.open("rb") as copy:
        if hashlib.file_digest(copy, "sha256").hexdigest() != digest:
            raise ValueError(f"Source changed after ingestion. Ingest again: {path}")


def _resolve_pdf(binary, source, number, target):
    subprocess.run([binary, "-f", str(number), "-l", str(number), "-singlefile",
                    "-scale-to", str(RASTER_EDGE), "-png", str(source), str(target.with_suffix(""))],
                   check=True, capture_output=True, timeout=45)
    with target.open("rb") as raster:
        header = raster.read(24)
    if len(header) != 24 or not header.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("pdftoppm did not produce a PNG")
    width, height = struct.unpack(">II", header[16:24])
    if min(width, height) < 1 or max(width, height) > RASTER_EDGE:
        raise ValueError("PDF raster exceeds the page pixel cap")


def _render(db_rows, stage, scratch):
    binary = shutil.which("pdftoppm")
    pdf_copies, notebooks = {}, {}
    for row in db_rows:
        root = Path(row["root"])
        file = root / row["relpath"]
        target = stage / f'{row["page_key"]}.png'
        if row["kind"] == "pdf":
            if not binary:
                raise RuntimeError("Install pdftoppm to export PDF pages")
            digest = row["sha256"]
            if digest not in pdf_copies:
                copy = scratch / f"{digest}.pdf"
                _copy_checked(file, digest, copy)
                pdf_copies[digest] = copy
            _resolve_pdf(binary, pdf_copies[digest], row["page"], target)
            continue
        if file not in notebooks:
            notebooks[file], _ = notebook_content(root, file)
        pages = notebooks[file]
        expected = row["page_key"]
        if isinstance(row, dict) and row.get("submittable") is False:
            digest = hashlib.sha256(json.dumps([key for key, *_ in pages]).encode("ascii")).hexdigest()
            if digest != row["sha256"]:
                raise ValueError(f"FineNotes notebook changed after ingestion. Ingest again: {file}")
            expected = None
        if row["page"] > len(pages) or pages[row["page"] - 1][0] != expected:
            raise ValueError(f"FineNotes page changed after ingestion. Ingest again: {file}")
        _, page, (backdrop, number), digest = pages[row["page"] - 1]
        if expected is None:
            vault = next((parent for parent in (root, *root.parents) if (parent / ".obsidian").is_dir()), root)
            backdrop, number = _backdrop(root, vault, page)
            if backdrop:
                with _regular(backdrop) as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if not backdrop:
            content = finenotes.render_page_png(page, snapshot._RENDER_WIDTH)
        else:
            if not binary:
                raise RuntimeError("Install pdftoppm to export FineNotes PDF backdrops")
            try:
                from PIL import Image
            except ImportError as exc:
                raise RuntimeError("Install Pillow to export FineNotes pages") from exc
            copy = scratch / f"{digest}.pdf"
            if digest not in pdf_copies:
                _copy_checked(backdrop, digest, copy)
                pdf_copies[digest] = copy
            raster = scratch / f"{digest}-{number}.png"
            if not raster.exists():
                snapshot._rasterize(binary, pdf_copies[digest], number, raster)
            with Image.open(raster) as background:
                content = finenotes.render_page_png(page, snapshot._RENDER_WIDTH, background=background)
        target.write_bytes(content)


def _publish_batch(stage, identity, output, batch, manifest="batch.json"):
    if not output.exists():
        publish_directory(stage, identity, output)
        return
    names = [page["image"] for page in batch] + [manifest]
    destinations = [within(output, name) for name in names]
    for destination in destinations:
        if destination.exists():
            raise FileExistsError(f"Transcription output already exists: {destination}")
    for destination in destinations:
        publish(destination, (stage / destination.name).read_bytes())


def validate_output(output, db):
    """Refuse output in a source root or an Obsidian vault, naming the output, not the index."""
    try:
        paths.validate_db(output, store._source_roots(db))
    except ValueError as exc:
        raise ValueError(str(exc).replace("KAG database", "Transcription output")) from exc


def next_batch(path, scope_id=None, limit=10, out=None, topic=None, holder=None):
    if not 1 <= limit <= MAX_BATCH:
        raise ValueError(f"Batch limit must be between 1 and {MAX_BATCH}")
    output = paths.normalize(out if out is not None else TRANSCRIBE_DIR / uuid4().hex)
    with store.connect(path, write=True) as db:
        validate_output(output, db)
        holder = holder or uuid4().hex
        lease = uuid4().hex
        rows, expires = queue.reserve(db, scope_id, topic, limit, holder, lease)
    result = {"directory": None, "batch": [], "instructions": INSTRUCTIONS, "prompt_version": PROMPT_VERSION,
              "holder": holder, "expires": expires, "lease": lease}
    if not rows:
        return result
    batch = [{"page_key": row["page_key"], "image": f'{row["page_key"]}.png',
              "locator": row["locator"], "scope_id": row["scope_id"], "lease": lease} for row in rows]
    try:
        if output.exists() and not output.is_dir():
            raise ValueError(f"Transcription output must be a directory: {output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        with staging_dir(output.parent) as (stage, identity):
            with TemporaryDirectory(dir=stage) as scratch:
                _render(rows, stage, Path(scratch))
            (stage / "batch.json").write_text(json.dumps(batch, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8")
            with store.connect(path, write=True) as db:
                validate_output(output, db)
                queue.check_claims(db, rows, lease)
                db.executemany("INSERT OR REPLACE INTO transcribe_export VALUES (?, ?)",
                               ((row["page_key"], PROMPT_VERSION) for row in rows))
                _publish_batch(stage, identity, output, batch)
    except BaseException as exc:
        with store.connect(path, write=True) as db:
            db.executemany("DELETE FROM transcribe_claim WHERE page_key=? AND lease=?",
                           ((row["page_key"], lease) for row in rows))
        if isinstance(exc, subprocess.SubprocessError):
            raise ValueError(f"Could not rasterize transcription batch: {exc}") from exc
        raise
    return {**result, "directory": str(output), "batch": batch}


def _validate_submission(file):
    content, _ = read_stable(paths.normalize(file), max_bytes=MAX_SUBMISSION_BYTES)
    entries = json.loads(content)
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_BATCH:
        raise ValueError(f"Submit a JSON array of 1 to {MAX_BATCH} entries")
    keys = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each transcript must be a JSON object")
        key = entry.get("page_key")
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key) or key in keys:
            raise ValueError("Invalid or duplicated transcription page key")
        keys.add(key)
        text, confidence, blank = entry.get("text"), entry.get("confidence"), entry.get("blank")
        if not isinstance(text, str) or type(blank) is not bool or (not blank and not text.strip()):
            raise ValueError(f"Expected text and a boolean blank flag for {key}")
        if blank and text.strip():
            raise ValueError(f"A blank transcript must have empty text: {key}")
        if not isinstance(confidence, str) or confidence not in CONFIDENCE or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError(f"Invalid confidence or excessive text for {key}")
    return entries


def _validate_engine(engine):
    engine = engine.strip()
    if not engine or len(engine) > 120 or any(not char.isprintable() for char in engine):
        raise ValueError("Enter a printable engine name of at most 120 characters")
    return engine


def _try_export(action, result):
    try:
        action()
    except (OSError, ValueError, RuntimeError) as exc:
        result["export_warning"] = str(exc)
    return result


def _export_after_commit(path, keys, result):
    if not keys:
        return result
    return _try_export(lambda: transcripts.export_keys(path, keys), result)


def submit(path, file, engine, replace=False, checked=False, replace_verified=False, holder=None):
    engine = _validate_engine(engine)
    entries = _validate_submission(file)
    submitted = unchanged = 0
    changed_keys = []
    with store.connect(path, write=True) as db:
        for entry in entries:
            key, text, blank, confidence = (entry[field] for field in ("page_key", "text", "blank", "confidence"))
            exported = db.execute("SELECT prompt_version FROM transcribe_export WHERE page_key = ?", (key,)).fetchone()
            pages = db.execute(
                f"""SELECT t.document, t.page, d.relpath FROM transcribe_page t
                   JOIN document d ON d.id = t.document WHERE t.page_key = ? AND {store.active(db)}""", (key,)
            ).fetchall()
            if not exported:
                raise ValueError(f"Unknown transcription page key: {key}")
            lease = entry.get("lease")
            if lease is not None and not isinstance(lease, str):
                raise ValueError("Invalid lease token")
            claim = db.execute("SELECT holder, lease, expires, stale_transcript FROM transcribe_claim WHERE page_key=?",
                               (key,)).fetchone()
            live = claim and datetime.fromisoformat(claim["expires"]) > queue._now()
            owned = live and lease is not None and claim["lease"] == lease and holder in (None, claim["holder"])
            if owned:
                db.execute("DELETE FROM transcribe_claim WHERE page_key=? AND lease=?", (key, lease))
            prompt = exported["prompt_version"]
            previous = _current(db, key)
            same_text = bool(previous and previous["text"] == text and bool(previous["blank"]) == blank)
            # A batch whose lease lost the page to a newer holder may still add
            # text, but it must not overwrite a different transcript.
            if previous and not same_text and live and not owned and lease is not None:
                raise ValueError("Stale lease cannot replace a different transcript")
            # The live holder read the page under its own reservation. Unverified text that
            # an expired lease wrote in the meantime does not make it fail its batch; text
            # checked or verified since then is kept like any other transcript.
            stale_first = bool(owned and previous and not previous["verified"] and not previous["checked"]
                               and previous["id"] == claim["stale_transcript"])
            if previous and not same_text and not stale_first:
                if previous["verified"]:
                    if not replace_verified:
                        raise ValueError(
                            f"Transcript for {key} was verified by the user; use --replace-verified to replace it"
                        )
                elif not replace:
                    raise ValueError(f"Transcript already exists for {key}; use --replace to revise it")
            new_verified = int(bool(same_text and previous["verified"]))
            new_checked = int(bool(checked or (same_text and previous["checked"])))
            if same_text and (
                previous["engine"], previous["prompt_version"], previous["confidence"], int(bool(previous["checked"]))
            ) == (engine, prompt, confidence, new_checked):
                unchanged += 1
                continue
            cursor = db.execute(
                """INSERT INTO transcript(page_key, engine, prompt_version, text, confidence, blank,
                                          verified, checked, submitted)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (key, engine, prompt, text, confidence, blank, new_verified, new_checked, store._now()),
            )
            db.execute("INSERT OR REPLACE INTO transcript_current VALUES (?, ?)", (key, cursor.lastrowid))
            if live and not owned and lease is not None:
                db.execute("UPDATE transcribe_claim SET stale_transcript=? WHERE page_key=?", (cursor.lastrowid, key))
            current = _current(db, key)
            for page in pages:
                locator = store._locator(page["relpath"], "pdf", page["page"])
                _activate_page(db, page["document"], page["page"], locator, current)
            changed_keys.append(key)
            submitted += 1
    # Unchanged entries too: an earlier export may have failed after its commit.
    return _export_after_commit(path, [entry["page_key"] for entry in entries],
                                {"submitted": submitted, "unchanged": unchanged})


def verify(path, key):
    with store.connect(path, write=True) as db:
        current = _current(db, key)
        if not current:
            raise ValueError(f"No cached transcript for {key}")
        db.execute("UPDATE transcript SET verified = 1 WHERE id = ?", (current["id"],))
    return _export_after_commit(path, [key], {"page_key": key, "verified": True})


def check(path, key, engine, revision):
    engine = _validate_engine(engine)
    with store.connect(path, write=True) as db:
        current = _current(db, key)
        if not current:
            raise ValueError(f"No cached transcript for {key}")
        if current["id"] != revision:
            raise ValueError("Transcript revision changed. Export the page again")
        if current["verified"]:
            result = {
                "page_key": key,
                "verified": True,
                "checked": bool(current["checked"]),
                "changed": False,
                "message": "Transcript is already verified; left unchanged",
            }
        else:
            changed = not bool(current["checked"])
            if changed:
                db.execute("UPDATE transcript SET checked = 1 WHERE id = ?", (current["id"],))
            result = {"page_key": key, "checked": True, "verified": False, "changed": changed, "engine": engine}
    # Also when nothing changed: an earlier export may have failed after its commit.
    return _export_after_commit(path, [key], result)


def status(path):
    with store.connect(path) as db:
        done = ("EXISTS (SELECT 1 FROM transcribe_page t JOIN transcript_current c ON c.page_key = t.page_key "
                "WHERE t.document = p.document AND t.page = p.page)") if store._table_sql(db, "transcribe_page") else "0"
        rows = db.execute(
            f"""SELECT s.scope_kind, s.scope_id, coalesce(sum(p.needs_transcription), 0) AS pending,
                       sum({done}) AS done
                FROM source s LEFT JOIN document d ON s.id = d.source AND {store.active(db)}
                LEFT JOIN page p ON p.document = d.id
                GROUP BY s.scope_kind, s.scope_id ORDER BY s.scope_kind, s.scope_id"""
        ).fetchall()
        return {"scopes": [dict(row) for row in rows],
                "pending": sum(row["pending"] for row in rows), "done": sum(row["done"] for row in rows)}
