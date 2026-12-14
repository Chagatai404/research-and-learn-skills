"""Permanent per-page transcript files: export, import and automatic recovery under one rule.

Each current transcript is also kept as ``<page_key>.json`` in the transcripts folder next to the
index, so a rebuilt index gets every page it already read back without reading it again.

Safety rules, in one place:

- ``reconcile`` decides between two records of one page: verified > checked > unverified, then the
  newer ``submitted``; identical text merges the flags upward and keeps the winner's timestamp,
  engine and provenance. A record this index already replaced (it is in the revision history) never
  wins back. Import, export, the export after submit/verify/check and the automatic merge all use it.
- Export never replaces a file whose record wins: in the default folder it is imported instead; in
  another folder it is kept and reported. A file that cannot be read is moved aside, not overwritten.
- Every change of a current transcript queues its page key in ``transcript_unsaved`` (triggers), in
  the same transaction. The queue is emptied only when the file on disk holds that revision, so a
  failed or interrupted export is retried. An index upgraded from 1.4.2 queues all its transcripts.
- ``transcript_file`` remembers the size and time of each file of the default folder that was read or
  written, so a normal write open only lists the folder and reads nothing; a file changed in place is
  merged on the next write. Failed files are kept there and shown by sync until they change.
- ``rules.json`` follows the index the same way (triggers flag a change); a rules.json this index has
  not read is merged first (missing rules and permissions added), and one that cannot be read is moved
  aside, never overwritten. A file from a newer version is kept.
- Restores and exports run in batches of short transactions, so the single writer is never held
  while files are read or written.
"""

import json
import os
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from runtime.documents._limits import BudgetExceeded
from runtime.documents._paths import check_node, publish, read_stable, within

from . import paths, store, transcribe

FORMAT = 1
RULES_FILE = "rules.json"
MAX_RULES_BYTES = 1024 * 1024
IMPORT_BATCH = 100        # files applied per write transaction
EXPORT_BATCH = 200        # transcripts read per read transaction
RETRY = timedelta(minutes=10)  # wait before an automatic export retries after a failure
SETTLED = 2_000_000_000   # ns; a folder changed more recently than this is listed again next time
REPLACE_ATTEMPTS = 5      # Windows refuses to replace a file another process is reading: try again
REPLACE_PAUSE = 0.01      # s, doubled after each refusal: at most 150 ms in all
_PAGE_KEY = re.compile(r"[a-f0-9]{64}")
_RULE_MODES = {"require", "ignore"}
_PERMISSION_MODES = {"auto", "ask", "never"}
_MIN_TIME = datetime.min.replace(tzinfo=timezone.utc)
# What a bad file or folder can raise. None of it may stop a write or a sync.
FILE_ERRORS = (OSError, ValueError, RecursionError, OverflowError)

TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS transcript_unsaved_insert AFTER INSERT ON transcript_current
       BEGIN INSERT OR IGNORE INTO transcript_unsaved VALUES (NEW.page_key); END""",
    """CREATE TRIGGER IF NOT EXISTS transcript_unsaved_update AFTER UPDATE ON transcript_current
       BEGIN INSERT OR IGNORE INTO transcript_unsaved VALUES (NEW.page_key); END""",
    """CREATE TRIGGER IF NOT EXISTS transcript_unsaved_flags AFTER UPDATE OF verified, checked ON transcript
       WHEN EXISTS (SELECT 1 FROM transcript_current WHERE transcript = NEW.id)
       BEGIN INSERT OR IGNORE INTO transcript_unsaved VALUES (NEW.page_key); END""",
)


class FutureFormat(ValueError):
    """A transcript file written by a newer version. It is kept as it is."""


NEWER = "Written by a newer version"  # how a kept newer-format file is recorded and reported


def _now():
    """Injectable UTC clock for tests."""
    return datetime.now(timezone.utc)


def _message(exc) -> str:
    return str(exc) or type(exc).__name__


def default_dir(index_path) -> Path:
    """Return the default transcripts folder next to the index file."""
    return paths.normalize(index_path).parent / "transcripts"


def upgrade(db):
    """Additive 1.5.0 tables for the permanent files. Called from transcribe._upgrade on every write open."""
    if not store._table_sql(db, "transcript_unsaved"):
        db.execute("CREATE TABLE transcript_unsaved (page_key TEXT PRIMARY KEY)")
        # Transcripts written before this table existed have no permanent file yet: save each once.
        db.execute("INSERT OR IGNORE INTO transcript_unsaved SELECT page_key FROM transcript_current")
    db.execute("""CREATE TABLE IF NOT EXISTS transcript_file (
        name TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, error TEXT
    )""")
    db.execute("CREATE TABLE IF NOT EXISTS transcript_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for statement in TRIGGERS:
        db.execute(statement)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'rules_unsaved_override_insert'"
                      ).fetchone():
        # Rules written before these triggers existed (1.4.2 and earlier) have no rules.json yet: save them once.
        db.execute("INSERT OR REPLACE INTO transcript_state VALUES ('rules_unsaved', '1')")
    for table in ("transcribe_override", "transcribe_permission"):
        if store._table_sql(db, table):
            for event in ("insert", "update", "delete"):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS rules_unsaved_{table.split('_')[1]}_{event}
                               AFTER {event.upper()} ON {table}
                               BEGIN INSERT OR REPLACE INTO transcript_state VALUES ('rules_unsaved', '1'); END""")


# --- records and the one reconciliation rule -------------------------------------------------

def _parse_timestamp(value) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError(f"Timestamp out of range: {value!r}") from exc


def _time(record) -> datetime:
    try:
        return _parse_timestamp(record["submitted"])
    except ValueError:
        return _MIN_TIME


def _rank(record) -> int:
    return 2 if record["verified"] else 1 if record["checked"] else 0


def _same_text(a, b) -> bool:
    return a["text"] == b["text"] and bool(a["blank"]) == bool(b["blank"])


def _same_meta(a, b) -> bool:
    return (all(a[field] == b[field] for field in ("engine", "prompt_version", "confidence"))
            and _time(a) == _time(b))


def same_record(a, b) -> bool:
    """True when two records agree on everything reconciliation looks at."""
    return (_same_text(a, b) and _same_meta(a, b)
            and bool(a["verified"]) == bool(b["verified"]) and bool(a["checked"]) == bool(b["checked"]))


def reconcile(index, incoming, *, superseded=False):
    """Return the record both stores should hold for one page key.

    ``index`` is the record already kept (the index, or the file an export would replace) and may be
    None. ``superseded`` says the incoming record is an older revision the index already replaced;
    such a record never wins on its rank or date.
    """
    if index is None:
        return incoming
    if incoming is None:
        return index
    if _same_text(index, incoming):
        newer = (_rank(incoming), _time(incoming)) > (_rank(index), _time(index))
        base = incoming if newer else index
        return {**base, "verified": bool(index["verified"] or incoming["verified"]),
                "checked": bool(index["checked"] or incoming["checked"])}
    if superseded:
        return index

    def order(record):
        return _rank(record), _time(record), record["text"]

    return incoming if order(incoming) > order(index) else index


def _row_record(row) -> dict:
    return {
        "page_key": row["page_key"],
        "engine": row["engine"],
        "prompt_version": row["prompt_version"],
        "text": row["text"],
        "confidence": row["confidence"],
        "blank": bool(row["blank"]),
        "verified": bool(row["verified"]),
        "checked": bool(row["checked"]) if "checked" in row.keys() else False,
        "submitted": row["submitted"],
    }


def _superseded(db, item, current_id) -> bool:
    """True when the index once held this exact revision, at least as strong, and has since replaced it.

    Flags are updated in place, so a history row shows what the index knew when the text was replaced.
    A copy verified or checked elsewhere after that is new evidence and is not superseded.
    """
    rows = db.execute(
        "SELECT * FROM transcript WHERE page_key = ? AND text = ? AND blank = ? AND id != ?",
        (item["page_key"], item["text"], int(item["blank"]), current_id),
    )
    when, rank = _time(item), _rank(item)
    return any(_time(row) == when and _rank(_row_record(row)) >= rank for row in rows)


# --- files -----------------------------------------------------------------------------------

def _validate_dir(folder: Path, db):
    try:
        paths.validate_db(folder, store._source_roots(db))
    except ValueError as exc:
        raise ValueError(str(exc).replace("KAG database", "Transcripts directory")) from exc
    node = check_node(folder)
    if node is not None and not stat.S_ISDIR(node.st_mode):
        raise ValueError(f"Transcripts path must be a directory: {folder}")


def _files(db, key):
    if not store._table_sql(db, "transcribe_page"):
        return []
    rows = db.execute(
        f"""SELECT s.scope_id, d.relpath, t.page
            FROM transcribe_page t
            JOIN document d ON d.id = t.document
            JOIN source s ON s.id = d.source
            WHERE t.page_key = ? AND {store.active(db)}
            ORDER BY s.scope_id, d.relpath, t.page""",
        (key,),
    ).fetchall()
    return [{"scope_id": row["scope_id"], "relpath": row["relpath"], "page": row["page"]} for row in rows]


def _payload(record, files) -> bytes:
    payload = {
        "format": FORMAT,
        "page_key": record["page_key"],
        "files": files,
        "engine": record["engine"],
        "prompt_version": record["prompt_version"],
        "text": record["text"],
        "confidence": record["confidence"],
        "blank": bool(record["blank"]),
        "verified": bool(record["verified"]),
        "checked": bool(record["checked"]),
        "submitted": record["submitted"],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _replace(target: Path, content: bytes):
    temp = target.with_name(f".rl-transcript-{uuid4().hex}.tmp")
    try:
        publish(temp, content)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(temp, target)
                break
            except PermissionError:  # usually another process reading the file for a moment
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_PAUSE * 2 ** attempt)
    finally:
        temp.unlink(missing_ok=True)


def _write_if_changed(target: Path, content: bytes) -> bool:
    node = check_node(target)
    if node is not None:
        if not stat.S_ISREG(node.st_mode):
            raise ValueError(f"Expected a regular file: {target}")
        existing, _ = read_stable(target, max_bytes=transcribe.MAX_SUBMISSION_BYTES)
        if existing == content:
            return False
    else:
        try:
            publish(target, content)
            return True
        except FileExistsError:
            pass
    _replace(target, content)
    return True


def _validate_data(data) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Transcript file must contain a JSON object")
    if type(data.get("format")) is int and data["format"] > FORMAT:
        raise FutureFormat(f"{NEWER} (format {data['format']})")
    if type(data.get("format")) is not int or data["format"] != FORMAT:
        raise ValueError(f"Unsupported transcript format: {data.get('format')!r}")
    key = data.get("page_key")
    if not isinstance(key, str) or not _PAGE_KEY.fullmatch(key):
        raise ValueError("Invalid transcription page key")
    engine = data.get("engine")
    if not isinstance(engine, str):
        raise ValueError("Expected engine string")
    engine = engine.strip()
    if not engine or len(engine) > 120 or any(not char.isprintable() for char in engine):
        raise ValueError("Invalid engine name")
    prompt_version = data.get("prompt_version")
    if not isinstance(prompt_version, str):
        raise ValueError("Expected prompt_version string")
    prompt_version = prompt_version.strip()
    if not prompt_version or len(prompt_version) > 64 or any(not char.isprintable() for char in prompt_version):
        raise ValueError("Invalid prompt_version")
    text = data.get("text")
    confidence = data.get("confidence")
    blank = data.get("blank")
    if not isinstance(text, str) or type(blank) is not bool or (not blank and not text.strip()):
        raise ValueError(f"Expected text and a boolean blank flag for {key}")
    if blank and text.strip():
        raise ValueError(f"A blank transcript must have empty text: {key}")
    if (not isinstance(confidence, str) or confidence not in transcribe.CONFIDENCE
            or len(text.encode("utf-8")) > transcribe.MAX_TEXT_BYTES):
        raise ValueError(f"Invalid confidence or excessive text for {key}")
    verified = data.get("verified")
    checked = data.get("checked")
    if type(verified) is not bool or type(checked) is not bool:
        raise ValueError(f"Expected boolean verified and checked flags for {key}")
    submitted = data.get("submitted")
    _parse_timestamp(submitted)
    if "files" in data:
        files = data["files"]
        if not isinstance(files, list):
            raise ValueError("Expected files list")
        for item in files:
            if (not isinstance(item, dict) or not isinstance(item.get("scope_id"), str)
                    or not isinstance(item.get("relpath"), str)
                    or type(item.get("page")) is not int or item["page"] < 1):
                raise ValueError("Invalid files entry")
    return {"page_key": key, "engine": engine, "prompt_version": prompt_version, "text": text,
            "confidence": confidence, "blank": blank, "verified": verified, "checked": checked,
            "submitted": submitted}


def _parse(content: bytes) -> dict:
    try:
        data = json.loads(content)
    except RecursionError as exc:
        raise ValueError("Transcript file is nested too deeply") from exc
    return _validate_data(data)


def _validate_file(entry: Path) -> dict:
    content, _ = read_stable(entry, max_bytes=transcribe.MAX_SUBMISSION_BYTES)
    return _parse(content)


def _read(entry: Path):
    """Read one file as (record, None) or (None, error); never raises for a bad file."""
    try:
        return _validate_file(entry), None
    except FILE_ERRORS as exc:
        return None, _message(exc)


def _listing(folder: Path):
    """Return {name: (size, mtime_ns)} of the transcript files in a folder, or None when it is absent."""
    node = check_node(folder)
    if node is None:
        return None
    if not stat.S_ISDIR(node.st_mode):
        raise ValueError(f"Transcripts path must be a directory: {folder}")
    found = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith(".") or not entry.name.endswith(".json"):
                continue
            info = entry.stat(follow_symlinks=False)
            found[entry.name] = (info.st_size, info.st_mtime_ns)
    return found


def _fingerprint(node) -> str:
    return f"{node.st_dev}:{node.st_ino}:{node.st_mtime_ns}"


# --- the index side --------------------------------------------------------------------------

def _activate_if_needed(db, key: str, current, *, force: bool):
    pages = db.execute(
        f"""SELECT t.document, t.page, d.relpath, d.kind, p.needs_transcription
            FROM transcribe_page t
            JOIN document d ON d.id = t.document
            JOIN page p ON p.document = t.document AND p.page = t.page
            WHERE t.page_key = ? AND {store.active(db)}""",
        (key,),
    ).fetchall()
    for page in pages:
        if not force and page["needs_transcription"] == 0:
            chunks = db.execute(
                "SELECT transcript FROM transcript_chunk WHERE document = ? AND page = ?",
                (page["document"], page["page"]),
            ).fetchall()
            if current["blank"] and not chunks:
                continue
            if not current["blank"] and chunks and all(row["transcript"] == current["id"] for row in chunks):
                continue
        locator = store._locator(page["relpath"], page["kind"], page["page"])
        transcribe._activate_page(db, page["document"], page["page"], locator, current)


def _insert_imported(db, item: dict):
    key = item["page_key"]
    cursor = db.execute(
        """INSERT INTO transcript(page_key, engine, prompt_version, text, confidence, blank,
                                  verified, checked, submitted)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (key, item["engine"], item["prompt_version"], item["text"], item["confidence"],
         int(item["blank"]), int(item["verified"]), int(item["checked"]), item["submitted"]),
    )
    db.execute("INSERT OR REPLACE INTO transcript_current VALUES (?, ?)", (key, cursor.lastrowid))
    db.execute("INSERT OR REPLACE INTO transcribe_export VALUES (?, ?)", (key, item["prompt_version"]))
    _activate_if_needed(db, key, transcribe._current(db, key), force=True)


def _import_record(db, item: dict):
    """Reconcile one file record with the index. Returns (outcome, the file already holds the winner)."""
    key = item["page_key"]
    row = transcribe._current(db, key)
    if row is None:
        _insert_imported(db, item)
        return "imported", True
    index = _row_record(row)
    superseded = not _same_text(index, item) and _superseded(db, item, row["id"])
    winner = reconcile(index, item, superseded=superseded)
    if same_record(winner, index):
        db.execute("INSERT OR IGNORE INTO transcribe_export VALUES (?, ?)", (key, row["prompt_version"]))
        _activate_if_needed(db, key, row, force=False)
        return "unchanged", same_record(winner, item)
    if _same_text(winner, index) and _same_meta(winner, index):
        db.execute("UPDATE transcript SET verified = ?, checked = ? WHERE id = ?",
                   (int(winner["verified"]), int(winner["checked"]), row["id"]))
        db.execute("INSERT OR IGNORE INTO transcribe_export VALUES (?, ?)", (key, row["prompt_version"]))
        _activate_if_needed(db, key, transcribe._current(db, key), force=False)
        return "updated", same_record(winner, item)
    _insert_imported(db, winner)
    return ("updated" if _same_text(winner, index) else "imported"), same_record(winner, item)


def _apply_batch(index_path, parsed, counts, *, default):
    """Apply already read files in one short write transaction."""
    with store.connect(index_path, write=True, auto_import=False) as db:
        for name, info, record, error in parsed:
            if record is not None:
                db.execute("SAVEPOINT transcript_file")
                try:
                    outcome, holds = _import_record(db, record)
                except Exception as exc:  # one bad record must not undo the batch or block later writes
                    db.execute("ROLLBACK TO transcript_file")
                    record, error = None, f"Could not restore: {_message(exc)}"
                finally:
                    db.execute("RELEASE transcript_file")
            if record is not None:
                counts[outcome] += 1
                if default:
                    if holds:  # the file already is the current revision: nothing to write back
                        db.execute("DELETE FROM transcript_unsaved WHERE page_key = ?", (record["page_key"],))
                    else:      # the index holds something stronger: write it back to the folder
                        db.execute("INSERT OR IGNORE INTO transcript_unsaved VALUES (?)", (record["page_key"],))
            else:
                counts["errors"].append({"file": name, "error": error})
            if default and info is not None:
                db.execute("INSERT OR REPLACE INTO transcript_file VALUES (?, ?, ?, ?)",
                           (name, info[0], info[1], error))


def _import_dir(index_path, folder: Path, names, listing, counts, *, default):
    """Read and apply transcript files in batches; the writer is held only to apply each batch."""
    for offset in range(0, len(names), IMPORT_BATCH):
        parsed = []
        for name in names[offset:offset + IMPORT_BATCH]:
            try:
                record, error = _read(within(folder, name))
            except FILE_ERRORS as exc:
                record, error = None, _message(exc)
            parsed.append((name, listing.get(name), record, error))
        _apply_batch(index_path, parsed, counts, default=default)


def _new_counts():
    return {"imported": 0, "updated": 0, "unchanged": 0, "rules_imported": 0, "rules_unchanged": 0,
            "permissions_imported": 0, "permissions_unchanged": 0, "errors": []}


# --- rules.json ------------------------------------------------------------------------------

def _rules_payload(db) -> bytes:
    rules = []
    if store._table_sql(db, "transcribe_override"):
        rows = db.execute("SELECT pattern, mode FROM transcribe_override ORDER BY id").fetchall()
        rules = [{"pattern": row["pattern"], "mode": row["mode"]} for row in rows]
    permissions = []
    if store._table_sql(db, "transcribe_permission"):
        rows = db.execute(
            "SELECT scope_kind, scope_id, mode FROM transcribe_permission ORDER BY scope_kind, scope_id"
        ).fetchall()
        permissions = [
            {"scope_kind": row["scope_kind"], "scope_id": row["scope_id"], "mode": row["mode"]}
            for row in rows
        ]
    return (json.dumps({"format": FORMAT, "rules": rules, "permissions": permissions},
                       ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def export_rules(index_path, out=None) -> dict:
    """Write current transcribe_override rules and transcribe_permission rows to rules.json.

    In the default folder a rules.json this index has not read yet is merged first (see _save_rules).
    """
    folder = paths.normalize(out) if out is not None else default_dir(index_path)
    if folder == default_dir(index_path):
        try:
            changed = _save_rules(index_path)
        except FILE_ERRORS as exc:
            _rules_failed(index_path, exc)
            raise
        return {"directory": str(folder), "exported": int(changed), "unchanged": int(not changed)}
    with store.connect(index_path) as db:
        _validate_dir(folder, db)
        folder.mkdir(parents=True, exist_ok=True)
        changed = _write_if_changed(within(folder, RULES_FILE), _rules_payload(db))
    return {"directory": str(folder), "exported": int(changed), "unchanged": int(not changed)}


def _validate_rules_file(entry: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    content, _ = read_stable(entry, max_bytes=MAX_RULES_BYTES)
    try:
        data = json.loads(content)
    except RecursionError as exc:
        raise ValueError("Rules file is nested too deeply") from exc
    if not isinstance(data, dict):
        raise ValueError("Rules file must contain a JSON object")
    if type(data.get("format")) is int and data["format"] > FORMAT:
        raise FutureFormat(f"{NEWER} (rules format {data['format']})")
    if type(data.get("format")) is not int or data["format"] != FORMAT:
        raise ValueError(f"Unsupported rules format: {data.get('format')!r}")
    raw_rules = data.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError("Expected rules list")
    rules = []
    for item in raw_rules:
        if not isinstance(item, dict):
            raise ValueError("Each rule must be a JSON object")
        pattern = item.get("pattern")
        mode = item.get("mode")
        if not isinstance(pattern, str) or len(pattern) > 1024 or any(not c.isprintable() for c in pattern):
            raise ValueError("Invalid rule pattern")
        normalized = paths.normalize_globs([pattern])[0]
        if not normalized:
            raise ValueError("Empty rule pattern")
        if not isinstance(mode, str) or mode not in _RULE_MODES:
            raise ValueError(f"Invalid rule mode: {mode!r}")
        rules.append((normalized, mode))
    permissions = []
    if "permissions" in data:
        raw_permissions = data["permissions"]
        if not isinstance(raw_permissions, list):
            raise ValueError("Expected permissions list")
        for item in raw_permissions:
            if not isinstance(item, dict):
                raise ValueError("Each permission must be a JSON object")
            scope_kind = item.get("scope_kind")
            scope_id = item.get("scope_id")
            mode = item.get("mode")
            if not isinstance(scope_kind, str) or scope_kind not in store.SCOPES:
                raise ValueError(f"Invalid permission scope_kind: {scope_kind!r}")
            if (not isinstance(scope_id, str) or not scope_id.strip() or scope_id != scope_id.strip()
                    or len(scope_id) > 256 or any(not c.isprintable() for c in scope_id)):
                raise ValueError("Invalid permission scope_id")
            if not isinstance(mode, str) or mode not in _PERMISSION_MODES:
                raise ValueError(f"Invalid permission mode: {mode!r}")
            permissions.append((scope_kind, scope_id, mode))
    return rules, permissions


def _import_permissions(db, permissions: list[tuple[str, str, str]]) -> tuple[int, int]:
    existing = {
        (row[0], row[1])
        for row in db.execute("SELECT scope_kind, scope_id FROM transcribe_permission")
    }
    imported = unchanged = 0
    for scope_kind, scope_id, mode in permissions:
        if (scope_kind, scope_id) in existing:
            unchanged += 1
            continue
        db.execute(
            "INSERT INTO transcribe_permission(scope_kind, scope_id, mode) VALUES (?, ?, ?)",
            (scope_kind, scope_id, mode),
        )
        existing.add((scope_kind, scope_id))
        imported += 1
    return imported, unchanged


def _import_rules(db, rules: list[tuple[str, str]]) -> tuple[int, int]:
    existing = {row[0] for row in db.execute("SELECT pattern FROM transcribe_override")}
    imported = unchanged = 0
    for pattern, mode in rules:
        if pattern in existing:
            unchanged += 1
            continue
        db.execute("INSERT INTO transcribe_override(pattern, mode) VALUES (?, ?)", (pattern, mode))
        existing.add(pattern)
        imported += 1
    return imported, unchanged


def _import_rules_file(index_path, folder: Path, counts, info=None):
    """Import rules.json as 1.5.0 always has: add missing rules and permissions, never change one."""
    try:
        rules, permissions = _validate_rules_file(within(folder, RULES_FILE))
        error = None
    except FILE_ERRORS as exc:
        rules = permissions = None
        error = _message(exc)
        counts["errors"].append({"file": RULES_FILE, "error": error})
    with store.connect(index_path, write=True, auto_import=False) as db:
        if rules is not None:
            counts["permissions_imported"], counts["permissions_unchanged"] = _import_permissions(db, permissions)
            counts["rules_imported"], counts["rules_unchanged"] = _import_rules(db, rules)
        if info is not None:  # the default folder: remember that this version was read
            db.execute("INSERT OR REPLACE INTO transcript_file VALUES (?, ?, ?, ?)",
                       (RULES_FILE, info[0], info[1], error))


def _save_rules(index_path) -> bool:
    """Bring rules.json in the default folder up to date with the index. Returns whether it was written.

    A rules.json this index has not read yet (new, changed, or from before 1.5.0) is merged first:
    its missing rules and permissions are added, and an entry the index already has keeps the index's
    mode (as every import does). A file that cannot be read is moved aside before the merged rules are
    written. A file from a newer version is kept and not written. Raises on file errors; the caller
    records them.
    """
    folder = default_dir(index_path)
    target = within(folder, RULES_FILE)
    node = check_node(target)
    with store.connect(index_path) as db:
        known = db.execute("SELECT size, mtime_ns, error FROM transcript_file WHERE name = ?",
                           (RULES_FILE,)).fetchone()
    if node is not None:
        if not stat.S_ISREG(node.st_mode):
            raise ValueError(f"Expected a regular file: {target}")
        if known is None or known[2] is not None or (node.st_size, node.st_mtime_ns) != (known[0], known[1]):
            try:
                rules, permissions = _validate_rules_file(target)
            except FutureFormat:
                raise
            except (ValueError, OverflowError, RecursionError, BudgetExceeded):
                rules = permissions = None
            if rules is not None:
                with store.connect(index_path, write=True, auto_import=False) as db:
                    _import_permissions(db, permissions)
                    _import_rules(db, rules)
            else:
                os.replace(target, target.with_name(f"{RULES_FILE}.unreadable-{uuid4().hex[:8]}"))
                node = None
    with store.connect(index_path) as db:
        payload = _rules_payload(db)
        empty = not json.loads(payload)["rules"] and not json.loads(payload)["permissions"]
        if not (node is None and empty):
            _validate_dir(folder, db)
    written = False
    if not (node is None and empty):  # no rules and no file: nothing to keep
        folder.mkdir(parents=True, exist_ok=True)
        written = _write_if_changed(target, payload)
    with store.connect(index_path, write=True, auto_import=False) as db:
        if _rules_payload(db) == payload:  # a rule changed meanwhile stays flagged for the next write
            db.execute("DELETE FROM transcript_state WHERE key IN ('rules_unsaved', 'rules_error', 'rules_retry_after')")
        try:
            info = target.stat()
        except FileNotFoundError:
            db.execute("DELETE FROM transcript_file WHERE name = ?", (RULES_FILE,))
        else:
            db.execute("INSERT OR REPLACE INTO transcript_file VALUES (?, ?, ?, NULL)",
                       (RULES_FILE, info.st_size, info.st_mtime_ns))
    return written


def _rules_failed(index_path, exc):
    """Record a failed rules.json save for sync; automatic retries wait.

    The file's size and time are recorded with the error, so write opens during the pause do not
    see it as changed (pending) and rerun the catch-up each time. The error makes the next save
    read the file again before writing, so nothing in it is skipped. A newer version's file is not
    merged again until it changes.
    """
    _set_state(index_path, rules_error=_message(exc), rules_retry_after=(_now() + RETRY).isoformat())
    try:
        info = within(default_dir(index_path), RULES_FILE).stat()
    except (OSError, ValueError):
        return
    if stat.S_ISREG(info.st_mode):
        with store.connect(index_path, write=True, auto_import=False) as db:
            db.execute("INSERT OR REPLACE INTO transcript_file VALUES (?, ?, ?, ?)",
                       (RULES_FILE, info.st_size, info.st_mtime_ns, _message(exc)))


def _save_rules_quietly(index_path):
    """_save_rules for automatic use: failures are recorded for sync and retried after a pause."""
    try:
        _save_rules(index_path)
    except FILE_ERRORS as exc:
        _rules_failed(index_path, exc)


# --- state -----------------------------------------------------------------------------------

def _state(db) -> dict:
    if not store._table_sql(db, "transcript_state"):
        return {}
    return {row[0]: row[1] for row in db.execute("SELECT key, value FROM transcript_state")}


def _set_state(index_path, **values):
    """Store, or clear with None, state values; writes only when something differs."""
    with store.connect(index_path) as db:
        current = _state(db)
    if all(current.get(key) == value for key, value in values.items()):
        return
    with store.connect(index_path, write=True, auto_import=False) as db:
        for key, value in values.items():
            if value is None:
                db.execute("DELETE FROM transcript_state WHERE key = ?", (key,))
            else:
                db.execute("INSERT OR REPLACE INTO transcript_state VALUES (?, ?)", (key, value))


def _backing_off(state, name="export_retry_after") -> bool:
    retry = state.get(name)
    if not retry:
        return False
    try:
        return _parse_timestamp(retry) > _now()
    except ValueError:
        return False


def _record_export(index_path, errors):
    """Remember a failed export to the default folder (sync shows it, automatic retries wait), or clear it."""
    if errors:
        _set_state(index_path, export_error=f"{errors[0]['file']}: {errors[0]['error']}",
                   export_retry_after=(_now() + RETRY).isoformat())
        return
    with store.connect(index_path) as db:
        empty = (not store._table_sql(db, "transcript_unsaved")
                 or not db.execute("SELECT 1 FROM transcript_unsaved LIMIT 1").fetchone())
    if empty:
        _set_state(index_path, export_error=None, export_retry_after=None)


# --- export ----------------------------------------------------------------------------------

def _fetch(db, keys):
    placeholders = ", ".join("?" for _ in keys)
    rows = db.execute(
        f"""SELECT t.* FROM transcript_current c JOIN transcript t ON t.id = c.transcript
            WHERE c.page_key IN ({placeholders}) ORDER BY c.page_key""",
        keys,
    ).fetchall()
    items = []
    for row in rows:
        record = _row_record(row)
        items.append({"key": row["page_key"], "id": row["id"], "record": record,
                      "payload": _payload(record, _files(db, row["page_key"]))})
    return items


def _batches(index_path, keys, source):
    """Yield (current transcripts, keys without one), each batch read in its own short transaction."""
    if keys is not None:
        for offset in range(0, len(keys), EXPORT_BATCH):
            chunk = keys[offset:offset + EXPORT_BATCH]
            with store.connect(index_path) as db:
                if not store._table_sql(db, "transcript_current"):
                    return
                items = _fetch(db, chunk)
            yield items, sorted(set(chunk) - {item["key"] for item in items})
        return
    after = ""
    while True:
        with store.connect(index_path) as db:
            if not store._table_sql(db, source):
                return
            chunk = [row[0] for row in db.execute(
                f"SELECT page_key FROM {source} WHERE page_key > ? ORDER BY page_key LIMIT ?",
                (after, EXPORT_BATCH))]
            if not chunk:
                return
            items = _fetch(db, chunk)
        yield items, sorted(set(chunk) - {item["key"] for item in items})
        after = chunk[-1]


def _write_one(target: Path, item, *, decided=False):
    """Write one transcript unless the file there wins. Returns an outcome, or ("file", record)."""
    node = check_node(target)
    if node is None:
        try:
            publish(target, item["payload"])
            return "exported"
        except FileExistsError:
            node = check_node(target)
    if node is None or not stat.S_ISREG(node.st_mode):
        raise ValueError(f"Expected a regular file: {target}")
    try:
        existing, _ = read_stable(target, max_bytes=transcribe.MAX_SUBMISSION_BYTES)
    except BudgetExceeded:
        existing = None
    if existing == item["payload"]:
        return "unchanged"
    record = None
    if existing is not None:
        try:
            record = _parse(existing)
        except FutureFormat:
            return "kept"
        except (ValueError, OverflowError):
            record = None
    if record is None or record["page_key"] != item["key"]:
        # Not a readable record of this page: keep its bytes under another name, then write.
        os.replace(target, target.with_name(f"{target.name}.unreadable-{uuid4().hex[:8]}"))
        publish(target, item["payload"])
        return "moved_aside"
    if not decided and not same_record(reconcile(record, item["record"]), item["record"]):
        return "file", record
    if record["verified"] and not item["record"]["verified"]:
        # The index decided against a verified copy (for example after --replace-verified): keep it aside.
        os.replace(target, target.with_name(f"{target.name}.replaced-{uuid4().hex[:8]}"))
        publish(target, item["payload"])
        return "moved_aside"
    _replace(target, item["payload"])
    return "exported"


def _export_items(folder, items, counts, *, decided=False):
    """Write a batch of transcripts; return what is now on disk and the file records that win."""
    saved, winners = [], []
    for item in items:
        try:
            target = within(folder, f"{item['key']}.json")
            outcome = _write_one(target, item, decided=decided)
        except FILE_ERRORS as exc:
            counts["errors"].append({"file": f"{item['key']}.json", "error": _message(exc)})
            continue
        if isinstance(outcome, tuple):
            winners.append(outcome[1])
            continue
        counts[outcome] += 1
        if outcome == "kept":  # a newer version's file stays, so this page is not saved: keep it queued
            counts["errors"].append({"file": f"{item['key']}.json",
                                     "error": f"{NEWER}; kept as it is, so this page is not saved"})
            continue
        saved.append((item, target))
    return saved, winners


def _settle(index_path, saved, missing, *, default):
    """Empty the queue for files that now hold the current revision, and remember their state."""
    if not default or not (saved or missing):
        return
    with store.connect(index_path, write=True, auto_import=False) as db:
        for item, target in saved:
            record = item["record"]
            db.execute(
                """DELETE FROM transcript_unsaved WHERE page_key = ? AND EXISTS (
                       SELECT 1 FROM transcript_current c JOIN transcript t ON t.id = c.transcript
                       WHERE c.page_key = ? AND t.id = ? AND t.verified = ? AND t.checked = ?)""",
                (item["key"], item["key"], item["id"], int(record["verified"]), int(record["checked"])),
            )
            try:
                info = target.stat()
            except OSError:
                continue
            db.execute("INSERT OR REPLACE INTO transcript_file VALUES (?, ?, ?, NULL)",
                       (target.name, info.st_size, info.st_mtime_ns))
        db.executemany(
            """DELETE FROM transcript_unsaved WHERE page_key = ?
               AND NOT EXISTS (SELECT 1 FROM transcript_current WHERE page_key = ?)""",
            ((key, key) for key in missing),
        )


def _export(index_path, folder: Path, keys=None, *, source="transcript_current") -> dict:
    """Write current transcripts to a folder in batches, applying the reconciliation rule per file."""
    default = folder == default_dir(index_path)
    counts = {"exported": 0, "unchanged": 0, "imported": 0, "kept": 0, "moved_aside": 0, "errors": []}
    with store.connect(index_path) as db:
        _validate_dir(folder, db)
    folder.mkdir(parents=True, exist_ok=True)
    for items, missing in _batches(index_path, keys, source):
        saved, winners = _export_items(folder, items, counts)
        if winners and not default:
            counts["kept"] += len(winners)  # another folder: keep the stronger file and say so
        elif winners:
            # The default folder holds a stronger record: bring it into the index, then write the result.
            with store.connect(index_path, write=True, auto_import=False) as db:
                for record in winners:
                    if _import_record(db, record)[0] != "unchanged":
                        counts["imported"] += 1
                again = _fetch(db, [record["page_key"] for record in winners])
            more, _ = _export_items(folder, again, counts, decided=True)
            saved += more
        _settle(index_path, saved, missing, default=default)
    counts["total"] = counts["exported"] + counts["unchanged"]
    return {"directory": str(folder), **counts, "skipped": len(counts["errors"])}


def export_keys(index_path, keys, out=None) -> dict:
    """Write or refresh permanent files for the given page keys (after submit, verify and check).

    Raises when a file could not be written; the key stays queued, so a later write retries it.
    """
    unique_keys = list(dict.fromkeys(keys))
    folder = paths.normalize(out) if out is not None else default_dir(index_path)
    default = folder == default_dir(index_path)
    if not unique_keys:
        return {"directory": str(folder), "exported": 0, "unchanged": 0, "total": 0}
    try:
        result = _export(index_path, folder, unique_keys)
    except FILE_ERRORS as exc:
        if default:
            _record_export(index_path, [{"file": "transcripts folder", "error": _message(exc)}])
        raise
    if default:
        _record_export(index_path, result["errors"])
    if result["errors"]:
        first = result["errors"][0]
        raise ValueError(f"Could not save {first['file']}: {first['error']}")
    return result


def export_transcripts(index_path, out=None) -> dict:
    """Write all current transcripts and the override rules in the index to JSON files."""
    folder = paths.normalize(out) if out is not None else default_dir(index_path)
    result = _export(index_path, folder)
    if folder == default_dir(index_path):
        _record_export(index_path, result["errors"])
        try:
            _save_rules(index_path)
        except FILE_ERRORS as exc:
            _rules_failed(index_path, exc)
            result["errors"].append({"file": RULES_FILE, "error": _message(exc)})
            result["skipped"] = len(result["errors"])
    else:
        with store.connect(index_path) as db:
            _write_if_changed(within(folder, RULES_FILE), _rules_payload(db))
    return result


# --- import and the automatic merge ----------------------------------------------------------

def _merge_default(index_path, *, force=False):
    """Merge new or changed files of the default folder into the index. Returns the counts."""
    folder = default_dir(index_path)
    counts = _new_counts()
    try:
        listing = _listing(folder)
        node = check_node(folder)
    except FILE_ERRORS as exc:
        _set_state(index_path, folder_error=_message(exc), folder=None)
        return counts
    listing = listing or {}
    with store.connect(index_path) as db:
        known = {row[0]: (row[1], row[2]) for row in
                 db.execute("SELECT name, size, mtime_ns FROM transcript_file")}
        fresh = not db.execute("SELECT 1 FROM transcript LIMIT 1").fetchone()
    changed = sorted(name for name, info in listing.items() if force or known.get(name) != info)
    removed = sorted(set(known) - set(listing))
    if RULES_FILE in changed:
        changed.remove(RULES_FILE)
        if fresh or force:  # report what a restore or an import command adds
            _import_rules_file(index_path, folder, counts)
        # Merged (missing entries added) and written back by _save_rules; never overwritten unread.
        _set_state(index_path, rules_unsaved="1")
    if changed:
        _import_dir(index_path, folder, changed, listing, counts, default=True)
    if RULES_FILE in removed:
        removed.remove(RULES_FILE)
        with store.connect(index_path, write=True, auto_import=False) as db:
            db.execute("DELETE FROM transcript_file WHERE name = ?", (RULES_FILE,))
        _set_state(index_path, rules_unsaved="1")
    if removed:
        # A permanent file disappeared: forget it, and write it again if the index still has the page.
        with store.connect(index_path, write=True, auto_import=False) as db:
            for name in removed:
                db.execute("DELETE FROM transcript_file WHERE name = ?", (name,))
                db.execute("""INSERT OR IGNORE INTO transcript_unsaved
                              SELECT page_key FROM transcript_current WHERE page_key = ?""", (name[:-5],))
    settled = node is not None and _now().timestamp() * 1e9 - node.st_mtime_ns > SETTLED
    _set_state(index_path, folder_error=None, folder=_fingerprint(node) if settled else None)
    return counts


def pending(db, index_path) -> bool:
    """Cheap check inside a write open: has the default folder changed, or is a transcript unsaved?"""
    if not store._table_sql(db, "transcript_unsaved"):
        return False
    state = _state(db)
    if _backing_off(state, "restore_retry_after"):
        return False
    if not _backing_off(state) and db.execute("SELECT 1 FROM transcript_unsaved LIMIT 1").fetchone():
        return True
    if "rules_unsaved" in state and not _backing_off(state, "rules_retry_after"):
        return True
    folder = default_dir(index_path)
    try:
        node = check_node(folder)
        if node is not None and not stat.S_ISDIR(node.st_mode):
            raise ValueError(f"Transcripts path must be a directory: {folder}")
    except FILE_ERRORS as exc:
        return state.get("folder_error") != _message(exc)
    if "folder_error" in state:
        return True
    if node is None:
        return bool(db.execute("SELECT 1 FROM transcript_file LIMIT 1").fetchone())
    if state.get("folder") != _fingerprint(node):
        return True
    # A file overwritten in place (a sync tool, an editor, a fixed broken file) leaves the folder's own
    # time unchanged: compare the size and time of every file with what was last read or written.
    # This lists the folder only (no file is opened): about 10 ms for 1,200 files on Windows.
    try:
        listing = _listing(folder) or {}
    except FILE_ERRORS:
        return True
    known = {row[0]: (row[1], row[2]) for row in db.execute("SELECT name, size, mtime_ns FROM transcript_file")}
    return listing != known


def _save_unsaved(index_path):
    """Write queued transcripts to the default folder. Returns (written, errors); never raises."""
    try:
        result = _export(index_path, default_dir(index_path), source="transcript_unsaved")
        errors, written = result["errors"], result["exported"]
    except FILE_ERRORS as exc:
        errors, written = [{"file": "transcripts folder", "error": _message(exc)}], 0
    _record_export(index_path, errors)
    return written, errors


def catch_up(index_path):
    """Merge the default folder, then save unsaved transcripts. Never raises: the caller's write goes on."""
    try:
        _merge_default(index_path)
        with store.connect(index_path) as db:
            waiting = (not _backing_off(_state(db))
                       and db.execute("SELECT 1 FROM transcript_unsaved LIMIT 1").fetchone())
        if waiting:
            _save_unsaved(index_path)
        with store.connect(index_path) as db:
            state = _state(db)
        if "rules_unsaved" in state and not _backing_off(state, "rules_retry_after"):
            _save_rules_quietly(index_path)
        _set_state(index_path, restore_error=None, restore_retry_after=None)
    except Exception as exc:  # noqa: BLE001 - recorded for sync, retried after a pause
        try:
            _set_state(index_path, restore_error=_message(exc),
                       restore_retry_after=(_now() + RETRY).isoformat())
        except Exception:  # noqa: BLE001 - the index itself is unavailable; the caller will see that
            pass


def import_transcripts(index_path, from_dir=None) -> dict:
    """Import per-page transcript JSON files into the index, then save the winners in the default folder."""
    default = default_dir(index_path)
    folder = paths.normalize(from_dir) if from_dir is not None else default
    node = check_node(folder)
    if folder != default:
        if node is None or not stat.S_ISDIR(node.st_mode):
            raise ValueError(f"Transcripts directory does not exist: {folder}")
    else:
        if node is None:
            return {"directory": str(folder), "imported": 0, "updated": 0, "unchanged": 0,
                    "skipped": 0, "errors": []}
        if not stat.S_ISDIR(node.st_mode):
            raise ValueError(f"Transcripts path must be a directory: {folder}")
    if folder == default:
        counts = _merge_default(index_path, force=True)  # every file again, failed ones included
    else:
        counts = _new_counts()
        try:
            listing = _listing(folder) or {}
        except OSError as exc:
            raise ValueError(f"Could not read transcripts directory {folder}: {exc}") from exc
        if RULES_FILE in listing:
            _import_rules_file(index_path, folder, counts)
        names = sorted(name for name in listing if name != RULES_FILE)
        if names:
            _import_dir(index_path, folder, names, {}, counts, default=False)
        _merge_default(index_path)  # the default folder may hold records this index does not have
    result = {"directory": str(folder), **counts, "skipped": len(counts["errors"])}
    result["saved"], errors = _save_unsaved(index_path)
    _save_rules_quietly(index_path)
    with store.connect(index_path) as db:
        rules_error = _state(db).get("rules_error")
    if rules_error:
        errors = errors + [{"file": RULES_FILE, "error": rules_error}]
    if errors:
        result["export_warning"] = f"Could not save {errors[0]['file']}: {errors[0]['error']}"
    return result


# --- sync ------------------------------------------------------------------------------------

def sync_items(db, cli):
    """At most one sync item, when saved transcripts could not be restored or written. Read-only."""
    if not store._table_sql(db, "transcript_state") or not store._table_sql(db, "transcript_file"):
        return []
    state = _state(db)
    rows = db.execute("SELECT name, error FROM transcript_file WHERE error IS NOT NULL ORDER BY name").fetchall()
    failed = [row for row in rows if not row[1].startswith(NEWER)]
    newer = [row[0] for row in rows if row[1].startswith(NEWER)]
    unsaved = db.execute("SELECT count(*) FROM transcript_unsaved").fetchone()[0]
    members = [row[0] for row in failed] + [f"{name} (newer version)" for name in newer]
    problems = [f"{row[0]}: {row[1]}" for row in failed[:1]]
    if newer:
        problems.append(f"{len(newer)} files were written by a newer version and are kept as they are")
    if "restore_error" in state:
        members.append("automatic restore")
        problems.append(state["restore_error"])
    if "folder_error" in state:
        members.append("transcripts folder")
        problems.append(state["folder_error"])
    if unsaved and "export_error" in state:
        members.append(f"{unsaved} pages not saved")
        problems.append(state["export_error"])
        if NEWER in state["export_error"]:
            newer.append(state["export_error"].split(":")[0])
    if "rules_error" in state and RULES_FILE not in {row[0] for row in rows}:
        members.append(RULES_FILE)
        problems.append(f"{RULES_FILE}: {state['rules_error']}")
    if not members:
        return []
    detail = ("Saved transcripts could not all be restored or written, so some pages may be read again. "
              f"First problem: {problems[0]}")
    action = (f"Fix the listed files or move them out of the folder, never delete them, then run "
              f"`{cli} kag transcripts import`.")
    if newer:
        action += " Update Research and Learn to restore files from a newer version."
    if unsaved and "export_error" in state:
        action += f" Then run `{cli} kag transcripts export`."
    return [("transcripts_incomplete", "transcripts folder", members, detail, action)]
