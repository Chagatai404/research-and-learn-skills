"""Permission to transcribe scanned pages with the host model."""

from pathlib import Path

from . import store, transcribe, transcripts

MODES = ("auto", "ask", "never")


def _effective(db, scope_kind, scope_id):
    if store._table_sql(db, "transcribe_permission"):
        row = db.execute(
            "SELECT scope_id, mode FROM transcribe_permission WHERE scope_kind = ? "
            "AND scope_id IN (?, '*') ORDER BY scope_id = '*' LIMIT 1",
            (scope_kind, scope_id),
        ).fetchone()
        if row:
            return row[1], "kind default" if row[0] == "*" else "scope"
    return "ask", "default"


def mode(db, scope_kind, scope_id):
    return _effective(db, scope_kind, scope_id)[0]


def configure(path, target, selected_mode, *, kind=None):
    """Read or set the rule for a registered scope or a whole kind."""
    if kind is None:
        if target is None:
            raise ValueError("Choose a scope ID or --kind")
        scope_id = target
        store.reject_wildcard_scope_id(scope_id)
    else:
        if selected_mode is not None:
            raise ValueError("Use either a scope ID or --kind")
        scope_id, selected_mode = "*", target
    if selected_mode is not None and selected_mode not in MODES:
        raise ValueError("Choose auto, ask or never")

    with store.connect(path, write=selected_mode is not None) as db:
        if kind is None:
            store.validate_scope_id(db, scope_id)
            store.require_scope(db, scope_id)
            kind = db.execute("SELECT scope_kind FROM source WHERE scope_id = ? LIMIT 1", (scope_id,)).fetchone()[0]
        if selected_mode is not None:
            db.execute("INSERT OR REPLACE INTO transcribe_permission VALUES (?, ?, ?)",
                       (kind, scope_id, selected_mode))
        effective, origin = _effective(db, kind, scope_id)
    result = {"scope_id": scope_id, "scope_kind": kind, "mode": effective, "from": origin}
    if selected_mode is not None:
        try:
            transcripts.export_rules(path)
        except (OSError, ValueError, RuntimeError) as exc:
            result["export_warning"] = str(exc)
    return result


def automatic(db):
    """Distinct unread pages per automatic scope with pages left to read."""
    if not store._table_sql(db, "transcribe_permission") or not store._table_sql(db, "transcribe_page"):
        return {}
    rows = db.execute(f"""SELECT s.scope_id, count(DISTINCT t.page_key) AS pages
        FROM transcribe_page t JOIN page p ON p.document = t.document AND p.page = t.page
        JOIN document d ON d.id = t.document JOIN source s ON s.id = d.source
        LEFT JOIN transcribe_permission exact ON exact.scope_kind = s.scope_kind AND exact.scope_id = s.scope_id
        LEFT JOIN transcribe_permission fallback ON fallback.scope_kind = s.scope_kind AND fallback.scope_id = '*'
        WHERE p.needs_transcription = 1 AND {transcribe.scan_status_sql(db)} = 'needs_transcription' AND {store.active(db)}
          AND coalesce(exact.mode, fallback.mode, 'ask') = 'auto'
          AND NOT EXISTS (SELECT 1 FROM transcript_current c WHERE c.page_key = t.page_key)
        GROUP BY s.scope_id ORDER BY s.scope_id""")
    return {row["scope_id"]: row["pages"] for row in rows}


def pending_report(db, cli):
    """Collect pending files, page counts, and instructions for the sync item."""
    joins = ""
    effective = "'ask'"
    if store._table_sql(db, "transcribe_permission"):
        joins = ("LEFT JOIN transcribe_permission exact ON exact.scope_kind = s.scope_kind AND exact.scope_id = s.scope_id "
                 "LEFT JOIN transcribe_permission fallback ON fallback.scope_kind = s.scope_kind AND fallback.scope_id = '*'")
        effective = "coalesce(exact.mode, fallback.mode, 'ask')"
    keyed = store._table_sql(db, "transcribe_page")
    join_keys = "JOIN transcribe_page t ON t.document=p.document AND t.page=p.page" if keyed else ""
    key = "t.page_key" if keyed else "printf('%d:%d', p.document, p.page)"
    unread = "NOT EXISTS (SELECT 1 FROM transcript_current c WHERE c.page_key=t.page_key)" if keyed else "1"
    rows = db.execute(f"""SELECT s.scope_id, d.relpath, s.root, {key} AS page_key, {effective} AS mode
                          FROM page p JOIN document d ON d.id = p.document JOIN source s ON s.id = d.source
                          {join_keys} {joins} WHERE p.needs_transcription = 1 AND {transcribe.scan_status_sql(db)} = 'needs_transcription'
                          AND {store.active(db)} AND {unread} AND {effective} != 'never'""")
    waiting, modes, labels = {}, {}, set()
    for row in rows:
        scope = row["scope_id"]
        waiting.setdefault(scope, set()).add(row["page_key"])
        modes[scope] = row["mode"]
        labels.add(f"{scope}: {Path(row['root']) / row['relpath']}")
    if not labels:
        return None

    descriptions = {"auto": "reads automatically", "ask": "ask first"}
    pages = ", ".join(f"{scope} {len(total)} ({descriptions[modes[scope]]})" for scope, total in sorted(waiting.items()))
    batch = f'{cli} kag transcribe next --scope-id SCOPE_ID --topic "TOPIC" --limit 10'
    actions = []
    if "auto" in modes.values():
        actions.append(f"For an automatic scope, answer the user's question first. Then read one batch for the "
                       f"session's topic without asking. Run `{batch}`, then "
                       f"`{cli} kag transcribe submit FILE --engine MODEL`. Tell the user how many pages you read "
                       "and how many are left in one line.")
    if "ask" in modes.values():
        actions.append(f"For a scope marked ask first, offer to read once and give its pending page count. "
                       f"If the user agrees, run `{batch}`.")
    actions.append("If the host cannot see images, skip the batch and say so.")
    return sorted(labels), f"Scanned or handwritten pages are not searchable yet ({pages}).", " ".join(actions)
