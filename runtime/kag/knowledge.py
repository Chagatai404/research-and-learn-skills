"""Link indexed passages to the learner's concepts and propose new concepts.

The learner profile is only ever opened read-only and is never migrated. Mentions live in the
KAG database (rebuildable, outside any vault). Linking is lexical: no model calls.
"""

import hashlib
import json
import re
import stat
import sqlite3
from pathlib import Path

from . import store

MIN_ALIAS_CHARS = 3
# Single words that are too common to mean a concept on their own. Multi-word phrases are kept.
COMMON_WORDS = frozenset("""
the and for with from that this are not can set map all any one two use used using new old per via
data model models system systems value values number numbers time case cases type types state
states function functions method methods theory problem problems example examples result results
rule rules step steps test tests general basic simple input output list item items point points
form forms part parts line lines space order group level class object objects field fields
""".split())

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS kag_mention (
        node TEXT NOT NULL, document INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
        page INTEGER NOT NULL, chunk INTEGER NOT NULL, locator TEXT NOT NULL, alias TEXT NOT NULL,
        PRIMARY KEY (node, chunk, alias)
    )""",
    "CREATE INDEX IF NOT EXISTS kag_mention_node ON kag_mention(node)",
    "CREATE INDEX IF NOT EXISTS kag_mention_document ON kag_mention(document)",
    """CREATE TABLE IF NOT EXISTS kag_link_state (
        document INTEGER PRIMARY KEY REFERENCES document(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, nodes TEXT NOT NULL
    )""",
)


def fold_tokens(text):
    return re.findall(r"[^\W_]+", store._fold(text))


def usable_alias(name):
    """Return the alias as a token tuple, or None if it is too short or too common to link on."""
    tokens = tuple(fold_tokens(name))
    if not tokens or len("".join(tokens)) < MIN_ALIAS_CHARS:
        return None
    if len(tokens) == 1 and (tokens[0] in COMMON_WORDS or tokens[0].isdigit()):
        return None
    return tokens


def find_phrases(tokens, phrases):
    """Return the keys of phrases ({key: token tuple}) occurring as consecutive tokens."""
    first = {}
    for key, phrase in phrases.items():
        first.setdefault(phrase[0], []).append((key, phrase))
    found = set()
    for index, token in enumerate(tokens):
        for key, phrase in first.get(token, ()):
            if tuple(tokens[index:index + len(phrase)]) == phrase:
                found.add(key)
    return found


# ---------------------------------------------------------------------------
# Reading the learner profile (strictly read-only)
# ---------------------------------------------------------------------------
def open_profile(profile_db):
    """Open the profile read-only, or return None when it is absent."""
    if profile_db is None:
        return None
    path = Path(profile_db).expanduser().resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular learner profile file: {path}")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    return db


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def load_nodes(profile):
    """Admitted concepts and capabilities as {id: {kind, title, scope, phrases, sig}}."""
    nodes = {}
    if profile is None:
        return nodes
    tables = _tables(profile)
    if "rl_node" in tables:
        for row in profile.execute(
                "SELECT id, kind, title, scope FROM rl_node "
                "WHERE status = 'admitted' AND kind IN ('concept', 'capability')"):
            nodes[row["id"]] = {"id": row["id"], "kind": row["kind"], "title": row["title"],
                                "scope": row["scope"], "names": {row["title"]}}
        if "rl_alias" in tables:
            for row in profile.execute("SELECT name, node FROM rl_alias"):
                node = nodes.get(row["node"])
                if node and row["name"] != row["node"]:
                    node["names"].add(row["name"])
    if "capability" in tables:
        for row in profile.execute("SELECT id, title FROM capability"):
            node = nodes.setdefault(row["id"], {"id": row["id"], "kind": "capability",
                                                "title": row["title"], "scope": "personal",
                                                "names": set()})
            node["names"].add(row["title"])
        if "alias" in tables:
            for row in profile.execute("SELECT name, cap FROM alias WHERE cap IS NOT NULL"):
                node = nodes.get(row["cap"])
                if node and row["name"] != row["cap"]:
                    node["names"].add(row["name"])
    for node in nodes.values():
        by_tokens = {}
        for name in sorted(node.pop("names")):
            tokens = usable_alias(name)
            if tokens:
                by_tokens.setdefault(tokens, name)
        node["phrases"] = {name: tokens for tokens, name in by_tokens.items()}
        node["sig"] = hashlib.sha256(json.dumps(
            [node["kind"], sorted(node["phrases"].items())]).encode()).hexdigest()[:16]
    return nodes


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def scope_nodes(kag, nodes, scope_id):
    """Nodes visible in a scope: the profile record's own scope matches, or an in-scope document
    mentions the node. With no scope every node is visible."""
    if scope_id is None:
        return nodes
    mentioned = set()
    if kag.execute("SELECT 1 FROM sqlite_master WHERE name = 'kag_mention'").fetchone():
        mentioned = {row[0] for row in kag.execute(
            "SELECT DISTINCT m.node FROM kag_mention m JOIN document d ON d.id = m.document "
            f"JOIN source s ON s.id = d.source WHERE s.scope_id = ? AND {store.active(kag)}", (scope_id,))}
    return {key: node for key, node in nodes.items()
            if node["scope"] == scope_id or key in mentioned}


def direct_prerequisites(profile, node_id, scope_id=None):
    """Direct prerequisite node IDs of a target (requirement groups and the legacy table).

    With a scope, only requirement groups owned by that scope or by the unscoped ``personal``
    owner count; groups owned by other scopes are not returned.
    """
    if profile is None:
        return []
    tables = _tables(profile)
    found = []
    if "rl_group_member" in tables:
        sql = "SELECT member FROM rl_group_member WHERE target = ?"
        params = [node_id]
        if scope_id is not None and "scope" in _columns(profile, "rl_group_member"):
            sql += " AND scope IN (?, 'personal')"
            params.append(scope_id)
        found += [row[0] for row in profile.execute(sql + " ORDER BY member", params)]
    if "prerequisite" in tables:
        found += [row[0] for row in profile.execute(
            "SELECT prereq FROM prerequisite WHERE target = ? ORDER BY prereq", (node_id,))]
    return list(dict.fromkeys(found))


def goal_targets(profile, goal, scope_id=None):
    """Target node IDs of a goal given by ID or legacy name.

    With a scope, a goal owned by another scope contributes nothing. Legacy goals belong to the
    unscoped ``personal`` owner.
    """
    if profile is None or not goal:
        return []
    tables = _tables(profile)
    found = []
    if "rl_goal_target" in tables:
        if scope_id is None:
            found += [row[0] for row in profile.execute(
                "SELECT target FROM rl_goal_target WHERE goal = ?", (goal,))]
        else:
            found += [row[0] for row in profile.execute(
                "SELECT t.target FROM rl_goal_target t JOIN rl_goal g ON g.id = t.goal "
                "WHERE t.goal = ? AND g.scope = ?", (goal, scope_id))]
    if "goal" in tables and scope_id in (None, "personal"):
        found += [row[0] for row in profile.execute("SELECT cap FROM goal WHERE name = ?", (goal,))]
    return list(dict.fromkeys(found))


# ---------------------------------------------------------------------------
# Linking
# ---------------------------------------------------------------------------
def _find_mentions(db, phrases, wanted):
    """Yield ``(node, chunk row, alias)`` for the wanted documents of each node.

    The full-text index finds the few chunks that can contain a phrase. Selecting chunks by document
    would read the whole table for each document.
    """
    columns = "SELECT rowid, document, page, text, locator FROM chunk"
    if store._fts_enabled(db):
        for node_id, names in phrases.items():
            if names:
                query = " OR ".join(sorted({'"' + " ".join(tokens) + '"' for tokens in names.values()}))
                for row in db.execute(f"{columns} WHERE chunk MATCH ?", (query,)).fetchall():
                    if row["document"] in wanted[node_id]:
                        for alias in find_phrases(fold_tokens(row["text"]), names):
                            yield node_id, row, alias
        return
    documents = set().union(*wanted.values()) if wanted else set()
    for row in db.execute(f"{columns} ORDER BY rowid").fetchall() if documents else ():
        if row["document"] in documents:
            tokens = fold_tokens(row["text"])
            for node_id, names in phrases.items():
                if names and row["document"] in wanted[node_id]:
                    for alias in find_phrases(tokens, names):
                        yield node_id, row, alias


def link(kag_db, profile_db, scope_id=None):
    """Record mentions of admitted nodes in indexed passages. Incremental and model-free.

    A document is rescanned for every node when its text changed, and only for new or edited
    nodes (changed title/aliases) otherwise. Nodes that are no longer admitted lose their mentions.
    """
    profile = open_profile(profile_db)
    try:
        nodes = load_nodes(profile)
    finally:
        if profile is not None:
            profile.close()
    stats = {"documents": 0, "relinked_documents": 0, "relinked_nodes": 0,
             "mentions_added": 0, "mentions_removed": 0, "nodes": len(nodes)}
    if not Path(kag_db).expanduser().exists():
        return stats
    current = {node_id: node["sig"] for node_id, node in nodes.items()}
    with store.connect(Path(kag_db), write=True) as db:
        store.require_scope(db, scope_id)
        for statement in SCHEMA:
            db.execute(statement)
        sql = (f"SELECT d.id FROM document d JOIN source s ON s.id = d.source WHERE d.status = 'ok' AND {store.active(db)}"
               + (" AND s.scope_id = ?" if scope_id is not None else "") + " ORDER BY d.id")
        documents = [row[0] for row in db.execute(sql, (scope_id,) if scope_id is not None else ())]
        stats["documents"] = len(documents)
        # Every change of a document's chunk rows removes its state (store.invalidate_links), so a
        # document that still has one needs work only for nodes that changed since.
        states = dict(db.execute("SELECT document, nodes FROM kag_link_state").fetchall())
        plans, wanted, relinked = {}, {}, []
        for document in documents:
            saved = states.get(document)
            if saved not in plans:
                known = json.loads(saved) if saved is not None else {}
                todo = {node for node, sig in current.items() if known.get(node) != sig}
                plans[saved] = todo, todo | (set(known) - set(current))
            todo, stale = plans[saved]
            if saved is None:
                stats["mentions_removed"] += db.execute(
                    "DELETE FROM kag_mention WHERE document = ?", (document,)).rowcount
            elif not stale:
                continue
            for node_id in stale if saved is not None else ():
                stats["mentions_removed"] += db.execute(
                    "DELETE FROM kag_mention WHERE document = ? AND node = ?", (document, node_id)).rowcount
            for node_id in todo:
                wanted.setdefault(node_id, set()).add(document)
            relinked.append(document)
            stats["relinked_nodes"] += len(todo)
        stats["relinked_documents"] = len(relinked)
        for node_id, row, alias in _find_mentions(db, {key: nodes[key]["phrases"] for key in sorted(wanted)}, wanted):
            stats["mentions_added"] += db.execute(
                "INSERT OR IGNORE INTO kag_mention VALUES (?,?,?,?,?,?)",
                (node_id, row["document"], row["page"], row["rowid"], row["locator"], alias)).rowcount
        state = json.dumps(current, sort_keys=True)
        db.executemany("INSERT OR REPLACE INTO kag_link_state VALUES (?, 'rows', ?)",
                       ((document, state) for document in relinked))
        if scope_id is None:
            marks = ",".join("?" * len(current)) or "''"
            stats["mentions_removed"] += db.execute(
                f"DELETE FROM kag_mention WHERE node NOT IN ({marks}) AND document IN "
                f"(SELECT d.id FROM document d WHERE {store.active(db)})", tuple(current)).rowcount
    return stats


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------
def _slug(title):
    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(fold_tokens(title))).strip("-")
    return (slug or "node")[:96].strip("-") or "node"


def propose(kag_db, items, scope_id=None):
    """Validate host proposals against the index. Returns arguments for ``admit_node``; admits nothing."""
    from runtime.knowledge import store as knowledge

    if not isinstance(items, list):
        raise ValueError("proposals must be a JSON list")
    results = []
    with store.connect(Path(kag_db)) as db:
        for index, item in enumerate(items):
            def reject(reason):
                results.append({"index": index, "status": "rejected", "reason": reason,
                                "title": item.get("title") if isinstance(item, dict) else None})
            if not isinstance(item, dict):
                reject("proposal must be an object")
                continue
            title = str(item.get("title") or "").strip()
            kind = item.get("kind") or "concept"
            locator = str(item.get("locator") or "").strip()
            purpose = item.get("purpose")
            aliases = item.get("aliases") or []
            if not title or not locator:
                reject("title and locator are required")
                continue
            if kind not in ("concept", "capability"):
                reject("kind must be concept or capability")
                continue
            if purpose not in knowledge.PURPOSES:
                reject(f"purpose must be one of {', '.join(knowledge.PURPOSES)}")
                continue
            if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
                reject("aliases must be a list of strings")
                continue
            sql = ("SELECT chunk.text, s.scope_id FROM chunk JOIN document d ON d.id = chunk.document "
                   f"JOIN source s ON s.id = d.source WHERE chunk.locator = ? AND {store.active(db)}")
            params = [locator]
            if scope_id is not None:
                sql += " AND s.scope_id = ?"
                params.append(scope_id)
            rows = db.execute(sql, params).fetchall()
            if not rows:
                reject("locator is not in the index" + (f" for scope {scope_id}" if scope_id else ""))
                continue
            phrases = {}
            for name in (title, *aliases):
                tokens = usable_alias(name)
                if tokens:
                    phrases[name] = tokens
            if not phrases:
                reject("title and aliases are too short or too common to verify")
                continue
            matched = set()
            for row in rows:
                matched |= find_phrases(fold_tokens(row["text"]), phrases)
            if not matched:
                reject("neither the title nor an alias occurs on that page")
                continue
            results.append({
                "index": index, "status": "ready", "matched_alias": sorted(matched)[0],
                "scopes": sorted({row["scope_id"] for row in rows}),
                "admit_node": {"kind": kind, "ident": str(item.get("id") or _slug(title)),
                               "title": title, "source": locator, "purpose": purpose,
                               "aliases": [a for a in aliases if a.strip()]},
            })
    return {"proposals": results, "ready": sum(r["status"] == "ready" for r in results),
            "rejected": sum(r["status"] == "rejected" for r in results),
            "note": "Nothing is admitted. Pass each admit_node to runtime.knowledge.store.admit_node."}
