"""Additive workspace schema, admission, evidence commit and planning export (ADR-0001 D2/D3/D5).

The legacy profile (``scripts/profile.py``) stays the authority for capabilities, aliases,
prerequisites, prompts and grades. This module adds typed tables next to it without changing
``PRAGMA user_version``, so installed 1.3.x hosts keep working on the same file.
"""
from __future__ import annotations

import importlib.util
import json
import math
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from runtime import contracts as C

ROOT = Path(__file__).resolve().parents[2]
_PROFILE = None


def profile_module():
    """Load scripts/profile.py under a private name (``profile`` shadows a stdlib module)."""
    global _PROFILE
    if _PROFILE is None:
        spec = importlib.util.spec_from_file_location("rl_legacy_profile", ROOT / "scripts" / "profile.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _PROFILE = module
    return _PROFILE


SCHEMA = """
CREATE TABLE IF NOT EXISTS rl_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rl_node(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('concept','capability','task')),
  title TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'personal',
  status TEXT NOT NULL DEFAULT 'admitted' CHECK(status IN ('admitted','archived')),
  est_minutes REAL, source TEXT NOT NULL, purpose TEXT NOT NULL,
  created TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rl_alias(name TEXT PRIMARY KEY COLLATE NOCASE, node TEXT NOT NULL REFERENCES rl_node);
CREATE TABLE IF NOT EXISTS rl_group(
  target TEXT NOT NULL, grp TEXT NOT NULL, optional INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL, created TEXT NOT NULL, PRIMARY KEY(target, grp));
CREATE TABLE IF NOT EXISTS rl_group_member(
  target TEXT NOT NULL, grp TEXT NOT NULL, member TEXT NOT NULL,
  PRIMARY KEY(target, grp, member), FOREIGN KEY(target, grp) REFERENCES rl_group ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS rl_member_reverse ON rl_group_member(member);
CREATE TABLE IF NOT EXISTS rl_goal(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, scope TEXT NOT NULL, level TEXT NOT NULL,
  recency_days INTEGER, budget_minutes REAL,
  state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','complete','deferred','archived')),
  completion TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS rl_goal_target(goal TEXT NOT NULL REFERENCES rl_goal, target TEXT NOT NULL,
  PRIMARY KEY(goal, target));
CREATE TABLE IF NOT EXISTS rl_task_decision(
  goal TEXT NOT NULL REFERENCES rl_goal, task TEXT NOT NULL REFERENCES rl_node,
  approval TEXT NOT NULL, outcome TEXT, evidence TEXT, PRIMARY KEY(goal,task));
CREATE TABLE IF NOT EXISTS rl_proposal(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, reason TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','rejected','expired')),
  created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rl_session(
  id TEXT PRIMARY KEY, goal TEXT, attempt TEXT, scope TEXT NOT NULL, kind TEXT NOT NULL,
  state TEXT NOT NULL, artifacts TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rl_assessment(
  key TEXT PRIMARY KEY, attempt TEXT NOT NULL, payload_hash TEXT NOT NULL, payload TEXT NOT NULL,
  grade_revision INTEGER NOT NULL, event TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rl_event(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  actor TEXT NOT NULL, source TEXT NOT NULL, payload TEXT NOT NULL,
  graph_revision INTEGER NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rl_outbox(
  event TEXT NOT NULL REFERENCES rl_event(id), target TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done','failed')),
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated TEXT NOT NULL,
  PRIMARY KEY(event, target));
"""
PURPOSES = ("goal_routing", "assessment", "research", "retrieval", "reuse", "user_goal")
OUTBOX_TARGETS = ("obsidian",)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# Opening and migrating
# ---------------------------------------------------------------------------
def has_workspace_schema(path: Path) -> bool:
    if not path.is_file():
        return False
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return db.execute("SELECT 1 FROM sqlite_master WHERE name='rl_meta'").fetchone() is not None
    finally:
        db.close()


def open_store(path: Path, backup_dir: Optional[Path] = None) -> sqlite3.Connection:
    """Open the profile in a write transaction (BEGIN IMMEDIATE) with the additive schema.

    Before structurally migrating an existing profile, a verified snapshot is written to
    ``backup_dir`` (default: ``<profile dir>/backups``). The caller commits or rolls back.
    """
    path = Path(path)
    legacy = profile_module()
    # A file without any table (e.g. left by a failed first command) is treated as new: nothing to back up.
    if path.is_file() and _needs_backup(path):
        backups = Path(backup_dir) if backup_dir else path.parent / "backups"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        legacy.copy_profile(path, backups / f"profile-pre-workspace-{stamp}-{uuid.uuid4().hex[:6]}.sqlite3")
    db = legacy.connect(path)
    try:
        _initialize_store(db)
    except BaseException:
        db.close()
        raise
    return db


def _initialize_store(db):
    # executescript() would COMMIT the open transaction, so run statements one by one.
    for statement in SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    db.execute("INSERT OR IGNORE INTO rl_meta VALUES ('workspace_schema', ?)", (str(C.WORKSPACE_SCHEMA),))
    db.execute("INSERT OR IGNORE INTO rl_meta VALUES ('graph_revision', '0')")
    found = int(meta(db, "workspace_schema"))
    if found > C.WORKSPACE_SCHEMA:
        raise ValueError(f"profile uses newer workspace schema {found}; upgrade Research & Learn")
    db.execute("CREATE TABLE IF NOT EXISTS rl_reconcile(attempt TEXT PRIMARY KEY)")
    if not db.execute("SELECT 1 FROM rl_meta WHERE key='scoped_groups'").fetchone():
        for table in ("rl_group_member", "rl_group"):
            db.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
        db.execute("CREATE TABLE rl_group(scope TEXT, target TEXT, grp TEXT, optional INTEGER, "
                   "source TEXT, created TEXT, PRIMARY KEY(scope,target,grp))")
        db.execute("CREATE TABLE rl_group_member(scope TEXT, target TEXT, grp TEXT, member TEXT, "
                   "PRIMARY KEY(scope,target,grp,member), FOREIGN KEY(scope,target,grp) REFERENCES rl_group)")
        for table in ("rl_group", "rl_group_member"):
            db.execute(f"INSERT INTO {table} SELECT COALESCE(g.scope,n.scope,'personal'), t.* "
                       f"FROM {table}_old t LEFT JOIN rl_goal g ON g.id=t.target LEFT JOIN rl_node n ON n.id=t.target")
        db.execute("DROP TABLE rl_group_member_old")
        db.execute("DROP TABLE rl_group_old")
        db.execute("CREATE INDEX rl_member_reverse ON rl_group_member(member)")
        db.execute("DROP TRIGGER IF EXISTS rl_guard_first_grade")
        db.execute("DROP TRIGGER IF EXISTS rl_grade_correction")
        db.execute("INSERT INTO rl_meta VALUES ('scoped_groups','1')")
        db.execute("INSERT OR IGNORE INTO rl_reconcile SELECT id FROM grade WHERE revision>1")
    db.execute("""CREATE TRIGGER IF NOT EXISTS rl_guard_grade BEFORE INSERT ON grade
        WHEN EXISTS(SELECT 1 FROM rl_session WHERE attempt=NEW.id)
        AND NOT EXISTS(SELECT 1 FROM rl_meta WHERE key='assessing' AND value=NEW.id)
        BEGIN SELECT RAISE(ABORT,'use workspace submit for this attempt'); END""")
    if not db.execute("SELECT 1 FROM rl_meta WHERE key='mode_relabels'").fetchone():
        db.execute("DROP TRIGGER IF EXISTS rl_legacy_mode")
        db.execute("CREATE INDEX IF NOT EXISTS rl_mode_attempt ON rl_event(json_extract(payload,'$.attempt'),seq) "
                   "WHERE kind='assessment.mode_relabelled'")
        db.execute("INSERT INTO rl_meta VALUES ('mode_relabels','1')")
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS rl_legacy_mode BEFORE INSERT ON grade
        WHEN NEW.revision>1 AND NOT EXISTS(SELECT 1 FROM rl_session WHERE attempt=NEW.id)
        AND NEW.mode!=({_legacy_mode_sql('NEW.id')})
        AND NOT EXISTS(SELECT 1 FROM rl_meta WHERE key='assessing' AND value=NEW.id)
        BEGIN SELECT RAISE(ABORT,'correction must preserve original assessment mode'); END""")
    upgrade_grade_trigger = not db.execute("SELECT 1 FROM rl_meta WHERE key='reconcile_all_grades'").fetchone()
    if upgrade_grade_trigger:
        db.execute("DROP TRIGGER IF EXISTS rl_legacy_grade")
        db.execute("INSERT INTO rl_meta VALUES ('reconcile_all_grades','1')")
    db.execute("""CREATE TRIGGER IF NOT EXISTS rl_legacy_grade AFTER INSERT ON grade
        WHEN NOT EXISTS(SELECT 1 FROM rl_meta WHERE key='assessing' AND value=NEW.id)
        BEGIN
          UPDATE rl_meta SET value=CAST(value AS INTEGER)+1 WHERE key='graph_revision';
          INSERT INTO rl_event(id,kind,actor,source,payload,graph_revision,created)
            VALUES('grade:'||NEW.id||':'||NEW.revision,
            CASE WHEN NEW.revision=1 THEN 'assessment.committed' ELSE 'assessment.corrected' END,'reviewer',NEW.id,
            json_object('attempt',NEW.id,'grade_revision',NEW.revision),
            (SELECT value FROM rl_meta WHERE key='graph_revision'),NEW.entered);
          INSERT INTO rl_outbox(event,target,updated)
            VALUES('grade:'||NEW.id||':'||NEW.revision,'obsidian',NEW.entered);
          INSERT OR IGNORE INTO rl_reconcile VALUES (NEW.id);
        END""")
    _reconcile_legacy_merges(db)
    if upgrade_grade_trigger:
        # Old hosts did not queue first grades. Recheck each completed goal once.
        reconcile_goals(db)
    else:
        for row in db.execute("SELECT attempt FROM rl_reconcile").fetchall():
            reconcile_goals(db, row[0])
    db.execute("DELETE FROM rl_reconcile")


def _needs_backup(path: Path) -> bool:
    if path.stat().st_size == 0:
        return False
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables or 'rl_meta' not in tables:
            return bool(tables)
        markers = {r[0] for r in db.execute("SELECT key FROM rl_meta")}
        return not {'scoped_groups', 'reconcile_all_grades', 'mode_relabels'} <= markers
    finally:
        db.close()


def _workspace_edges(db):
    """Required edges of every scoped workspace graph as (scope, parent, child).

    Goals are left out: nothing can require a goal, and a goal may share its ID with a capability.
    """
    yield from db.execute(
        "SELECT m.scope, m.target, m.member FROM rl_group_member m JOIN rl_group g "
        "ON g.scope=m.scope AND g.target=m.target AND g.grp=m.grp WHERE g.optional=0")


def _assert_acyclic_after(db, renames: dict) -> None:
    """Raise when renaming nodes (old -> surviving) would create a prerequisite cycle in any scope."""
    graphs: dict = {}
    for scope, parent, child in _workspace_edges(db):
        graphs.setdefault(scope, {}).setdefault(renames.get(parent, parent), set()).add(renames.get(child, child))
    for scope, edges in graphs.items():
        state: dict = {}
        for start in sorted(edges):
            if start in state:
                continue
            stack = [(start, iter(sorted(edges.get(start, ()))))]
            state[start] = 1
            while stack:
                node, children = stack[-1]
                for child in children:
                    if state.get(child) == 1:
                        raise ValueError(
                            f"Merging these capabilities would make a prerequisite cycle {node} -> {child} in scope "
                            f"{scope!r}. Keep them separate. If an older version has already merged them, restore "
                            "a backup made before the merge (profile.py restore).")
                    if child not in state:
                        state[child] = 1
                        stack.append((child, iter(sorted(edges.get(child, ())))))
                        break
                else:
                    state[node] = 2
                    stack.pop()


def check_legacy_merge(db, source: str, target: str) -> None:
    """Validate the whole scoped workspace graph before a legacy `profile.py merge`."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='rl_group'").fetchone():
        _assert_acyclic_after(db, {source: target})


def _unfollowed_merges(db) -> list:
    return db.execute(
        "SELECT n.id, a.cap FROM rl_node n JOIN alias a ON a.name=n.id "
        "WHERE n.kind='capability' AND n.status='admitted' AND a.cap!=n.id "
        "AND NOT EXISTS(SELECT 1 FROM capability c WHERE c.id=n.id) ORDER BY n.id").fetchall()


def blocked_merges(db) -> list:
    """Merges by an older host that the workspace could not follow, with the reason."""
    blocked = []
    for old, new in _unfollowed_merges(db):
        try:
            _assert_acyclic_after(db, {old: new})
        except ValueError as error:
            blocked.append({"capability": old, "merged_into": new, "reason": str(error)})
    return blocked


def _reconcile_legacy_merges(db) -> None:
    """Follow capabilities merged by legacy `profile.py merge` (old ID kept as an alias).

    Goal targets and requirement groups move to the surviving capability, so its evidence keeps
    counting; the stale workspace node is archived. Runs on every open and is idempotent. The
    rewrite runs in the caller's transaction. A merge that would create a prerequisite cycle is left
    as it is and reported by `blocked_merges`, so the profile still opens and can be exported.
    """
    for old, new in _unfollowed_merges(db):
        try:
            _assert_acyclic_after(db, {old: new})
        except ValueError:
            continue
        db.execute("UPDATE OR IGNORE rl_goal_target SET target=? WHERE target=?", (new, old))
        db.execute("DELETE FROM rl_goal_target WHERE target=?", (old,))
        for scope, grp in db.execute("SELECT scope, grp FROM rl_group WHERE target=?", (old,)).fetchall():
            name, n = grp, 1
            while db.execute("SELECT 1 FROM rl_group WHERE scope=? AND target=? AND grp=?",
                             (scope, new, name)).fetchone():
                name, n = f"{grp}~{old}" + (f"~{n}" if n > 1 else ""), n + 1  # keep distinct groups distinct
            db.execute("INSERT INTO rl_group SELECT scope, ?, ?, optional, source, created FROM rl_group "
                       "WHERE scope=? AND target=? AND grp=?", (new, name, scope, old, grp))
            db.execute("UPDATE rl_group_member SET target=?, grp=? WHERE scope=? AND target=? AND grp=?",
                       (new, name, scope, old, grp))
            db.execute("DELETE FROM rl_group WHERE scope=? AND target=? AND grp=?", (scope, old, grp))
        db.execute("UPDATE OR IGNORE rl_group_member SET member=? WHERE member=?", (new, old))
        db.execute("DELETE FROM rl_group_member WHERE member=?", (old,))
        db.execute("UPDATE rl_node SET status='archived' WHERE id=?", (old,))
        record_event(db, "node.merged", {"id": old, "into": new}, "runtime", "legacy profile merge")


def is_abandoned(db, attempt: str) -> bool:
    """An answered prompt with no grade was closed by `abandon`; that state is terminal."""
    row = db.execute("SELECT answered FROM prompt WHERE id=?", (attempt,)).fetchone()
    return bool(row and row[0] and not db.execute("SELECT 1 FROM grade WHERE id=?", (attempt,)).fetchone())


def abandon_attempt(db, attempt: str, reason: str) -> dict:
    """Close a pending attempt without recording evidence (frees the scope for new work)."""
    if not reason.strip():
        raise ValueError("give a reason for abandoning the attempt")
    row = db.execute("SELECT answered FROM prompt WHERE id=?", (attempt,)).fetchone()
    if not row:
        raise ValueError("unknown attempt")
    if row[0] is not None:
        raise ValueError("attempt is not pending")
    db.execute("UPDATE prompt SET answered=? WHERE id=?", (now(), attempt))
    db.execute("UPDATE rl_session SET state='closed', updated=? WHERE attempt=?", (now(), attempt))
    event, _ = record_event(db, "attempt.abandoned", {"attempt": attempt, "reason": reason}, "user", reason)
    return {"status": "abandoned", "attempt": attempt, "event_id": event, "evidence_recorded": False}


def meta(db: sqlite3.Connection, key: str) -> str:
    row = db.execute("SELECT value FROM rl_meta WHERE key=?", (key,)).fetchone()
    if not row:
        raise ValueError(f"missing meta key {key}")
    return row[0]


def graph_revision(db: sqlite3.Connection) -> int:
    return int(meta(db, "graph_revision"))


def _bump(db: sqlite3.Connection) -> int:
    revision = graph_revision(db) + 1
    db.execute("UPDATE rl_meta SET value=? WHERE key='graph_revision'", (str(revision),))
    return revision


def record_event(db, kind: str, payload: dict, actor: str, source: str,
                 targets: Iterable[str] = OUTBOX_TARGETS) -> tuple:
    """Append an event and its outbox rows in the caller's transaction; bumps the revision."""
    revision = _bump(db)
    event = new_id("evt")
    stamp = now()
    db.execute("INSERT INTO rl_event(id,kind,actor,source,payload,graph_revision,created) VALUES (?,?,?,?,?,?,?)",
               (event, kind, actor, source, C.canonical_json(payload), revision, stamp))
    for target in targets:
        db.execute("INSERT INTO rl_outbox(event,target,updated) VALUES (?,?,?)", (event, target, stamp))
    return event, revision


# ---------------------------------------------------------------------------
# Nodes, aliases and admission (spec section 4)
# ---------------------------------------------------------------------------
_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> frozenset:
    return frozenset(_WORD.findall(text.casefold()))


def resolve(db, name: str) -> Optional[str]:
    """Resolve an ID, alias or title to a node/capability/goal ID; None when unknown."""
    for sql in ("SELECT cap FROM alias WHERE name=?", "SELECT node FROM rl_alias WHERE name=?",
                "SELECT id FROM rl_node WHERE id=?", "SELECT id FROM rl_goal WHERE id=?"):
        row = db.execute(sql, (name,)).fetchone()
        if row:
            return row[0]
    return None


def similar_nodes(db, title: str, limit: int = 5) -> list:
    """Lexical candidates for duplicate detection (token Jaccard >= 0.6 against IDs and aliases)."""
    wanted = _tokens(title)
    found = []
    rows = db.execute("SELECT name, cap AS id FROM alias UNION ALL SELECT name, node FROM rl_alias").fetchall()
    for name, ident in rows:
        tokens = _tokens(name)
        if not tokens or not wanted:
            continue
        score = len(tokens & wanted) / len(tokens | wanted)
        if score >= 0.6:
            found.append({"id": ident, "name": name, "score": round(score, 3)})
    found.sort(key=lambda item: (-item["score"], item["id"], item["name"]))
    unique, seen = [], set()
    for item in found:
        if item["id"] not in seen:
            unique.append(item)
            seen.add(item["id"])
    return unique[:limit]


def admit_node(db, kind: str, ident: str, title: str, source: str, purpose: str,
               aliases: Iterable[str] = (), est_minutes: Optional[float] = None,
               scope: str = "personal", allow_similar: bool = False) -> dict:
    """Apply the admission rules; uncertain matches become proposals, never silent merges.

    Returns ``{"status": "exists"|"admitted"|"proposed", "id", "matches"}``.
    """
    C.require_known(kind, ("concept", "capability", "task"), "kind")
    C.require_known(purpose, PURPOSES, "purpose")
    if not source.strip():
        raise ValueError("admission needs a source locator, an observed gap or a user-authored goal")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}", ident):
        raise ValueError("node IDs use letters, digits and . _ : - (max 96 chars)")
    if est_minutes is not None and (not math.isfinite(est_minutes) or est_minutes < 0):
        raise ValueError("estimated minutes must be finite and nonnegative")
    aliases = [a for a in aliases if a.strip()]
    existing = db.execute("SELECT kind, title FROM rl_node WHERE id=?", (ident,)).fetchone()
    if existing:
        if (existing[0], existing[1]) != (kind, title):
            raise ValueError(f"{ident} already exists as {existing[0]} '{existing[1]}'")
        return {"status": "exists", "id": ident, "matches": []}
    exact = resolve(db, title) or resolve(db, ident)
    if exact and exact != ident:
        return {"status": "exists", "id": exact, "matches": [{"id": exact, "name": title, "score": 1.0}]}
    matches = [m for m in similar_nodes(db, title) if m["id"] != ident]
    if matches and not allow_similar:
        proposal = new_id("prop")
        payload = {"kind": kind, "id": ident, "title": title, "source": source, "purpose": purpose,
                   "aliases": aliases, "est_minutes": est_minutes, "scope": scope}
        db.execute("INSERT INTO rl_proposal(id,kind,payload,reason,created) VALUES (?,?,?,?,?)",
                   (proposal, "node", C.canonical_json(payload),
                    "possible duplicate of " + ", ".join(m["id"] for m in matches), now()))
        return {"status": "proposed", "id": proposal, "matches": matches}
    for name in aliases:
        owner = resolve(db, name)
        if owner and owner != ident:
            raise ValueError(f"alias {name!r} already belongs to {owner}")
    legacy = profile_module()
    if kind == "capability":
        legacy.capability(db, ident, title)
    db.execute("INSERT INTO rl_node(id,kind,title,scope,est_minutes,source,purpose,created,revision) "
               "VALUES (?,?,?,?,?,?,?,?,?)",
               (ident, kind, title, scope, est_minutes, source, purpose, now(), graph_revision(db) + 1))
    for name in (ident, title, *aliases):
        if kind == "capability":
            legacy.alias(db, ident, name)
        else:
            db.execute("INSERT OR IGNORE INTO rl_alias VALUES (?,?)", (name, ident))
    record_event(db, "node.admitted", {"id": ident, "kind": kind, "title": title, "source": source,
                                       "purpose": purpose}, "runtime", source)
    return {"status": "admitted", "id": ident, "matches": matches}


def node_exists(db, ident: str) -> bool:
    return bool(db.execute("SELECT 1 FROM rl_node WHERE id=? UNION SELECT 1 FROM capability WHERE id=?",
                           (ident, ident)).fetchone())


# ---------------------------------------------------------------------------
# Requirement groups (AND within, OR across) and cycle checks
# ---------------------------------------------------------------------------
def _hard_children(db, scope) -> dict:
    children: dict = {}
    for target, member in db.execute(
            "SELECT m.target, m.member FROM rl_group_member m JOIN rl_group g "
            "ON g.scope=m.scope AND g.target=m.target AND g.grp=m.grp WHERE g.optional=0 AND g.scope=? "
            "UNION SELECT target, prereq FROM prerequisite WHERE ?='personal'", (scope, scope)):
        children.setdefault(target, set()).add(member)
    return children


def _reaches(children: dict, start: str, goal: str) -> bool:
    stack, seen = [start], set()
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(children.get(node, ()))
    return False


def add_group(db, target: str, group: str, members: list, source: str, optional: bool = False, scope: Optional[str] = None) -> dict:
    """Add one AND group of prerequisites for ``target``; rejects unknown nodes and cycles."""
    if not source.strip():
        raise ValueError("a requirement group needs a source or reason")
    if group == "legacy":
        raise ValueError("group ID 'legacy' is reserved for legacy prerequisites")
    members = sorted(set(members))
    if not members:
        raise ValueError("a group needs at least one member")
    is_goal = db.execute("SELECT scope FROM rl_goal WHERE id=?", (target,)).fetchone()
    if is_goal and scope and scope != is_goal[0]:
        raise ValueError("requirement scope differs from goal")
    scope = scope or (is_goal[0] if is_goal else "personal")
    for ident in (members if is_goal else (target, *members)):
        if not node_exists(db, ident):
            raise ValueError(f"unknown node {ident}; admit it first")
    if target in members:
        raise ValueError("a node cannot require itself")
    if db.execute("SELECT 1 FROM rl_group WHERE scope=? AND target=? AND grp=?", (scope, target, group)).fetchone():
        current = [r[0] for r in db.execute(
            "SELECT member FROM rl_group_member WHERE scope=? AND target=? AND grp=? ORDER BY member", (scope, target, group))]
        if current == members:
            return {"status": "exists", "target": target, "group": group}
        raise ValueError(f"group {group} of {target} already exists with different members")
    if not optional:
        children = _hard_children(db, scope)
        for member in members:
            if _reaches(children, member, target):
                raise ValueError(f"requirement {target} -> {member} would create a cycle")
    db.execute("INSERT INTO rl_group VALUES (?,?,?,?,?,?)", (scope, target, group, int(optional), source, now()))
    db.executemany("INSERT INTO rl_group_member VALUES (?,?,?,?)", [(scope, target, group, m) for m in members])
    record_event(db, "group.added", {"owner": scope, "target": target, "group": group, "members": members,
                                     "optional": optional}, "runtime", source)
    return {"status": "added", "target": target, "group": group}


# ---------------------------------------------------------------------------
# Goals
# ---------------------------------------------------------------------------
def create_goal(db, ident: str, title: str, targets: list, level: str = "routine",
                scope: str = "personal", recency_days: Optional[int] = None,
                budget_minutes: Optional[float] = None, completion: str = "", alternatives: Optional[list] = None) -> dict:
    C.require_known(level, C.REQUIRED_LEVELS, "level")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}", ident):
        raise ValueError("goal IDs use letters, digits and . _ : - (max 96 chars)")
    if budget_minutes is not None and (not math.isfinite(budget_minutes) or budget_minutes < 0):
        raise ValueError("budget minutes must be finite and nonnegative")
    resolved = []
    for target in targets:
        found = resolve(db, target)
        if not found or not node_exists(db, found):
            raise ValueError(f"unknown goal target {target}")
        resolved.append(found)
    resolved = sorted(set(resolved))
    routes = []
    for members in alternatives or []:
        route = sorted(set(resolve(db, member) or member for member in members))
        if not route or any(not node_exists(db, m) or m == ident for m in route):
            raise ValueError("each alternative needs known members")
        routes.append(route)
    if routes and node_exists(db, ident):
        raise ValueError("virtual goal root must differ from a node ID")
    if not resolved and not routes:
        raise ValueError("a goal needs at least one target")
    old = db.execute("SELECT title,scope,level,recency_days,budget_minutes,completion FROM rl_goal WHERE id=?", (ident,)).fetchone()
    if old:
        stored = sorted(r[0] for r in db.execute("SELECT target FROM rl_goal_target WHERE goal=?", (ident,)))
        existing_routes = [sorted(json.loads(r[0])) for r in db.execute(
            "SELECT json_group_array(member) FROM rl_group_member WHERE scope=? AND target=? "
            "AND grp GLOB 'alternative-[0-9]*' GROUP BY grp", (scope, ident))]
        if (tuple(old) != (title, scope, level, recency_days, budget_minutes, completion)
                or stored != resolved or sorted(existing_routes) != sorted(routes)):
            raise ValueError(f"goal {ident} already exists with a different definition")
        return {"status": "exists", "id": ident}
    db.execute("INSERT INTO rl_goal(id,title,scope,level,recency_days,budget_minutes,completion,created,revision) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (ident, title, scope, level, recency_days, budget_minutes,
                                              completion, now(), graph_revision(db) + 1))
    db.executemany("INSERT INTO rl_goal_target VALUES (?,?)", [(ident, t) for t in resolved])
    for index, route in enumerate(routes, 1):
        add_group(db, ident, f"alternative-{index}", route, "user-authored goal", scope=scope)
    record_event(db, "goal.created", {"id": ident, "title": title, "targets": resolved, "level": level},
                 "user", "user-authored goal")
    return {"status": "created", "id": ident}


def task_decision(db, goal, task, approval=None, outcome=None, evidence=None):
    spec = load_goal(db, goal)
    plan = export_planning_input(db, spec)
    if not any(n["id"] == task and n["kind"] == "task" for n in plan["nodes"]):
        raise ValueError("task must belong to this goal")
    old = db.execute("SELECT * FROM rl_task_decision WHERE goal=? AND task=?", (goal, task)).fetchone()
    if approval is not None:
        if not approval.strip():
            raise ValueError("task approval needs its authorized scope")
        if old and old["approval"] != approval:
            raise ValueError("task already has a different authorization")
        if not old:
            db.execute("INSERT INTO rl_task_decision(goal,task,approval) VALUES (?,?,?)", (goal,task,approval))
            record_event(db, "task.approved", {"goal": goal, "task": task}, "user", approval)
    else:
        if not old or not evidence or not evidence.strip():
            raise ValueError("task result requires prior authorization and an audited evidence locator")
        C.require_known(outcome, ("supported", "rejected", "inconclusive", "deferred"), "task outcome")
        if old["outcome"] and (old["outcome"],old["evidence"]) != (outcome,evidence):
            raise ValueError("task already has a recorded decision")
        if not old["outcome"]:
            db.execute("UPDATE rl_task_decision SET outcome=?,evidence=? WHERE goal=? AND task=?",
                       (outcome,evidence,goal,task))
            record_event(db, "task.decided", {"goal": goal,"task": task,"outcome": outcome}, "user", evidence)
    return dict(db.execute("SELECT * FROM rl_task_decision WHERE goal=? AND task=?", (goal,task)).fetchone())


def load_goal(db, name: str) -> dict:
    """Return a GoalSpec for an rl_goal ID or, as a compatibility path, a legacy goal name."""
    row = db.execute("SELECT * FROM rl_goal WHERE id=?", (name,)).fetchone()
    if row:
        targets = [r[0] for r in db.execute("SELECT target FROM rl_goal_target WHERE goal=? ORDER BY target", (name,))]
        return {"id": row["id"], "title": row["title"], "targets": targets, "level": row["level"],
                "recency_days": row["recency_days"], "budget_minutes": row["budget_minutes"],
                "scope": row["scope"], "state": row["state"], "completion": row["completion"]}
    legacy = [r[0] for r in db.execute("SELECT cap FROM goal WHERE name=? ORDER BY cap", (name,))]
    if legacy:
        return {"id": name, "title": name, "targets": legacy, "level": "routine", "recency_days": None,
                "budget_minutes": None, "scope": "personal", "state": "active", "legacy": True}
    raise ValueError(f"unknown goal {name}")


def goal_state_event(db, ident):
    latest = db.execute("SELECT payload FROM rl_event WHERE kind='goal.state' AND "
                        "json_extract(payload,'$.id')=? ORDER BY seq DESC LIMIT 1", (ident,)).fetchone()
    return json.loads(latest[0]) if latest else {}


def set_goal_state(db, ident: str, state: str, reason: str, actor: str = "user", basis: Optional[str] = None) -> None:
    C.require_known(state, ("active", "complete", "deferred", "archived"), "state")
    old = db.execute("SELECT state FROM rl_goal WHERE id=?", (ident,)).fetchone()
    if not old:
        raise ValueError(f"unknown goal {ident}")
    basis = basis or ('override' if actor == 'user' else 'evidence')
    if old[0] != state:
        db.execute("UPDATE rl_goal SET state=? WHERE id=?", (state, ident))
    elif state != 'complete' or basis != 'override' or goal_state_event(db, ident).get('basis') == 'override':
        return
    record_event(db, "goal.state", {"id": ident, "state": state, "reason": reason,
                                    "basis": basis}, actor, reason)


def goals(db, states: Iterable[str] = ("active",)) -> list:
    marks = json.dumps(list(states))
    return [load_goal(db, r[0]) for r in db.execute(
        "SELECT id FROM rl_goal WHERE state IN (SELECT value FROM json_each(?)) ORDER BY created, id", (marks,))]


# ---------------------------------------------------------------------------
# Planning export (pure data for runtime.frontier; batched queries, no per-node recursion)
# ---------------------------------------------------------------------------
_CLOSURE = """
WITH RECURSIVE edge(parent, child) AS (
  SELECT target, member FROM rl_group_member WHERE scope=? UNION SELECT target, prereq FROM prerequisite WHERE ?='personal'),
reach(id) AS (SELECT value FROM json_each(?) UNION SELECT e.child FROM edge e JOIN reach r ON e.parent=r.id)
SELECT id FROM reach ORDER BY id
"""


def _legacy_mode_sql(attempt_expr):
    return f"""COALESCE((SELECT json_extract(payload,'$.mode') FROM rl_event
                         WHERE kind='assessment.mode_relabelled' AND json_extract(payload,'$.attempt')={attempt_expr}
                         ORDER BY seq DESC LIMIT 1),
                        (SELECT mode FROM grade WHERE id={attempt_expr} AND revision=1))"""


def export_planning_input(db, goal: dict) -> dict:
    scope = goal.get("scope", "personal")
    ids = [r[0] for r in db.execute(_CLOSURE, (scope, scope, json.dumps([goal["id"], *goal["targets"]]),))]
    marks = json.dumps(ids)
    nodes = {}
    for row in db.execute("SELECT id, title FROM capability WHERE id IN (SELECT value FROM json_each(?))", (marks,)):
        nodes[row[0]] = {"id": row[0], "kind": "capability", "title": row[1]}
    for row in db.execute("SELECT id, kind, title, est_minutes FROM rl_node WHERE status='admitted' "
                          "AND id IN (SELECT value FROM json_each(?))", (marks,)):
        node = nodes.setdefault(row[0], {"id": row[0], "kind": row[1], "title": row[2]})
        node["kind"] = row[1]
        if row[3] is not None:
            node["est_minutes"] = float(row[3])
    authored: dict = {}
    for target, grp, optional, source, member in db.execute(
            "SELECT g.target, g.grp, g.optional, g.source, m.member FROM rl_group g JOIN rl_group_member m "
            "ON g.scope=m.scope AND g.target=m.target AND g.grp=m.grp WHERE g.scope=? AND g.target IN (SELECT value FROM json_each(?)) "
            "ORDER BY g.target, g.grp, m.member", (scope, marks)):
        group = authored.setdefault((target, grp), {"target": target, "group": grp, "members": [],
                                                    "optional": bool(optional), "source": source})
        group["members"].append(member)
    legacy: dict = {}
    for target, prereq in db.execute("SELECT target, prereq FROM prerequisite WHERE ?='personal' AND target IN "
                                     "(SELECT value FROM json_each(?)) ORDER BY target, prereq", (scope, marks)):
        legacy.setdefault(target, []).append(prereq)
    groups = []
    for target in sorted({t for t, _ in authored} | set(legacy)):
        own = [g for (t, _), g in sorted(authored.items()) if t == target]
        hard = [g for g in own if not g["optional"]]
        extra = legacy.get(target, [])
        if hard:
            for group in hard:   # legacy edges are always required (ADR-0001 D3)
                group["members"] = sorted(set(group["members"]) | set(extra))
        elif extra:
            groups.append({"target": target, "group": "legacy", "members": sorted(extra),
                           "optional": False, "source": "legacy prerequisite"})
        groups.extend(own)
    evidence: dict = {}
    for row in db.execute(
            "SELECT p.id, p.cap, p.answered, g.verdict, g.assistance, g.mode FROM prompt p JOIN grade g "
            "ON g.id=p.id AND g.revision=(SELECT MAX(revision) FROM grade WHERE id=p.id) "
            "LEFT JOIN rl_session s ON s.attempt=p.id LEFT JOIN rl_goal goal ON goal.id=s.goal "
            f"WHERE g.mode=COALESCE(json_extract(s.artifacts,'$.mode'), {_legacy_mode_sql('g.id')}) "
            "AND COALESCE(goal.scope,'personal')=? AND p.cap IN (SELECT value FROM json_each(?)) "
            "ORDER BY p.answered, p.opened, p.rowid", (goal.get("scope","personal"),marks)):
        evidence.setdefault(row[1], []).append({"attempt_id": row[0], "capability": row[1], "answered": row[2],
                                                "verdict": row[3], "assistance": row[4], "mode": row[5]})
    for member, count in db.execute("""
            WITH RECURSIVE edges(parent,child) AS (
              SELECT m.target,m.member FROM rl_group_member m JOIN rl_group g USING(scope,target,grp)
              WHERE m.scope=? AND g.optional=0
              UNION SELECT target,prereq FROM prerequisite WHERE ?='personal'
              UNION SELECT t.goal,t.target FROM rl_goal_target t JOIN rl_goal g ON g.id=t.goal WHERE g.scope=?
            ), reach(goal,node) AS (
              SELECT id,id FROM rl_goal WHERE scope=? AND state='active' AND id!=?
              UNION SELECT r.goal,e.child FROM reach r JOIN edges e ON e.parent=r.node
            )
            SELECT node,COUNT(*) FROM reach WHERE node IN (SELECT value FROM json_each(?)) GROUP BY node
            """, (scope, scope, scope, scope, goal["id"], marks)):
        if member in nodes:
            nodes[member]["reuse"] = count
    return {"goal": goal, "nodes": [nodes[k] for k in sorted(nodes)], "groups": groups,
            "evidence": evidence, "graph_revision": graph_revision(db)}


# ---------------------------------------------------------------------------
# Attempts and evidence commit (ADR-0001 D5)
# ---------------------------------------------------------------------------
def start_attempt(db, scope: str, capability: str, question: str, rubric: str = "",
                  goal: Optional[str] = None, kind: str = "typed", artifacts: Optional[dict] = None,
                  attempt_id: Optional[str] = None) -> dict:
    """Open one pending prompt (legacy one-pending-per-scope rule) and its session record."""
    cap = resolve(db, capability)
    if not cap or not db.execute("SELECT 1 FROM capability WHERE id=?", (cap,)).fetchone():
        raise ValueError(f"unknown capability {capability}")
    attempt = attempt_id or new_id("att")
    if db.execute("SELECT 1 FROM prompt WHERE id=?", (attempt,)).fetchone() and not db.execute(
            "SELECT 1 FROM rl_session WHERE attempt=?", (attempt,)).fetchone():
        raise ValueError("use bind-attempt to resume this historical prompt")

    profile_module().ask(db, scope, attempt, cap, question, rubric=rubric)
    session = db.execute("SELECT id FROM rl_session WHERE attempt=?", (attempt,)).fetchone()
    if session:
        opened = db.execute("SELECT goal,kind,artifacts FROM rl_session WHERE id=?", (session[0],)).fetchone()
        binding = json.loads(opened["artifacts"])
        if (opened["goal"], opened["kind"], binding.get("mode")) != (goal, kind, (artifacts or {}).get("mode", "routine")):
            raise ValueError("attempt ID already has a different binding")
        return {"attempt": attempt, "session": session[0], "status": "exists", **binding}
    if goal:
        load_goal(db, goal)
    C.require_known((artifacts or {}).get("mode", "routine"), C.MODES, "mode")
    binding = {"mode": (artifacts or {}).get("mode", "routine"), "expected_revision": graph_revision(db) + 1, "rubric_revision": C.sha256_text(rubric or "")}
    session_id = new_id("ses")
    stamp = now()
    db.execute("INSERT INTO rl_session VALUES (?,?,?,?,?,?,?,?,?)",
               (session_id, goal, attempt, scope, kind, "presented", C.canonical_json({**(artifacts or {}), **binding}), stamp, stamp))
    record_event(db, "attempt.presented", {"attempt": attempt, "session": session_id, "scope": scope,
                                           "capability": cap, "goal": goal, "kind": kind}, "runtime", "start_attempt")
    return {"attempt": attempt, "session": session_id, "status": "presented", **binding}


def update_session(db, session_id: str, state: str, artifacts: Optional[dict] = None) -> None:
    C.require_known(state, C.ATTEMPT_STATES, "state")
    row = db.execute("SELECT artifacts, attempt FROM rl_session WHERE id=?", (session_id,)).fetchone()
    if not row:
        raise ValueError(f"unknown session {session_id}")
    if state != "closed" and is_abandoned(db, row["attempt"]):
        raise ValueError("attempt was abandoned; open a new attempt instead")
    merged = json.loads(row[0])
    for key in ("mode", "rubric_revision", "expected_revision"):
        if key in (artifacts or {}) and key in merged and artifacts[key] != merged[key]:
            raise ValueError(f"cannot change opened {key}")
    merged.update(artifacts or {})
    db.execute("UPDATE rl_session SET state=?, artifacts=?, updated=? WHERE id=?",
               (state, C.canonical_json(merged), now(), session_id))


def bind_attempt(db, attempt, mode):
    """Bind historical work after the reviewer inspects the original prompt."""
    C.require_known(mode, C.MODES, "mode")
    prompt = db.execute("SELECT rubric,scope,answered FROM prompt WHERE id=?", (attempt,)).fetchone()
    if not prompt:
        raise ValueError("unknown attempt")
    if is_abandoned(db, attempt):
        raise ValueError("attempt was abandoned; open a new attempt instead")
    session = db.execute("SELECT id,artifacts FROM rl_session WHERE attempt=?", (attempt,)).fetchone()
    artifacts = json.loads(session["artifacts"]) if session else {}
    original = db.execute(f"SELECT {_legacy_mode_sql('?1')}", (attempt,)).fetchone()[0]
    if artifacts.get("mode", mode) != mode or (original is not None and original != mode):
        raise ValueError("mode conflicts with existing evidence")
    rubric = C.sha256_text(prompt["rubric"] or "")
    if artifacts.get("rubric_revision", rubric) != rubric:
        raise ValueError("rubric conflicts with existing binding")
    if all(k in artifacts for k in ("mode", "rubric_revision", "expected_revision")):
        return artifacts
    _, revision = record_event(db, "attempt.bound", {"attempt": attempt, "mode": mode}, "user", "reviewed original task")
    artifacts.update(mode=mode, rubric_revision=rubric, expected_revision=revision)
    if session:
        db.execute("UPDATE rl_session SET artifacts=? WHERE id=?", (C.canonical_json(artifacts), session["id"]))
    else:
        db.execute("INSERT INTO rl_session VALUES (?,?,?,?,?,?,?,?,?)", (new_id("ses"), None, attempt,
                   prompt["scope"], "typed", "committed" if prompt["answered"] else "presented",
                   C.canonical_json(artifacts), now(), now()))
    return artifacts


def relabel_mode(db, attempt, mode, reason, today=None):
    """Append a reviewed mode correction to a legacy assessment, preserving its answer."""
    C.require_known(mode, C.MODES, "mode")
    if not reason.strip():
        raise ValueError("give a reason for relabelling the assessment mode")
    latest = db.execute("SELECT * FROM grade WHERE id=? ORDER BY revision DESC LIMIT 1", (attempt,)).fetchone()
    if not latest:
        raise ValueError("unknown graded attempt")
    session = db.execute("SELECT kind, artifacts FROM rl_session WHERE attempt=?", (attempt,)).fetchone()
    if session and (session['kind'] != 'typed' or db.execute(
            "SELECT 1 FROM rl_assessment WHERE attempt=?", (attempt,)).fetchone()):
        raise ValueError("relabel-mode applies to legacy grades only")
    recorded = db.execute(f"SELECT {_legacy_mode_sql('?1')}", (attempt,)).fetchone()[0]
    if latest['mode'] == recorded == mode:
        return {"status": "unchanged", "grade_revision": latest['revision']}
    revision = latest['revision'] + 1
    db.execute("INSERT INTO rl_meta VALUES ('assessing',?)", (attempt,))
    try:
        db.execute("INSERT INTO grade VALUES (?,?,?,?,?,?,?)",
                   (attempt, revision, latest['verdict'], latest['assistance'], mode, latest['rationale'], now()))
    finally:
        db.execute("DELETE FROM rl_meta WHERE key='assessing'")
    event, _ = record_event(db, "assessment.mode_relabelled", {"attempt": attempt, "grade_revision": revision,
                            "previous_mode": latest['mode'], "mode": mode}, "user", reason)
    if session:
        artifacts = dict(json.loads(session['artifacts']), mode=mode)
        db.execute("UPDATE rl_session SET artifacts=?, updated=? WHERE attempt=?",
                   (C.canonical_json(artifacts), now(), attempt))
    reconcile_goals(db, attempt, today)
    return {"status": "relabelled", "grade_revision": revision, "event_id": event}


def reconcile_goals(db, attempt=None, today=None):
    from runtime import loop
    today = today or loop.today_utc()
    cap = scope = None
    reason = "replanned after grade reconciliation upgrade"
    if attempt is not None:
        cap, scope = db.execute("SELECT p.cap,COALESCE(g.scope,'personal') FROM prompt p "
                                "LEFT JOIN rl_session s ON s.attempt=p.id LEFT JOIN rl_goal g ON g.id=s.goal "
                                "WHERE p.id=?", (attempt,)).fetchone()
        reason = f"replanned after assessment of {attempt}"
    for goal in goals(db, ("complete",)):
        if scope is not None and goal["scope"] != scope:
            continue
        if goal_state_event(db, goal['id']).get('basis') == 'override':
            continue
        plan = loop.planning_state(db, goal["id"], today)
        if cap is not None and cap not in plan["states"]:
            continue
        result = loop.rank_plan(plan, today, loop.load_policy(), 1)
        if result["status"] != "complete":
            set_goal_state(db, goal["id"], "active", reason, "runtime")


def _typed_rubric_ids(text):
    try:
        rubric = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(rubric, dict):
        rubric = rubric.get('criteria', [rubric])
    if not isinstance(rubric, list):
        return None
    ids = []
    for item in rubric:
        if isinstance(item, dict):
            entries = item.get('criteria', [item])
            if isinstance(entries, list):
                ids.extend(c['id'] for c in entries if isinstance(c, dict) and isinstance(c.get('id'), str))
    return ids or None


ASSESSMENT_FIELDS = ("attempt_id", "scope", "response", "verdict", "assistance", "mode", "rationale", "criteria",
                     "transcription_confidence", "rubric_revision", "snapshot_hash", "capability",
                     "corrects_grade_revision", "assessor")
CRITERION_FIELDS = ("id", "verdict", "note")


def commit_assessment(db, proposal: dict, expected_revision: int, today=None) -> dict:
    """Validate and commit one assessment proposal with its event and outbox rows.

    Idempotent: the same proposal returns ``duplicate``; a different payload under the same key
    raises; a stale ``expected_revision`` returns ``conflict`` without writing.
    """
    for field in ("attempt_id", "scope", "response", "verdict", "assistance", "mode", "rationale"):
        if not isinstance(proposal.get(field), str) or not proposal[field].strip():
            raise ValueError(f"proposal field {field} must be nonempty text")
    C.require_known(proposal["verdict"], C.VERDICTS, "verdict")
    C.require_known(proposal["assistance"], C.ASSISTANCE, "assistance")
    C.require_known(proposal["mode"], C.MODES, "mode")
    criteria = proposal.get("criteria", [])
    if not isinstance(criteria, list):
        raise ValueError("assessment criteria must be a list")
    for criterion in criteria:
        if not isinstance(criterion, dict) or not isinstance(criterion.get("id"), str) or not criterion["id"].strip():
            raise ValueError("each criterion needs a nonempty text id")
        if proposal["verdict"] == "correct" and criterion.get("verdict") != "correct":
            raise ValueError("correct overall verdict conflicts with a criterion")
        C.require_known(criterion.get("verdict"), C.VERDICTS, "criterion verdict")
    if proposal.get("transcription_confidence") == "uncertain":
        raise ValueError("transcription is uncertain; ask the learner to confirm before grading")
    prompt = db.execute("SELECT scope, cap, rubric FROM prompt WHERE id=?", (proposal["attempt_id"],)).fetchone()
    if not prompt:
        raise ValueError("unknown attempt")
    if prompt["scope"] != proposal["scope"]:
        raise ValueError("proposal scope does not match the attempt")
    if is_abandoned(db, proposal["attempt_id"]):
        raise ValueError("attempt was abandoned; open a new attempt instead")
    rubric_revision = C.sha256_text(prompt["rubric"] or "")
    if proposal.get("rubric_revision", "") not in ("", rubric_revision):
        raise ValueError("proposal was graded against a different rubric revision")
    snapshot = proposal.get("snapshot_hash", "")
    session = db.execute("SELECT kind, artifacts FROM rl_session WHERE attempt=?", (proposal["attempt_id"],)).fetchone()
    if not session:
        raise ValueError("use bind-attempt before workspace submission of a legacy attempt")
    artifacts = json.loads(session["artifacts"])
    if not all(k in artifacts for k in ("mode", "rubric_revision", "expected_revision")):
        raise ValueError("review the opened task and use bind-attempt to record its original mode")
    if artifacts["rubric_revision"] != rubric_revision:
        raise ValueError("opened rubric differs from the reviewed rubric")
    if proposal.get("capability", prompt["cap"]) != prompt["cap"]:
        raise ValueError("proposal capability differs from opened attempt")
    if proposal["mode"] != artifacts["mode"]:
        raise ValueError("proposal does not match the opened assessment mode")
    if session["kind"] == "worksheet":
        frozen = artifacts.get("snapshot_hash")
        if not frozen:
            raise ValueError("submit the worksheet (freeze a snapshot) before assessing it")
        if snapshot != frozen:
            raise ValueError("proposal does not reference the submitted snapshot")
        from runtime.session import verify_registered_snapshot
        verify_registered_snapshot(artifacts)
        if proposal.get("transcription_confidence") != "verified":
            raise ValueError("worksheet transcription must be verified")
        if proposal.get("rubric_revision") != rubric_revision:
            raise ValueError("worksheet needs the exact rubric revision")
        expected_ids = [criterion["id"] for item in json.loads(prompt["rubric"]) for criterion in item["criteria"]]
        if sorted(expected_ids) != sorted(item["id"] for item in proposal.get("criteria", [])):
            raise ValueError("assessment criteria must match the frozen worksheet rubric")
    elif proposal.get("transcription_confidence") not in ("verified", "not_applicable"):
        raise ValueError("typed assessment needs a known transcription confidence")
    elif prompt["rubric"] and proposal.get("rubric_revision") != rubric_revision:
        raise ValueError("typed assessment needs the exact rubric revision")
    else:
        expected_ids = _typed_rubric_ids(prompt['rubric'])
        supplied_ids = [item['id'] for item in criteria]
        if expected_ids and sorted(expected_ids) != sorted(supplied_ids):
            raise ValueError("assessment criteria must match the structured typed rubric")
        if prompt['rubric'] and expected_ids is None and supplied_ids != ['c1']:
            raise ValueError("typed assessment must grade the private text rubric as criterion c1")
        if snapshot:
            raise ValueError("a typed attempt cannot reference a worksheet snapshot")
    correction = proposal.get("corrects_grade_revision", 0)
    if type(correction) is not int or correction < 0:
        raise ValueError("corrects_grade_revision must be a nonnegative integer")
    key = C.idempotency_key(proposal["scope"], proposal["attempt_id"], rubric_revision, snapshot)
    if correction:
        key += f":correction:{correction}"
    payload = {k: proposal[k] for k in sorted(proposal) if k != "rubric_revision"}
    payload["rubric_revision"] = rubric_revision
    digest = C.payload_hash(payload)
    previous = db.execute("SELECT payload_hash, event FROM rl_assessment WHERE key=?", (key,)).fetchone()
    if previous:
        if previous[0] != digest:
            raise ValueError("this submission was already assessed differently; use a revision-checked correction")
        return {"status": "duplicate", "graph_revision": graph_revision(db), "event_id": previous[1]}
    # Only a new submission is held to the field allowlist; an exact retry of older records is not.
    unknown = sorted(set(proposal) - set(ASSESSMENT_FIELDS))
    if unknown:
        raise ValueError(f"unknown assessment field(s): {', '.join(map(str, unknown))}")
    for criterion in criteria:
        extra = sorted(set(criterion) - set(CRITERION_FIELDS))
        if extra:
            raise ValueError(f"unknown criterion field(s): {', '.join(map(str, extra))}")
        if "note" in criterion and not isinstance(criterion["note"], str):
            raise ValueError("criterion note must be text")
    current = graph_revision(db)
    if current != expected_revision:
        return {"status": "conflict", "graph_revision": current, "event_id": None}
    db.execute("INSERT INTO rl_meta(key,value) VALUES ('assessing',?)", (proposal["attempt_id"],))
    try:
        profile_module().assess(db, proposal["attempt_id"], proposal["response"], proposal["verdict"],
                                                        proposal["assistance"], proposal["mode"], proposal["rationale"], revision=correction)
    finally:
        db.execute("DELETE FROM rl_meta WHERE key='assessing'")
    grade_revision = db.execute("SELECT MAX(revision) FROM grade WHERE id=?", (proposal["attempt_id"],)).fetchone()[0]
    event, _ = record_event(db, "assessment.corrected" if correction else "assessment.committed", {
        "attempt": proposal["attempt_id"], "capability": prompt["cap"], "verdict": proposal["verdict"],
        "assistance": proposal["assistance"], "mode": proposal["mode"], "criteria": proposal.get("criteria", []),
        "snapshot_hash": snapshot, "grade_revision": grade_revision}, proposal.get("assessor", "model"), key)
    db.execute("INSERT INTO rl_assessment VALUES (?,?,?,?,?,?,?)",
               (key, proposal["attempt_id"], digest, C.canonical_json(payload), grade_revision, event, now()))
    db.execute("UPDATE rl_session SET state='committed', updated=? WHERE attempt=?", (now(), proposal["attempt_id"]))
    reconcile_goals(db, proposal["attempt_id"], today)
    return {"status": "committed", "graph_revision": graph_revision(db), "event_id": event}


def assessment(db, attempt: str) -> Optional[dict]:
    row = db.execute("SELECT payload, grade_revision, event FROM rl_assessment WHERE attempt=? "
                     "AND grade_revision=(SELECT MAX(revision) FROM grade WHERE id=rl_assessment.attempt) ORDER BY grade_revision DESC LIMIT 1", (attempt,)).fetchone()
    if not row:
        legacy = db.execute("SELECT p.id AS attempt_id,p.scope,p.cap AS capability,p.response,g.revision,"
                            "g.mode,g.assistance,g.verdict,g.rationale FROM prompt p JOIN grade g ON g.id=p.id "
                            "WHERE p.id=? ORDER BY g.revision DESC LIMIT 1", (attempt,)).fetchone()
        if not legacy:
            return None
        payload = dict(legacy)
        revision = payload.pop("revision")
        event = db.execute("SELECT id FROM rl_event WHERE id=? OR (kind='assessment.mode_relabelled' AND "
                           "json_extract(payload,'$.attempt')=? AND json_extract(payload,'$.grade_revision')=?)",
                           (f"grade:{attempt}:{revision}", attempt, revision)).fetchone()
        return {"payload": payload, "grade_revision": revision, "event": event[0] if event else None}
    return {"payload": json.loads(row[0]), "grade_revision": row[1], "event": row[2]}


# ---------------------------------------------------------------------------
# Outbox (projection delivery after commit; replay-safe)
# ---------------------------------------------------------------------------
def scope_events(db, scope, after=0):
    """Projection cursor records, including historical events written before scope tagging."""
    return [dict(r) for r in db.execute("""
        SELECT e.id,e.seq,e.created,e.graph_revision FROM rl_event e
        LEFT JOIN rl_session s ON s.attempt=json_extract(e.payload,'$.attempt')
        LEFT JOIN rl_goal g ON g.id=COALESCE(s.goal,json_extract(e.payload,'$.goal'),
            CASE WHEN e.kind LIKE 'goal.%' THEN json_extract(e.payload,'$.id')
                 WHEN e.kind='group.added' THEN json_extract(e.payload,'$.target') END)
        LEFT JOIN rl_node n ON n.id=CASE WHEN e.kind='node.admitted' THEN json_extract(e.payload,'$.id')
                                         WHEN e.kind='group.added' THEN json_extract(e.payload,'$.target') END
        WHERE e.seq>? AND COALESCE(json_extract(e.payload,'$.owner'),g.scope,n.scope,'personal')=?
        ORDER BY e.seq""", (after, scope))]


def pending_outbox(db, target: str = "obsidian") -> list:
    return [dict(r) for r in db.execute(
        "SELECT o.event, o.target, o.attempts, e.kind, e.graph_revision FROM rl_outbox o JOIN rl_event e "
        "ON e.id=o.event WHERE o.target=? AND o.status!='done' ORDER BY e.seq", (target,))]


def mark_outbox(db, events: Iterable[str], target: str, ok: bool, error: str = "") -> None:
    for event in events:
        db.execute("UPDATE rl_outbox SET status=?, attempts=attempts+1, last_error=?, updated=? "
                   "WHERE event=? AND target=?", ("done" if ok else "failed", error or None, now(), event, target))


def sessions(db, limit: int = 20, owner: Optional[str] = None) -> list:
    rows = db.execute("SELECT s.*, p.cap, p.question, p.answered FROM rl_session s LEFT JOIN prompt p "
                      "ON p.id=s.attempt LEFT JOIN rl_goal g ON g.id=s.goal "
                      "WHERE (? IS NULL OR COALESCE(g.scope,'personal')=?) "
                      "ORDER BY s.updated DESC,s.id LIMIT ?", (owner, owner, limit)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["artifacts"] = json.loads(item["artifacts"])
        out.append(item)
    return out


def pending_attempts(db, owner: Optional[str] = None) -> list:
    rows = db.execute("SELECT p.id, p.scope, p.cap, p.question, p.opened, p.help, s.id AS session, s.goal, "
                      "s.kind, s.state, s.artifacts FROM prompt p LEFT JOIN rl_session s ON s.attempt=p.id "
                      "LEFT JOIN rl_goal g ON g.id=s.goal WHERE p.answered IS NULL "
                      "AND (? IS NULL OR COALESCE(g.scope,'personal')=?) "
                      "ORDER BY p.opened,p.rowid", (owner,owner)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["artifacts"] = json.loads(item["artifacts"] or "{}")
        out.append(item)
    return out


def describe(db, ident: str) -> dict:
    row = db.execute("SELECT id, kind, title, source FROM rl_node WHERE id=?", (ident,)).fetchone()
    if row:
        return dict(row)
    row = db.execute("SELECT id, title FROM capability WHERE id=?", (ident,)).fetchone()
    if row:
        return {"id": row[0], "kind": "capability", "title": row[1], "source": "legacy profile"}
    raise ValueError(f"unknown node {ident}")


def as_json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)
