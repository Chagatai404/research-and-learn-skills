"""SQLite source registry, incremental ingestion, and passage retrieval."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import unicodedata
import zlib
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from runtime.contracts import STATE_DIR_NAME
from runtime.documents._paths import chosen_path

from . import extract, paths, transcribe

DEFAULT_DB = Path.home() / STATE_DIR_NAME / "kag.sqlite3"
SCOPES = ("course", "project", "knowledge")
COUNTS = ("new", "changed", "unchanged", "removed", "unsupported", "needs_transcription", "errors", "extractions")
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS source (
        id INTEGER PRIMARY KEY, root TEXT NOT NULL UNIQUE,
        scope_kind TEXT NOT NULL CHECK (scope_kind IN ('course', 'project', 'knowledge')),
        scope_id TEXT NOT NULL, include TEXT NOT NULL, exclude TEXT NOT NULL, added TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS document (
        id INTEGER PRIMARY KEY, source INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
        relpath TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT, mtime INTEGER, size INTEGER,
        pages INTEGER NOT NULL, status TEXT NOT NULL
            CHECK (status IN ('ok', 'unsupported', 'needs_transcription', 'error')),
        extractor TEXT NOT NULL, error TEXT, indexed TEXT NOT NULL, UNIQUE (source, relpath)
    )""",
    "CREATE INDEX IF NOT EXISTS document_hash ON document(sha256, extractor)",
    """CREATE TABLE IF NOT EXISTS page (
        document INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
        page INTEGER NOT NULL, chars INTEGER NOT NULL, needs_transcription INTEGER NOT NULL,
        PRIMARY KEY (document, page)
    )""",
    # Documents whose file disappeared together with many others. They stay until the user confirms.
    """CREATE TABLE IF NOT EXISTS held_removal (
        document INTEGER PRIMARY KEY REFERENCES document(id) ON DELETE CASCADE, held TEXT NOT NULL
    )""",
)
FTS = """CREATE VIRTUAL TABLE chunk USING fts5(
    text, document UNINDEXED, page UNINDEXED, locator UNINDEXED,
    tokenize='unicode61 remove_diacritics 2'
)"""
FALLBACK = """CREATE TABLE chunk (
    text TEXT NOT NULL, document INTEGER NOT NULL, page INTEGER NOT NULL, locator TEXT NOT NULL
)"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _table_sql(db, name):
    row = db.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    return row[0] if row else ""


def _fts_enabled(db):
    return "USING fts5" in _table_sql(db, "chunk")


def _initialize(db):
    for statement in SCHEMA:
        db.execute(statement)
    if not _table_sql(db, "chunk"):
        try:
            db.execute(FTS)
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" not in str(exc).lower():
                raise
            db.execute(FALLBACK)
            db.execute("CREATE INDEX chunk_document ON chunk(document)")
    if "ctime" not in {row[1] for row in db.execute("PRAGMA table_info(document)")}:
        db.execute("ALTER TABLE document ADD COLUMN ctime INTEGER")  # additive; NULL means unknown
    if "identity" not in {row[1] for row in db.execute("PRAGMA table_info(source)")}:
        db.execute("ALTER TABLE source ADD COLUMN identity TEXT")  # additive; recognises a moved folder
    transcribe.initialize(db)


def _source_roots(db):
    if _table_sql(db, "source"):
        return [paths.normalize(row["root"]) for row in db.execute("SELECT root FROM source")]
    return []


def _open_readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)


@contextmanager
def connect(path, *, write=False, new_root=None):
    path = paths.normalize(path)
    candidate_roots = [new_root] if new_root is not None else []
    paths.validate_db(path, candidate_roots)
    exists = path.exists()
    if write and exists:
        # Reject relocated indexes before opening them for writing.
        with closing(_open_readonly(path)) as inspection:
            inspection.row_factory = sqlite3.Row
            paths.validate_db(path, _source_roots(inspection))
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=30)
    else:
        connection = _open_readonly(path) if exists else sqlite3.connect(":memory:")
    with closing(connection) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        if write:
            db.execute("BEGIN IMMEDIATE")
        else:
            db.execute("BEGIN")
        paths.validate_db(path, _source_roots(db) + candidate_roots)
        if write or not exists:
            _initialize(db)
        yield db


def _source_dict(row):
    return {**dict(row), "include": json.loads(row["include"]), "exclude": json.loads(row["exclude"])}


def folder_identity(path):
    """Device and file number of a folder, which survive a rename or a move on the same drive."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or paths.is_link(info) or not info.st_ino:
        return None
    return f"{info.st_dev}:{info.st_ino}"


def same_identity(first, second):
    """True when both identities name one folder. Missing identities never match."""
    if not first or not second:
        return False
    if first == second:
        return True
    if os.name != "nt":
        return False
    # Python 3.12 widened the Windows volume number; its low 32 bits are what 3.11 recorded.
    (device, number), (other_device, other_number) = first.split(":"), second.split(":")
    return number == other_number and int(device) & 0xFFFFFFFF == int(other_device) & 0xFFFFFFFF


def is_folder(path):
    """True for a real directory, also on a filesystem that reports no file numbers."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not paths.is_link(info)


def _sources(db):
    return [_source_dict(row) for row in db.execute("SELECT * FROM source ORDER BY id")]


def _select_source(db, selector):
    roots = _sources(db)
    selected_path = paths.normalize(selector)
    for source in roots:
        if Path(source["root"]) == selected_path or str(source["id"]) == selector:
            return source
    scoped = [source for source in roots if source["scope_id"] == selector]
    if len(scoped) == 1:
        return scoped[0]
    if scoped:
        raise ValueError(f"Multiple sources use scope ID {selector!r}. Choose a source ID or path.")
    raise ValueError(f"Unknown KAG source: {selector}")


def require_scope(db, scope_id):
    """Fail on a scope no registered source uses, instead of returning unfiltered results."""
    if scope_id is None:
        return
    known = _table_sql(db, "source") and db.execute(
        "SELECT 1 FROM source WHERE scope_id = ? LIMIT 1", (scope_id,)).fetchone()
    if not known:
        raise ValueError(f"Unknown KAG scope: {scope_id}")


def _check_scope_kind(db, scope_kind, scope_id):
    other = db.execute("SELECT scope_kind FROM source WHERE scope_id = ? AND scope_kind != ? LIMIT 1",
                       (scope_id, scope_kind)).fetchone()
    if other:
        raise ValueError(f"Scope ID {scope_id!r} is already used by a {other[0]} source; "
                         f"one scope ID belongs to one kind")


def invalidate_links(db, document):
    """Drop concept mentions for a document whose chunk rows are about to change."""
    for table in ("kag_mention", "kag_link_state"):
        if _table_sql(db, table):
            db.execute(f"DELETE FROM {table} WHERE document = ?", (document,))


def add_source(path, root, scope_kind, scope_id, include=(), exclude=()):
    root = chosen_path(Path(root).expanduser())
    paths.validate_root(root)
    scope_id = scope_id.strip()
    if scope_kind not in SCOPES or not scope_id:
        raise ValueError("Choose a valid scope and a nonempty scope ID")
    with connect(path, write=True, new_root=root) as db:
        if any(Path(source["root"]) == root for source in _sources(db)):
            raise ValueError(f"Source is already registered: {root}")
        _check_scope_kind(db, scope_kind, scope_id)
        cursor = db.execute(
            "INSERT INTO source(root, scope_kind, scope_id, include, exclude, added) VALUES (?, ?, ?, ?, ?, ?)",
            (str(root), scope_kind, scope_id, json.dumps(paths.normalize_globs(include)),
             json.dumps(paths.normalize_globs(exclude)), _now()),
        )
        return _source_dict(db.execute("SELECT * FROM source WHERE id = ?", (cursor.lastrowid,)).fetchone())


def list_sources(path):
    with connect(path) as db:
        return {"sources": _sources(db)}


def content_match(db, source_id, folder, sample=40):
    """Share of a source's known files that exist in ``folder`` with the same size."""
    rows = db.execute("SELECT relpath, size FROM document WHERE source = ? AND size IS NOT NULL "
                      "ORDER BY relpath LIMIT ?", (source_id, sample)).fetchall()
    found = 0
    for row in rows:
        try:
            found += (Path(folder) / row["relpath"]).stat().st_size == row["size"]
        except OSError:
            pass
    return (found / len(rows) if rows else None), len(rows)


def holds_known_file(db, source_id, folder, entries=20_000):
    """True when ``folder`` still has at least one file known for the source, wherever it lies inside.

    Some file systems give a new folder the number of a deleted one, so a number alone proves nothing.
    """
    rows = db.execute("SELECT relpath, size FROM document WHERE source = ?", (source_id,)).fetchall()
    if not rows or any((Path(folder) / row["relpath"]).is_file() for row in rows[:200]):
        return True
    known = {(row["relpath"].rsplit("/", 1)[-1], row["size"]) for row in rows}
    for base, _, names in os.walk(folder):
        for name in names:
            entries -= 1
            if entries < 0:
                return False
            try:
                if (name, os.stat(os.path.join(base, name), follow_symlinks=False).st_size) in known:
                    return True
            except OSError:
                pass
    return False


def _point(db, path, source, root, force=False):
    """The one rule for a move: the same folder identity proves it, otherwise most files must be there."""
    paths.validate_root(root)
    paths.validate_db(paths.normalize(path), [root])
    identity = folder_identity(root)
    if not force and not same_identity(identity, source.get("identity")):
        share, _ = content_match(db, source["id"], root)
        if share is not None and share < 0.5:
            raise ValueError(
                f"Only {share:.0%} of the files known for {source['root']} are in {root}. Check the folder. If it "
                f"really replaces the old one, run `python scripts/workspace.py kag sources relocate {source['id']} "
                f'"{root}" --force`.')
    db.execute("UPDATE source SET root = ?, identity = ? WHERE id = ?", (str(root), identity, source["id"]))


def relocate_source(path, selector, new_root, force=False):
    """Point a source at the folder's new place. Indexed text and transcripts are kept."""
    root = chosen_path(Path(new_root).expanduser())
    paths.validate_root(root)
    with connect(path, write=True, new_root=root) as db:
        source = _select_source(db, selector)
        if any(Path(other["root"]) == root for other in _sources(db)):
            raise ValueError(f"Source is already registered: {root}")
        _point(db, path, source, root, force)
        return {"source": source["id"], "from": source["root"], "to": str(root)}


def _linked(sources, moves):
    """Group moves that depend on each other, such as two swapped folders."""
    owner = {Path(source["root"]): key for key, source in sources.items()}
    groups = []
    for key, root in moves.items():
        group = {key, owner[root]} if owner.get(root) in moves else {key}
        for other in [other for other in groups if other & group]:
            groups.remove(other)
            group |= other
        groups.append(group)
    return [sorted(group) for group in groups]


def relocate_sources(path, moves):
    """Follow several moves in one transaction. Returns ``{source ID: error}`` for those not followed."""
    failed = {}
    with connect(path, write=True) as db:
        sources = {source["id"]: source for source in _sources(db)}
        moves = {key: Path(root) for key, root in moves.items()
                 if key in sources and Path(sources[key]["root"]) != Path(root)}  # others were followed already
        for group in _linked(sources, moves):
            db.execute("SAVEPOINT move")
            try:
                for key in group:  # roots are unique, so swapped folders need a free place in between
                    db.execute("UPDATE source SET root = ? WHERE id = ?", (f"moving:{key}", key))
                for key in group:
                    if any(other["id"] != key and Path(other["root"]) == moves[key] for other in _sources(db)):
                        raise ValueError(f"Source is already registered: {moves[key]}")
                    _point(db, path, sources[key], moves[key])
            except (ValueError, OSError, sqlite3.Error) as exc:
                db.execute("ROLLBACK TO move")
                failed.update(dict.fromkeys(group, str(exc)))
            db.execute("RELEASE move")
    return failed


def remove_source(path, selector):
    with connect(path, write=True) as db:
        source = _select_source(db, selector)
        db.execute("DELETE FROM chunk WHERE document IN (SELECT id FROM document WHERE source = ?)",
                   (source["id"],))
        db.execute("DELETE FROM source WHERE id = ?", (source["id"],))
        return {"removed": source}


def _record_status(counts, status):
    key = "errors" if status == "error" else status
    if key in counts:
        counts[key] += 1


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _open_regular(path, info):
    if path.resolve() != path:
        raise OSError("Source path changed before it could be read")

    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    stream = open(path, "rb", opener=opener)
    try:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _fingerprint(opened) != _fingerprint(info):
            raise OSError("Source file changed before it could be read")
    except OSError:
        stream.close()
        raise
    return stream


def _cached(db, digest, format_name, extractor):
    if format_name == "pdf":
        return db.execute(
            """SELECT * FROM document WHERE sha256 = ? AND kind = 'pdf' AND extractor = ?
               AND status IN ('ok', 'needs_transcription') LIMIT 1""",
            (digest, extractor),
        ).fetchone()
    return db.execute(
        """SELECT * FROM document WHERE sha256 = ? AND
           (kind = ? OR extractor = ?) AND status IN ('ok', 'needs_transcription') LIMIT 1""",
        (digest, format_name, format_name),
    ).fetchone()


def _locator(relpath, kind, page):
    return f"{relpath}#page={page}" if kind in {"pdf", "finenotes"} else relpath


def _store_result(db, source_id, relpath, suffix, digest, info, result, cached, old):
    status = cached["status"] if cached else result.status
    extractor = cached["extractor"] if cached else result.extractor
    reason = cached["error"] if cached else result.error
    pages = cached["pages"] if cached else len(result.pages)
    document = db.execute(
        """INSERT INTO document(source, relpath, kind, sha256, mtime, size, ctime, pages,
                                status, extractor, error, indexed)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source, relpath) DO UPDATE SET
               kind=excluded.kind, sha256=excluded.sha256, mtime=excluded.mtime, size=excluded.size,
               ctime=excluded.ctime, pages=excluded.pages, status=excluded.status,
               extractor=excluded.extractor, error=excluded.error, indexed=excluded.indexed
           RETURNING id""",
        (source_id, relpath, suffix, digest, info.st_mtime_ns if info else None,
         info.st_size if info else None, info.st_ctime_ns if info else None,
         pages, status, extractor, reason, _now()),
    ).fetchone()[0]
    if old:
        invalidate_links(db, document)  # mentions point at chunk row IDs that are about to change
        db.execute("DELETE FROM chunk WHERE document = ?", (document,))
        db.execute("DELETE FROM transcript_chunk WHERE document = ?", (document,))
        db.execute("DELETE FROM page WHERE document = ?", (document,))
    if cached:
        db.execute(
            """INSERT INTO page(document, page, chars, needs_transcription)
               SELECT ?, p.page, p.chars, coalesce(t.page IS NOT NULL OR p.needs_transcription, 0)
               FROM page p LEFT JOIN transcribe_page t ON p.document = t.document AND p.page = t.page
               WHERE p.document = ?""",
            (document, cached["id"]),
        )
        db.execute(
            """INSERT INTO chunk(text, document, page, locator)
               SELECT chunk.text, ?, chunk.page, CASE WHEN ? = 'pdf'
                   THEN ? || '#page=' || chunk.page ELSE ? END
               FROM chunk LEFT JOIN transcript_chunk t ON t.chunk_id = chunk.rowid
               WHERE chunk.document = ? AND t.chunk_id IS NULL""",
            (document, suffix, relpath, relpath, cached["id"]),
        )
    else:
        for number, text in enumerate(result.pages, start=1):
            db.execute("INSERT INTO page VALUES (?, ?, ?, ?)",
                       (document, number, len(text), int(number in result.pending_pages)))
            if number in result.suppressed_pages:
                continue
            locator = _locator(relpath, suffix, number)
            db.executemany("INSERT INTO chunk(text, document, page, locator) VALUES (?, ?, ?, ?)",
                           ((chunk, document, number, locator) for chunk in extract.chunks(text)))
    if suffix == "pdf" and status in {"ok", "needs_transcription"}:
        transcribe.link_pdf(db, document, relpath, digest)
    return document


def _is_sidecar(file, root):
    for parent in file.parents:
        if parent == root:
            return False
        if parent.name.casefold() == "pages":
            return any(path.name.casefold().endswith(".notebook.md") for path in parent.parent.iterdir())
    return False


def _index_notebook(db, source_id, root, file, relpath, old, counts, dry_run):
    info = digest = None
    keyed = []
    try:
        info = file.lstat()
        if paths.is_link(info) or not stat.S_ISREG(info.st_mode):
            return False
        pages = transcribe.notebook_pages(root, file)
        keys = [key for key, *_ in pages]
        digest = hashlib.sha256(json.dumps(keys).encode("ascii")).hexdigest()
        if old and old["sha256"] == digest and old["kind"] == "finenotes":
            counts["unchanged"] += 1
            _record_status(counts, old["status"])
            if not dry_run:
                db.execute("UPDATE document SET mtime = ?, size = ?, ctime = ? WHERE id = ?",
                           (info.st_mtime_ns, info.st_size, info.st_ctime_ns, old["id"]))
            return True
        keyed = [(number, key) for number, key in enumerate(keys, 1) if key]
        has_cache = _table_sql(db, "transcript_current")
        pending = any(not has_cache or not transcribe._current(db, key) for _, key in keyed)
        status = "needs_transcription" if pending else "ok"
        result = extract.Extraction(status, "finenotes", ("",) * len(pages))
    except FileNotFoundError as exc:
        if info is None:
            return False
        result = extract.Extraction("error", "finenotes", error=str(exc))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, zlib.error) as exc:
        result = extract.Extraction("error", "finenotes", error=str(exc))
    counts["changed" if old else "new"] += 1
    status = result.status
    if not dry_run:
        counts["extractions"] += 1
        document = _store_result(db, source_id, relpath, "finenotes", digest, info, result, None, old)
        if keyed:
            db.executemany("UPDATE page SET needs_transcription = 1 WHERE document = ? AND page = ?",
                           ((document, number) for number, _ in keyed))
            transcribe.link_pages(db, document, relpath, keyed)
            status = db.execute("SELECT status FROM document WHERE id = ?", (document,)).fetchone()[0]
    _record_status(counts, status)
    return True


def _unchanged_stamp(old, info):
    """True when size, mtime and ctime all match, so the file cannot have changed cheaply."""
    ctime = old["ctime"] if "ctime" in old.keys() else None
    return (ctime is not None and old["mtime"] == info.st_mtime_ns and old["size"] == info.st_size
            and ctime == info.st_ctime_ns)


def _index_file(db, source_id, file, relpath, suffix, old, tools, counts, dry_run, scratch, pdf_mode,
                rehash=False):
    info = digest = cached = result = None
    format_name = extract.FORMATS[suffix]
    extractor = extract.pdf_extractor(tools, pdf_mode) if suffix == "pdf" else None
    same_extractor = old and (extractor is None or old["extractor"] == extractor)
    try:
        info = file.lstat()
        if paths.is_link(info) or not stat.S_ISREG(info.st_mode):
            return False
        if same_extractor and not rehash and _unchanged_stamp(old, info):
            counts["unchanged"] += 1
            _record_status(counts, old["status"])
            return True
        limit = extract.input_limit(suffix)
        if info.st_size > limit:
            raise ValueError(f"file is {info.st_size} bytes; the limit for .{suffix} files is {limit} bytes")
        with _open_regular(file, info) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            same = same_extractor and old["sha256"] == digest
            if not same:
                cached = _cached(db, digest, format_name, extractor)
                if not cached:
                    result = extract.unavailable(format_name, tools)
                    if not result and not dry_run:
                        stream.seek(0)
                        counts["extractions"] += 1
                        result = extract.extract(format_name, stream, tools, scratch, pdf_mode=pdf_mode)
            if _fingerprint(os.fstat(stream.fileno())) != _fingerprint(info):
                raise OSError("Source file changed while it was being indexed")
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        digest = cached = None
        result = extract.Extraction("error", format_name, error=str(exc))
        same = False
    if same:
        counts["unchanged"] += 1
        _record_status(counts, old["status"])
        if not dry_run:
            db.execute("UPDATE document SET mtime = ?, size = ?, ctime = ? WHERE id = ?",
                       (info.st_mtime_ns, info.st_size, info.st_ctime_ns, old["id"]))
    else:
        counts["changed" if old else "new"] += 1
        status = cached["status"] if cached else result.status if result else "ok"
        if not dry_run:
            document = _store_result(db, source_id, relpath, suffix, digest, info, result, cached, old)
            status = db.execute("SELECT status FROM document WHERE id = ?", (document,)).fetchone()[0]
        _record_status(counts, status)
    return True


def _matches_pdf_rule(file, relpath, pattern):
    if paths.matches(relpath, [pattern]) or paths.matches(file.as_posix(), [pattern]):
        return True
    if not any(char in pattern for char in "*?["):
        try:
            return file == paths.normalize(pattern)
        except (OSError, RuntimeError, ValueError):
            return False
    return False


def _hold_removals(gone, known):
    """True when so much disappeared at once that it looks like an accident, not housekeeping."""
    return gone > 0 and (gone == known or (gone >= 10 and gone * 4 > known))


def confirmed_sources(db, selectors):
    """Source IDs named by ``--confirm-removals``: a source ID, a path, or a scope ID that means one."""
    if not selectors:
        return set()
    sources = _sources(db) if _table_sql(db, "source") else []
    holding = {row[0] for row in db.execute(
        "SELECT d.source FROM held_removal h JOIN document d ON d.id = h.document")} \
        if _table_sql(db, "held_removal") else set()
    chosen = set()
    for selector in map(str, selectors):
        found = [source for source in sources
                 if str(source["id"]) == selector or Path(source["root"]) == paths.normalize(selector)]
        if not found:
            scoped = [source for source in sources if source["scope_id"] == selector]
            if not scoped:
                raise ValueError(f"No source or scope {selector!r}. "
                                 "`python scripts/workspace.py kag sources list` shows both.")
            found = [source for source in scoped if source["id"] in holding] or scoped
            if len(found) > 1:
                numbers = ", ".join(str(source["id"]) for source in found)
                raise ValueError(f"Scope {selector!r} has several folders. Use a source ID: {numbers}.")
        chosen.add(found[0]["id"])
    return chosen


def _read_source(db, entry, old, rules, tools, dry_run, scratch, rehash, pdf_override):
    """Index one source's files. Rows left in ``old`` afterwards have no file any more."""
    root, source_id = Path(entry["root"]), entry["id"]
    found = {"counts": dict.fromkeys(COUNTS, 0), "events": [], "added": Counter(), "protected": [], "present": []}
    counts, inaccessible = found["counts"], []

    def on_error(path, _reason):
        counts["errors"] += 1
        inaccessible.append(path)

    for file, relpath, suffix in paths.walk(root, entry["include"], entry["exclude"],
                                           extract.FORMATS, on_error, found["protected"].append):
        if pdf_override and (suffix != "pdf" or not _matches_pdf_rule(file, relpath, pdf_override[0])):
            continue
        try:
            if _is_sidecar(file, root):
                continue
        except OSError as exc:
            on_error(file, exc)
            continue
        before = counts["new"], counts["changed"]
        if file.name.casefold().endswith(".notebook.md"):
            retained = _index_notebook(db, source_id, root, file, relpath, old.get(relpath), counts, dry_run)
        else:
            pdf_mode = next((rule["mode"] for rule in rules
                             if _matches_pdf_rule(file, relpath, rule["pattern"])), "auto") \
                if suffix == "pdf" else "auto"
            retained = _index_file(db, source_id, file, relpath, suffix, old.get(relpath),
                                   tools, counts, dry_run, scratch, pdf_mode, rehash)
        if retained and relpath in old:
            found["present"].append(old.pop(relpath)["id"])
        if (counts["new"], counts["changed"]) != before:
            kind = "new" if counts["new"] != before[0] else "changed"
            row = None if dry_run else db.execute(
                "SELECT sha256 FROM document WHERE source = ? AND relpath = ?", (source_id, relpath)).fetchone()
            digest = row["sha256"] if row else None
            if kind == "new" and digest:
                found["added"][digest] += 1
            found["events"].append((kind, source_id, relpath, digest))
    found["missing"] = [row for relpath, row in old.items()
                        if not any((root / relpath).is_relative_to(folder) for folder in inaccessible)]
    return found


def ingest(path, source=None, dry_run=False, *, pdf_override=None, rehash=False, confirm_removals=(), events=None,
           follow=False, skip=()):
    """Refresh the index. A folder that is missing keeps its rows, and a mass disappearance is held.

    A held document stays until its file returns or ``confirm_removals`` names its source. While a
    source holds one, nothing else is dropped from it. A source that fails is reported under
    ``failed`` and the others are still read. ``follow`` accepts a new folder at a source's path;
    without it that source is only reported under ``replaced``, because ``sync`` has to look for the
    old folder first. ``skip`` lists source IDs not to read. ``events`` collects
    ``(kind, source, relpath, sha256)`` for callers that report what changed.
    """
    started = time.perf_counter()
    path = paths.normalize(path)
    counts = dict.fromkeys(COUNTS, 0)
    tools = extract.detect_tools()
    removed, unavailable, held, gone = [], [], [], []
    failed, replaced = [], []
    protected = []
    added = Counter()
    with connect(path, write=not dry_run) as db:
        confirmed = confirmed_sources(db, confirm_removals)
        if pdf_override:
            db.execute("INSERT OR REPLACE INTO transcribe_override(pattern, mode) VALUES (?, ?)", pdf_override)
        rules = db.execute("SELECT pattern, mode FROM transcribe_override ORDER BY id DESC").fetchall() \
            if _table_sql(db, "transcribe_override") else []
        holding = {row[0] for row in db.execute("SELECT document FROM held_removal")} \
            if _table_sql(db, "held_removal") else set()
        for entry in [_select_source(db, source)] if source is not None else _sources(db):
            if entry["id"] in skip:
                continue
            root = Path(entry["root"])
            place = {"source": entry["id"], "scope": entry["scope_id"], "root": entry["root"]}
            db.execute("SAVEPOINT source")
            try:
                if not is_folder(root):
                    unavailable.append(place)
                    continue
                identity, stored = folder_identity(root), entry.get("identity")
                if identity and stored and not follow and not same_identity(identity, stored):
                    replaced.append(place)
                    continue
                old = {row["relpath"]: row for row in db.execute(
                    "SELECT * FROM document WHERE source = ?", (entry["id"],))}
                if pdf_override:
                    old = {relpath: row for relpath, row in old.items() if row["kind"] == "pdf"
                           and _matches_pdf_rule(root / relpath, relpath, pdf_override[0])}
                known = len(old)
                if not dry_run and identity and stored != identity:
                    db.execute("UPDATE source SET identity = ? WHERE id = ?", (identity, entry["id"]))
                found = _read_source(db, entry, old, rules, tools, dry_run, path.parent, rehash, pdf_override)
            except Exception as exc:  # whatever one folder does, the others are still read
                db.execute("ROLLBACK TO source")
                failed.append({**place, "error": f"{type(exc).__name__}: {exc}"})
                continue
            finally:
                db.execute("RELEASE source")
            for key, value in found["counts"].items():
                counts[key] += value
            added += found["added"]
            protected += found["protected"]
            if events is not None:
                events.extend(found["events"])
            if not dry_run:  # a file that is back is no longer held
                db.executemany("DELETE FROM held_removal WHERE document = ?",
                               ((document,) for document in found["present"] if document in holding))
            gone.append((entry, known, found["missing"]))
        for entry, known, rows in gone:  # after every source, so a file moved between folders is recognised
            still = [row for row in rows if row["id"] in holding]
            moved, lost = [], []
            for row in rows:
                if row["id"] in holding:
                    continue
                if row["sha256"] and added[row["sha256"]] > 0:
                    added[row["sha256"]] -= 1
                    moved.append(row)
                else:
                    lost.append(row)
            if pdf_override:  # applying a rule never removes a missing file; the next refresh decides
                rows = moved
            elif entry["id"] not in confirmed and (still or _hold_removals(len(lost), known)):
                waiting = still + lost
                held.append({"source": entry["id"], "scope": entry["scope_id"], "root": entry["root"],
                             "missing": len(waiting), "known": known,
                             "files": sorted(row["relpath"] for row in waiting)})
                if not dry_run:
                    db.executemany("INSERT OR IGNORE INTO held_removal VALUES (?, ?)",
                                   ((row["id"], _now()) for row in lost))
                rows = moved
            removed.extend((row["id"],) for row in rows)
            if events is not None:
                events.extend(("removed", entry["id"], row["relpath"], row["sha256"]) for row in rows)
        if not dry_run:
            for (document,) in removed:
                invalidate_links(db, document)
            db.executemany("DELETE FROM chunk WHERE document = ?", removed)
            db.executemany("DELETE FROM document WHERE id = ?", removed)
    return {**counts, "removed": len(removed), "protected_names": sorted(protected),
            "unavailable": unavailable, "held_removals": held, "failed": failed, "replaced": replaced,
            "dry_run": dry_run, "seconds": round(time.perf_counter() - started, 6)}


def _fold(text):
    return "".join(char for char in unicodedata.normalize("NFD", text.casefold())
                   if unicodedata.category(char) != "Mn")


def _excerpt(text, term):
    position = _fold(text).find(term)
    start = max(0, position - 80)
    end = start + 240
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def provenance_sql(db):
    """SQL expressions and joins giving each chunk its transcript provenance and confidence."""
    if _table_sql(db, "transcript_chunk"):
        return ("""CASE WHEN t.verified = 1 THEN 'verified'
                        WHEN t.id IS NOT NULL THEN 'machine, unverified' ELSE 'text-layer' END""",
                "t.confidence",
                "LEFT JOIN transcript_chunk tc ON tc.chunk_id = chunk.rowid "
                "LEFT JOIN transcript t ON t.id = tc.transcript")
    return "'text-layer'", "NULL", ""


PER_DOCUMENT = 3   # passages one distinct document may return while other documents still match


def document_key(sha, document):
    """Identical files (same SHA-256) are one document; files without a hash stand alone."""
    return sha or f"id:{document}"


def diversify(items, limit, doc_of, per_document=PER_DOCUMENT):
    """Pick up to ``limit`` items from a rank-ordered list.

    At most ``per_document`` come from any one document while other documents still have matches;
    any remaining places are then filled by rank. The result keeps the original (rank) order.
    """
    chosen, spill, counts = [], [], {}
    for index, item in enumerate(items):
        if len(chosen) >= limit:
            break
        doc = doc_of(item)
        if counts.get(doc, 0) < per_document:
            counts[doc] = counts.get(doc, 0) + 1
            chosen.append(index)
        else:
            spill.append(index)
    chosen.extend(spill[:limit - len(chosen)])
    return [items[index] for index in sorted(chosen)]


def candidates(rows, pool, doc_of, dup_of, locator_of):
    """Stream rank-ordered rows into at most ``pool`` unique entries without buffering every match.

    A row that repeats an earlier row's ``dup_of`` key is recorded as another location of it.
    Entries over the per-document cap are kept (up to the pool) only to fill places by rank.
    """
    seen, within, spill, counts = {}, [], [], {}
    for row in rows:
        key = dup_of(row)
        entry = seen.get(key)
        if entry is not None:
            entry["copies"].append(locator_of(row))
            continue
        if len(within) >= pool:
            break
        doc = doc_of(row)
        entry = {"row": row, "copies": [], "index": len(seen)}
        seen[key] = entry
        if counts.get(doc, 0) < PER_DOCUMENT:
            counts[doc] = counts.get(doc, 0) + 1
            within.append(entry)
        elif len(spill) < pool:
            spill.append(entry)
    return sorted(within + spill[:max(pool - len(within), 0)], key=lambda entry: entry["index"])


def ask(path, query, scope_id=None, limit=8):
    if limit < 1:
        raise ValueError("Passage limit must be positive")
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFC", query))
    if not words:
        return {"passages": []}
    with connect(path) as db:
        require_scope(db, scope_id)
        fts = _fts_enabled(db)
        transcription, confidence, joins = provenance_sql(db)
        if fts:
            snippet = "snippet(chunk, 0, '', '', ' … ', 32)"
            rank = "bm25(chunk)"
            predicate = "chunk MATCH ?"
            params = [" AND ".join(f'"{word}"' for word in words)]
        else:
            db.create_function("fold", 1, _fold)
            snippet, rank = "chunk.text", "0.0"
            predicate = " AND ".join("fold(chunk.text) LIKE ?" for _ in words)
            params = [f"%{_fold(word)}%" for word in words]
        if scope_id is not None:
            predicate += " AND s.scope_id = ?"
            params.append(scope_id)
        rows = db.execute(
            f"""SELECT {snippet} AS snippet, locator, s.root, s.scope_kind, s.scope_id, {rank} AS rank,
                       {transcription} AS transcription, {confidence} AS confidence,
                       d.id AS document, d.sha256 AS sha, chunk.page AS page, chunk.rowid AS rowid
                FROM chunk JOIN document d ON d.id = chunk.document JOIN source s ON s.id = d.source
                {joins}
                WHERE {predicate}
                ORDER BY rank, s.id, d.relpath, chunk.page, chunk.rowid""",
            params,
        )
        entries = candidates(
            rows, max(limit * 10, 50),
            doc_of=lambda row: document_key(row["sha"], row["document"]),
            dup_of=lambda row: (row["sha"], row["page"], row["snippet"]) if row["sha"] else row["rowid"],
            locator_of=lambda row: row["locator"])
        picked = diversify(entries, limit, lambda entry: document_key(entry["row"]["sha"], entry["row"]["document"]))
        return {"passages": [
            {"text": row["snippet"] if fts else _excerpt(row["snippet"], _fold(words[0])),
             "locator": row["locator"], "source": row["root"],
             "scope": {"kind": row["scope_kind"], "id": row["scope_id"]},
             "rank": row["rank"], "transcription": row["transcription"], "confidence": row["confidence"],
             "duplicate_locators": entry["copies"]}
            for entry in picked for row in (entry["row"],)
        ]}


def status(path):
    with connect(path) as db:
        counts = dict.fromkeys(("ok", "unsupported", "needs_transcription", "error"), 0)
        counts.update(db.execute("SELECT status, count(*) FROM document GROUP BY status").fetchall())
        return {
            "database": str(paths.normalize(path)),
            "search": "fts5" if _fts_enabled(db) else "like",
            "sources": len(_sources(db)),
            "documents": counts,
            "pages": db.execute("SELECT count(*) FROM page").fetchone()[0],
            "pages_needing_transcription": db.execute(
                "SELECT count(*) FROM page WHERE needs_transcription = 1"
            ).fetchone()[0],
            "chunks": db.execute("SELECT count(*) FROM chunk").fetchone()[0],
            "tools": extract.detect_tools(),
        }
