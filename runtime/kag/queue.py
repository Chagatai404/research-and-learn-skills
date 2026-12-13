"""Reading order, reservations and on-demand page images."""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from runtime.documents._paths import staging_dir
from . import paths, store, transcribe

LEASE = timedelta(minutes=30)


def _now():
    return datetime.now(timezone.utc)


def _fold(text):
    return store._fold(text).replace("\u0131", "i")


def _natural(text):
    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r"(\d+)", _fold(text))))


class OrderedPages(list):
    """Exportable pages with counts of distinct keys deferred by the planner."""

    remaining = 0
    skipped_stray = 0


def order(db, scope_id=None, topic=None, now=None):
    result = OrderedPages()
    if not store._table_sql(db, "transcribe_page"):
        return result
    cutoff = ((now or _now()) - LEASE).timestamp() * 1e9
    words = set(re.findall(r"[^\W\d_]{3,}", _fold(topic or "")))
    pages = db.execute(f"""SELECT t.page_key,t.document,t.page FROM source s JOIN document d ON d.source=s.id
            JOIN transcribe_page t ON t.document=d.id JOIN page p ON p.document=t.document AND p.page=t.page
            WHERE p.needs_transcription=1 AND {store.active(db)} AND (? IS NULL OR s.scope_id=?)
            AND NOT EXISTS (SELECT 1 FROM transcript_current c WHERE c.page_key=t.page_key)""",
            (scope_id, scope_id)).fetchall()
    if not pages:
        return result
    matching = set()
    if words:
        if store._fts_enabled(db):
            terms = set(words)
            if any("i" in word for word in words):
                # unicode61 indexes dotless i separately. Resolve actual indexed spellings
                # without generating every possible combination of dotted/dotless letters.
                db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.topic_vocab USING fts5vocab(main, chunk, row)")
                for word in words:
                    if "i" in word:
                        terms.update(row[0] for row in db.execute("SELECT term FROM topic_vocab WHERE term GLOB ?",
                                                                  (word.replace("i", "[i\u0131]"),)))
            query = " OR ".join(f'"{word}"' for word in sorted(terms))
            matching.update(row[0] for row in db.execute(
                "SELECT DISTINCT document FROM chunk WHERE chunk MATCH ?", (query,)))
        else:
            matching.update(row["document"] for row in db.execute("SELECT document,text FROM chunk")
                            if any(word in _fold(row["text"]) for word in words))
    docs = {}
    folders = set()
    for row in db.execute(f"""SELECT d.*, s.root,s.scope_id, {transcribe.scan_status_sql(db)} AS scan_status FROM document d JOIN source s ON s.id=d.source
                            WHERE {store.active(db)} AND (? IS NULL OR s.scope_id=?)""", (scope_id, scope_id)):
        folder, _, name = row["relpath"].rpartition("/")
        location = (row["source"], folder)
        if words and (row["id"] in matching or any(w in _fold(row["relpath"]) for w in words)):
            matching.add(row["id"])
            folders.add(location)
        docs[row["id"]] = row, location, (_natural(folder), _natural(name))
    # A neighbour only distinguishes documents when the scope also contains a
    # pending scanned PDF outside the matching folders.
    informative = set()
    for document in {page["document"] for page in pages}:
        doc, folder, _ = docs[document]
        if doc["kind"] == "pdf" and doc["scan_status"] == "needs_transcription" and folder not in folders:
            informative.add(doc["scope_id"])
    candidates = []
    stray, pending = set(), set()
    for key, document, number in pages:
        doc, folder, sort_key = docs[document]
        if doc["kind"] == "finenotes":
            pending.add(key)
            if doc["mtime"] is None or doc["mtime"] >= cutoff:
                continue
            rank, reason = 3, "handwritten notebook"
        elif doc["scan_status"] == "needs_transcription":
            pending.add(key)
            if document in matching:
                rank, reason = 0, "matches topic"
            elif folder in folders and doc["scope_id"] in informative:
                rank, reason = 1, "same folder as a match"
            else:
                rank, reason = 2, "scanned notes"
        else:
            if doc["status"] == "ok":
                stray.add(key)
            continue
        candidates.append(((rank, sort_key, number, document), dict(doc, page=number, page_key=key,
                           locator=store._locator(doc["relpath"], doc["kind"], number), reason=reason)))
    seen = set()
    for _, row in sorted(candidates, key=lambda item: item[0]):
        if row["page_key"] not in seen:
            result.append(row)
            seen.add(row["page_key"])
    result.remaining = len(pending)
    result.skipped_stray = len(stray - pending)
    return result


def plan(path, scope_id=None, topic=None, limit=10):
    if limit < 1:
        raise ValueError("Plan limit must be positive")
    with store.connect(path) as db:
        rows = order(db, scope_id, topic)
    fields = ("page_key", "locator", "scope_id", "reason")
    return dict(scope_id=scope_id, topic=topic, pages=[{k: r[k] for k in fields} for r in rows[:limit]],
                remaining=rows.remaining, skipped_stray=rows.skipped_stray)


def reserve(db, scope_id, topic, limit, holder, lease):
    now = _now()
    occupied = {key for key, expires in db.execute("SELECT page_key,expires FROM transcribe_claim") if datetime.fromisoformat(expires) > now}
    rows = [r for r in order(db, scope_id, topic, now) if r["page_key"] not in occupied][:limit]
    expires = (now + LEASE).isoformat()
    db.executemany("INSERT OR REPLACE INTO transcribe_claim(page_key, holder, expires, lease) VALUES (?,?,?,?)",
                   ((row["page_key"], holder, expires, lease) for row in rows))
    return rows, expires


def check_claims(db, rows, lease):
    """Rendering can outlast a reservation. Check ownership before publishing images."""
    now = _now()
    for row in rows:
        claim = db.execute("SELECT expires FROM transcribe_claim WHERE page_key=? AND lease=?",
                           (row["page_key"], lease)).fetchone()
        if not claim or datetime.fromisoformat(claim[0]) <= now:
            raise ValueError("Page reservation expired or released. Request another batch")


def _snapshot(db, selector, scope_id):
    locator = re.fullmatch(r"(.+)#page=([1-9][0-9]*)", selector)
    clause = "d.relpath=? AND p.page=?" if locator else "(t.page_key=? OR t.page_key IS NULL)"
    params = locator.groups() if locator else (selector,)
    if not locator and not re.fullmatch("[a-f0-9]{64}", selector):
        raise ValueError("Expected a page key or relpath#page=N")
    matches = []
    for row in db.execute(f"""SELECT d.relpath,d.kind,d.sha256,s.id AS source_id,s.root,s.scope_id,p.page,t.page_key
            FROM page p JOIN document d ON p.document=d.id JOIN source s ON s.id=d.source
            LEFT JOIN transcribe_page t ON p.document=t.document AND p.page=t.page
            WHERE {store.active(db)} AND d.kind IN ('pdf','finenotes') AND (? IS NULL OR s.scope_id=?)
            AND {clause} ORDER BY d.id""", (scope_id, scope_id, *params)):
        key = row["page_key"] or transcribe._pdf_key(row["sha256"], row["page"])
        if locator or key == selector:
            matches.append(dict(row, page_key=key, submittable=bool(row["page_key"])))
    if not matches:
        raise ValueError("Page not found")
    if locator and len({r["page_key"] for r in matches}) > 1:
        candidates = ", ".join(f"{r['page_key']} (source {r['source_id']}, {r['root']})" for r in matches)
        raise ValueError(f"Ambiguous locator. Use a page key or --scope-id: {candidates}")
    if locator and len({r["scope_id"] for r in matches}) > 1:
        raise ValueError("Locator matches several scopes. Use --scope-id")
    row = matches[0]
    key = row["page_key"]
    label = store.provenance_sql(db)[0]
    current = db.execute(f"""SELECT t.id AS revision,t.text,t.confidence,{label} AS label FROM transcript_current c
                           JOIN transcript t ON t.id=c.transcript WHERE c.page_key=?""", (key,)).fetchone()
    metadata = dict(page_key=key, locator=store._locator(row["relpath"], row["kind"], row["page"]),
                    scope_id=row["scope_id"], submittable=row["submittable"], image=f"{key}.png",
                    text=None, confidence=None, label=None, revision=None)
    if current:
        metadata.update(current)
    return row, metadata


def page(path, selector, scope_id=None, out=None):
    output = paths.normalize(out if out is not None else transcribe.TRANSCRIBE_DIR / uuid4().hex)
    with store.connect(path) as db:
        transcribe.validate_output(output, db)
        row, metadata = _snapshot(db, selector, scope_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    with staging_dir(output.parent) as (stage, identity):
        with TemporaryDirectory(dir=stage) as scratch:
            transcribe._render([row], stage, Path(scratch))
        (stage / "page.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        with store.connect(path, write=True) as db:
            transcribe.validate_output(output, db)
            if (row, metadata) != _snapshot(db, selector, scope_id):
                raise ValueError("Page changed during export. Export the page again")
            if row["submittable"]:
                db.execute("INSERT OR REPLACE INTO transcribe_export VALUES (?,?)",
                           (row["page_key"], transcribe.PROMPT_VERSION))
            transcribe._publish_batch(stage, identity, output, [metadata], "page.json")
    return dict(directory=str(output), **metadata)
