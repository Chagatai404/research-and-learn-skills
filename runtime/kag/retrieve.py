"""Hybrid retrieval: lexical passages fused with passages linked to the learner's concepts."""

import hashlib
import re
from pathlib import Path

from . import knowledge, store

# Reciprocal rank fusion constant. Cormack, Clarke and Buettcher (SIGIR 2009) use k = 60:
# a passage at rank r in a list contributes 1 / (k + r), so no list's raw scores need
# calibrating against another's and deep rank differences matter little.
RRF_K = 60
TIERS = ("direct", "concept", "prerequisite")
PASSAGE_CHARS = 1200   # longest excerpt returned for one passage
MIN_TAIL_CHARS = 200   # do not squeeze a final passage into less than this
QUESTION_STOPWORDS = frozenset("""
a an the of in on at to is are was were be been do does did what which who whom how why when where
and or for with from by about as it its this that these those can could should would will you i me
my we our your explain tell show give please define describe
""".split())


def _terms(question):
    seen = []
    for token in knowledge.fold_tokens(question):
        if len(token) > 1 and token not in QUESTION_STOPWORDS and token not in seen:
            seen.append(token)
    return seen


def _normalise(text):
    return " ".join(knowledge.fold_tokens(text))


def _excerpt(text, terms):
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= PASSAGE_CHARS:
        return text
    folded = store._fold(text)
    positions = [p for p in (folded.find(t) for t in terms) if p >= 0]
    start = max(0, (min(positions) if positions else 0) - 120)
    end = start + PASSAGE_CHARS
    return ("…" if start else "") + text[start:end].strip() + ("…" if end < len(text) else "")


def _doc(row):
    return store.document_key(row["sha"], row["document"])


def _dup(row):
    """Identical files (same SHA-256) repeat the same passage; list it once."""
    return (row["sha"], row["page"], row["text"]) if row["sha"] else row["rowid"]


def _passages(rows, pool):
    """Rank-ordered passages: one per identical-file passage, at most PER_DOCUMENT per document
    (others only fill remaining places), with the other locations of each duplicate."""
    return [{"chunk": entry["row"]["rowid"], "text": entry["row"]["text"],
             "locator": entry["row"]["locator"], "source": entry["row"]["root"],
             "scope": {"kind": entry["row"]["scope_kind"], "id": entry["row"]["scope_id"]},
             "transcription": entry["row"]["transcription"], "confidence": entry["row"]["confidence"],
             "doc": _doc(entry["row"]), "copies": entry["copies"]}
            for entry in store.candidates(rows, pool, _doc, _dup, lambda row: row["locator"])]


def _select(db):
    """Same provenance and confidence as ``store.ask`` (older indexes read as text-layer)."""
    transcription, confidence, joins = store.provenance_sql(db)
    return ("SELECT chunk.rowid AS rowid, chunk.text AS text, chunk.locator AS locator, s.root AS root, "
            "s.scope_kind AS scope_kind, s.scope_id AS scope_id, d.id AS document, d.sha256 AS sha, "
            "chunk.page AS page, "
            f"{transcription} AS transcription, {confidence} AS confidence "
            f"FROM chunk JOIN document d ON d.id = chunk.document JOIN source s ON s.id = d.source {joins}")


def _lexical(db, terms, scope_id, pool):
    if not terms:
        return []
    scope = " AND " + store.active(db) + (" AND s.scope_id = ?" if scope_id is not None else "")
    extra = (scope_id,) if scope_id is not None else ()
    if store._fts_enabled(db):
        query = " OR ".join(f'"{term}"' for term in terms)
        rows = db.execute(f"{_select(db)} WHERE chunk MATCH ?{scope} ORDER BY bm25(chunk), chunk.rowid",
                          (query, *extra))
        return _passages(rows, pool)
    db.create_function("fold", 1, store._fold)
    clauses = " OR ".join("fold(chunk.text) LIKE ?" for _ in terms)
    rows = db.execute(f"{_select(db)} WHERE ({clauses}){scope}",
                      (*[f"%{t}%" for t in terms], *extra)).fetchall()
    scored = sorted(((-sum(t in store._fold(r["text"]) for t in terms), r["rowid"], r) for r in rows),
                    key=lambda item: item[:2])
    return _passages((r for _, _, r in scored), pool)


def _linked(db, node_id, scope_id, terms, pool):
    """Passages mentioning a node, best overlap with the question terms first."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'kag_mention'").fetchone():
        return []
    scope = " AND " + store.active(db) + (" AND s.scope_id = ?" if scope_id is not None else "")
    rows = db.execute(
        f"{_select(db)} JOIN kag_mention m ON m.chunk = chunk.rowid AND m.document = d.id "
        f"WHERE m.node = ?{scope} GROUP BY chunk.rowid",
        (node_id, *((scope_id,) if scope_id is not None else ()))).fetchall()
    scored = []
    for row in rows:
        folded = store._fold(row["text"])
        scored.append((-sum(term in folded for term in terms), row["rowid"], row))
    scored.sort(key=lambda item: item[:2])
    return _passages((row for _, _, row in scored), pool)


def _question_nodes(nodes, question):
    tokens = knowledge.fold_tokens(question)
    found = []
    for node in nodes.values():
        matched = knowledge.find_phrases(tokens, node["phrases"])
        if matched:
            alias = sorted(matched, key=lambda name: (-len(node["phrases"][name]), name))[0]
            found.append((node, alias))
    return found


def retrieve(kag_db, question, profile_db=None, scope_id=None, goal=None,
             budget_chars=6000, limit=8):
    if limit < 1 or budget_chars < 1:
        raise ValueError("limit and budget must be positive")
    terms = _terms(question)
    with store.connect(Path(kag_db)) as db:
        store.require_scope(db, scope_id)
        profile = knowledge.open_profile(profile_db)
        try:
            nodes = knowledge.scope_nodes(db, knowledge.load_nodes(profile), scope_id)
            named = _question_nodes(nodes, question)
            targets = set(knowledge.goal_targets(profile, goal, scope_id))
            named.sort(key=lambda pair: (pair[0]["id"] not in targets, pair[0]["id"]))
            named_ids = {node["id"] for node, _ in named}
            prerequisites = {}
            for node, _ in named:
                for prereq in knowledge.direct_prerequisites(profile, node["id"], scope_id):
                    if prereq in nodes and prereq not in named_ids:
                        prerequisites.setdefault(prereq, node["id"])
        finally:
            if profile is not None:
                profile.close()
        pool = max(limit * 4, 20)
        ranked = {tier: [] for tier in TIERS}
        why = {}

        def add(tier, passages, reason):
            for passage in passages:
                key = passage["chunk"]
                ranked[tier].append(key)
                entry = why.setdefault(key, {"passage": passage, "reasons": {}})
                entry["reasons"].setdefault(tier, reason)
        add("direct", _lexical(db, terms, scope_id, pool), "lexical match on: " + ", ".join(terms))
        for node, alias in named:
            label = repr(node["title"]) + (" (goal target)" if node["id"] in targets else "")
            add("concept", _linked(db, node["id"], scope_id, terms, pool),
                f"mentions concept {label} as {alias!r}")
        for prereq, owner in prerequisites.items():
            add("prerequisite", _linked(db, prereq, scope_id, terms, pool),
                f"mentions {nodes[prereq]['title']!r}, a prerequisite of {nodes[owner]['title']!r}")
    # Reciprocal rank fusion over the three ranked lists.
    fused = {}
    for tier in TIERS:
        seen = set()
        for key in ranked[tier]:
            if key not in seen:
                seen.add(key)
                fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + len(seen))
    best_tier = {key: min(TIERS.index(t) for t in entry["reasons"]) for key, entry in why.items()}
    order = sorted(fused, key=lambda key: (best_tier[key], -fused[key], key))
    # Remove duplicate text (identical files in several folders), keeping the best-ranked copy.
    kept, signatures = [], {}
    for key in order:
        passage = why[key]["passage"]
        signature = hashlib.sha256(_normalise(passage["text"]).encode()).hexdigest()
        if signature in signatures:
            signatures[signature]["copies"].append(passage["locator"])
            continue
        entry = {"key": key, "copies": list(passage["copies"])}
        signatures[signature] = entry
        kept.append(entry)
    passages, used = [], 0
    # At most PER_DOCUMENT passages per distinct document while others match; then fill by rank.
    kept = store.diversify(kept, limit, lambda entry: why[entry["key"]]["passage"]["doc"])
    for entry in kept:
        if len(passages) >= limit:
            break
        key = entry["key"]
        passage = why[key]["passage"]
        remaining = budget_chars - used
        text = _excerpt(passage["text"], terms)
        if len(text) > remaining:
            if passages and remaining < MIN_TAIL_CHARS:
                break
            text = text[:max(remaining - 1, 0)].rstrip() + "…"
        passages.append({
            "tier": TIERS[best_tier[key]], "text": text, "locator": passage["locator"],
            "source": passage["source"], "scope": passage["scope"],
            "transcription": passage["transcription"], "confidence": passage["confidence"],
            "why": "; ".join(why[key]["reasons"][t] for t in TIERS if t in why[key]["reasons"]),
            "score": round(fused[key], 6), "duplicate_locators": entry["copies"],
        })
        used += len(text)
        if used >= budget_chars:
            break
    return {
        "question": question, "mode": "knowledge" if nodes else "lexical",
        "concepts": [{"id": node["id"], "title": node["title"], "kind": node["kind"],
                      "matched": alias, "goal_target": node["id"] in targets} for node, alias in named],
        "prerequisites": [{"id": prereq, "title": nodes[prereq]["title"], "of": owner}
                          for prereq, owner in prerequisites.items()],
        "passages": passages, "budget_chars": budget_chars, "used_chars": used, "rrf_k": RRF_K,
    }
