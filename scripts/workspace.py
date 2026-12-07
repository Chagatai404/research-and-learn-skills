"""Research & Learn workspace: goals, frontier, practice, submission and Obsidian projection.

Every command prints JSON. The profile defaults to ~/.research-and-learn/profile.sqlite3 (or
RESEARCH_LEARN_PROFILE). Writes are transactional; projections are applied from the outbox
after commit and can be replayed with `project`.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import contracts as C  # noqa: E402
from runtime import loop  # noqa: E402
from runtime.knowledge import store  # noqa: E402

STATE_DIR = Path.home() / C.STATE_DIR_NAME
DEFAULT_DB = STATE_DIR / "profile.sqlite3"


def _workspace_commands():
    try:
        from runtime.workspace import commands
    except ImportError:
        return None
    return commands


def _date(text):
    return date.fromisoformat(text) if text else None


def _read_json(value: str) -> dict:
    if value.lstrip().startswith(("{", "[")):
        # Inline JSON can exceed a filesystem's maximum filename length.
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            # A real filename can also start with a bracket.
            pass
    path = Path(value)
    text = path.read_text(encoding="utf-8-sig") if path.is_file() else value
    return json.loads(text)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=Path(os.getenv("RESEARCH_LEARN_PROFILE", DEFAULT_DB)))
    parser.add_argument("--today", help="Override today's date (YYYY-MM-DD) for reproducible runs")
    sub = parser.add_subparsers(dest="cmd", required=True)

    goal = sub.add_parser("goal", help="Create, list or close goals").add_subparsers(dest="action", required=True)
    add = goal.add_parser("add")
    add.add_argument("id")
    add.add_argument("title")
    add.add_argument("--target", action="append", default=[], help="Capability ID or alias (repeatable)")
    add.add_argument("--alternative", nargs="+", action="append", default=[], metavar="MEMBER")
    add.add_argument("--level", choices=sorted(C.REQUIRED_LEVELS), default="routine")
    add.add_argument("--recency-days", type=int)
    add.add_argument("--budget-minutes", type=float)
    add.add_argument("--scope", default="personal")
    add.add_argument("--completion", default="", help="Human-readable completion criteria")
    goal.add_parser("list")
    confirm = goal.add_parser("confirm", help="Record human confirmation of the stated completion criteria")
    confirm.add_argument("id")
    confirm.add_argument("reason")
    close = goal.add_parser("state")
    close.add_argument("id")
    close.add_argument("state", choices=("active", "complete", "deferred", "archived"))
    close.add_argument("reason")

    admit = sub.add_parser("admit", help="Admit a concept/capability/task through the admission rules")
    admit.add_argument("kind", choices=("concept", "capability", "task"))
    admit.add_argument("id")
    admit.add_argument("title")
    admit.add_argument("--source", required=True, help="Locator, observed gap, or 'user goal'")
    admit.add_argument("--purpose", required=True, choices=store.PURPOSES)
    admit.add_argument("--alias", action="append", default=[])
    admit.add_argument("--minutes", type=float, help="Estimated active learner minutes")
    admit.add_argument("--allow-similar", action="store_true", help="Admit despite lexical near-duplicates")

    group = sub.add_parser("requires", help="Add an AND group of prerequisites (groups of a target are alternatives)")
    group.add_argument("target")
    group.add_argument("group")
    group.add_argument("members", nargs="+")
    group.add_argument("--source", required=True)
    group.add_argument("--scope")
    group.add_argument("--optional", action="store_true")

    tasks = sub.add_parser("task").add_subparsers(dest="action", required=True)
    approve = tasks.add_parser("approve")
    approve.add_argument("goal")
    approve.add_argument("task")
    approve.add_argument("authorization")
    decide = tasks.add_parser("decide")
    decide.add_argument("goal")
    decide.add_argument("task")
    decide.add_argument("outcome", choices=("supported", "rejected", "inconclusive", "deferred"))
    decide.add_argument("evidence")
    nxt = sub.add_parser("next", help="Resume or rank the next action for a goal")
    nxt.add_argument("goal", nargs="?")
    nxt.add_argument("--limit", type=int, default=3)

    practice = sub.add_parser("practice", help="Open one pending question (typed answer)")
    practice.add_argument("capability")
    practice.add_argument("question")
    practice.add_argument("--goal")
    practice.add_argument("--rubric", default="", help="Private grading criteria (stored in the profile only)")
    practice.add_argument("--scope")
    practice.add_argument("--mode", choices=sorted(C.MODES), default="routine")

    bind = sub.add_parser("bind-attempt", help="Bind historical work after reviewing its original mode")
    bind.add_argument("attempt")
    bind.add_argument("--mode", required=True, choices=sorted(C.MODES))

    relabel = sub.add_parser("relabel-mode", help="Record a reviewed mode correction on a legacy grade")
    relabel.add_argument("attempt")
    relabel.add_argument("--mode", required=True, choices=C.MODES)
    relabel.add_argument("--reason", required=True)

    abandon = sub.add_parser("abandon", help="Close a pending attempt without recording evidence")
    abandon.add_argument("attempt")
    abandon.add_argument("--reason", required=True)

    submit = sub.add_parser("submit", help="Commit an assessment proposal (JSON file or text) and replan")
    submit.add_argument("proposal")
    submit.add_argument("--expected-revision", type=int)

    sub.add_parser("status", help="Goals, pending attempts, revision and outbox")
    sub.add_parser("projection", help="Print the ProjectionModel JSON for the Obsidian renderer")

    export = sub.add_parser("export", help="Write a portable profile ZIP")
    export.add_argument("destination", type=Path)
    export.add_argument("--include-private", action="store_true")
    data = sub.add_parser("import-data", help="Preview or apply a portable profile ZIP")
    data.add_argument("source", type=Path)
    data.add_argument("--apply", action="store_true")

    project = sub.add_parser("project", help="Render pending outbox events into the vault")
    project.add_argument("--vault", type=Path, required=True)
    project.add_argument("--state-dir", type=Path, default=STATE_DIR / "workspace")
    project.add_argument("--scope", default="personal")
    project.add_argument("--apply", action="store_true")

    worksheet = sub.add_parser("worksheet", help="Generate a worksheet, place it in the vault and open an attempt")
    worksheet.add_argument("spec", help="rl-worksheet/1 JSON file")
    worksheet.add_argument("--vault", type=Path, required=True)
    worksheet.add_argument("--capability", required=True)
    worksheet.add_argument("--goal")
    worksheet.add_argument("--mode", choices=sorted(C.MODES), default="routine")
    worksheet.add_argument("--engine", default="auto", choices=("auto", "typst", "latex"))
    worksheet.add_argument("--state-dir", type=Path, default=STATE_DIR)

    doc = sub.add_parser("document-status", help="Report the live notebook revision for a pending worksheet")
    doc.add_argument("attempt")
    doc.add_argument("--vault", type=Path, required=True)

    snap = sub.add_parser("snapshot", help="Freeze an immutable submission snapshot for a worksheet attempt")
    snap.add_argument("attempt")
    snap.add_argument("--vault", type=Path, required=True)
    snap.add_argument("--state-dir", type=Path, default=STATE_DIR)
    snap.add_argument("--confirm-complete", action="store_true",
                      help="Learner confirmed every page is written and synced")
    snap.add_argument("--accept-kept-ink", action="store_true",
                      help="Learner accepts ink that one device erased while another was changing it")

    commands = _workspace_commands()
    if commands is not None:
        commands.add_commands(sub)
    from runtime.kag import commands as kag_commands, knowledge_commands
    from runtime.workspace import filing
    kag_commands.add_commands(sub)
    knowledge_commands.add_commands(sub)
    sub.choices["sync"].add_argument("--state-dir", type=Path, help="Filing journal directory")
    _add_filing(sub, filing)
    return parser


def _add_filing(sub, filing):
    from runtime.kag.store import DEFAULT_DB as KAG_DB

    def options(parser, *, command=False):
        parser.add_argument("--vault", type=Path, default=None if command else argparse.SUPPRESS)
        parser.add_argument("--kag-db", type=Path, default=KAG_DB if command else argparse.SUPPRESS)
        parser.add_argument("--state-dir", type=Path, default=filing.DEFAULT_STATE if command else argparse.SUPPRESS)

    parent = sub.add_parser("file", help="Organize vault notes with recoverable moves")
    options(parent, command=True)
    actions = parent.add_subparsers(dest="action", required=True)
    auto = actions.add_parser("auto", help="File inbox notes with one clear destination")
    move = actions.add_parser("move", help="File one note to a canonical folder")
    move.add_argument("source")
    move.add_argument("dest_folder")
    move.add_argument("--reason", required=True)
    move.add_argument("--name")
    move.add_argument("--asked", action="store_true", help="The user explicitly asked for this move")
    for parser in (auto, move):
        parser.add_argument("--dry-run", action="store_true")
        options(parser)
    listing = actions.add_parser("list", help="List recent filing receipts")
    listing.add_argument("--limit", type=int, default=filing.SHOWN)
    options(listing)
    for action in ("undo", "reunite"):
        parser = actions.add_parser(action)
        parser.add_argument("id")
        options(parser)


def _copy_profile(source, destination):
    if source.is_file():
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)


def run_data(args):
    from runtime import export
    if args.cmd == "export":
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "export.sqlite3"
            _copy_profile(args.db, copy)
            with closing(store.open_store(copy)) as db:
                return export.export_bundle(db, args.destination, args.include_private)
    manifest, files = export.read_bundle(args.source)
    export.assert_profile_outside_vault(args.db)
    if args.apply:
        with closing(store.open_store(args.db)) as db:
            return export.import_bundle(db, args.db, manifest, files, apply=True)
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "preview.sqlite3"
        _copy_profile(args.db, copy)
        with closing(store.open_store(copy)) as db:
            return export.import_bundle(db, args.db, manifest, files, apply=False)


def run_db(args) -> dict:
    today = _date(args.today)
    if getattr(args, "vault", None):
        from runtime.workspace.vault import vault_root, state_root
        root = vault_root(args.vault)
        state_root(root, args.db)
        for suffix in ("-wal", "-shm", "-journal"):
            state_root(root, str(args.db) + suffix)
        state_root(root, args.db.parent / "backups")
        if getattr(args, "state_dir", None):
            state_root(root, args.state_dir)
    if args.cmd == "projection" or (args.cmd == "project" and not args.apply):
        # An unmigrated or absent profile can still be previewed without initializing it.
        with tempfile.TemporaryDirectory() as temp:
            copy = Path(temp) / "preview.sqlite3"
            _copy_profile(args.db, copy)
            with closing(store.open_store(copy)) as db:
                return _dispatch_db(db, args, today)
    db = store.open_store(args.db)
    try:
        result = _dispatch_db(db, args, today)
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _dispatch_db(db, args, today) -> dict:
    if args.cmd == "goal":
        if args.action == "add":
            return store.create_goal(db, args.id, args.title, args.target, level=args.level,
                                     recency_days=args.recency_days, budget_minutes=args.budget_minutes,
                                     completion=args.completion, scope=args.scope, alternatives=args.alternative)
        if args.action == "list":
            return {"goals": store.goals(db, ("active", "complete", "deferred", "archived"))}
        if args.action == "confirm":
            if loop.next_step(db, args.id, today=today, persist=False)["status"] != "confirmation_required":
                raise ValueError("goal must meet its evidence requirements before confirmation")
            store.set_goal_state(db, args.id, "complete", args.reason, basis="confirmation")
        else:
            store.set_goal_state(db, args.id, args.state, args.reason)
        return {"ok": True}
    if args.cmd == "admit":
        return store.admit_node(db, args.kind, args.id, args.title, args.source, args.purpose, args.alias,
                                args.minutes, allow_similar=args.allow_similar)
    if args.cmd == "task":
        if args.action == "approve":
            return store.task_decision(db, args.goal, args.task, approval=args.authorization)
        return store.task_decision(db, args.goal, args.task, outcome=args.outcome, evidence=args.evidence)
    if args.cmd == "requires":
        return store.add_group(db, args.target, args.group, args.members, args.source, args.optional, scope=args.scope)
    if args.cmd == "next":
        return loop.next_step(db, args.goal, today=today, limit=args.limit)
    if args.cmd == "practice":
        return loop.practice(db, args.goal, args.capability, args.question, rubric=args.rubric, scope=args.scope,
                             artifacts={"mode": args.mode})
    if args.cmd == "bind-attempt":
        return store.bind_attempt(db, args.attempt, args.mode)
    if args.cmd == "relabel-mode":
        return store.relabel_mode(db, args.attempt, args.mode, args.reason, today=today)
    if args.cmd == "abandon":
        return store.abandon_attempt(db, args.attempt, args.reason)
    if args.cmd == "submit":
        return loop.submit(db, _read_json(args.proposal), args.expected_revision, today=today)
    if args.cmd == "status":
        result = {"graph_revision": store.graph_revision(db), "goals": store.goals(db),
                  "pending": store.pending_attempts(db),
                  "recent_sessions": store.sessions(db, 5)}
        blocked = store.blocked_merges(db)
        if blocked:
            result["blocked_merges"] = blocked
        if getattr(args, "vault", None):
            from runtime.workspace import provision
            from runtime.workspace.vault import vault_root
            root = vault_root(args.vault)
            binding = db.execute("SELECT value FROM rl_meta WHERE key=?", (f"projection:{root}",)).fetchone()
            cursor = db.execute("SELECT value FROM rl_meta WHERE key=?", (f"delivered:{root}",)).fetchone()
            result["outbox_pending"] = len(store.scope_events(db, binding[0] if binding else 'personal',
                                                              after=int(cursor[0]) if cursor else 0))
            result["workspace"] = provision.status(args.vault, args.state_dir)
            result["receipts"] = result["workspace"]["receipts"]
        else:
            result["outbox_pending"] = len(store.pending_outbox(db))
        return result
    if args.cmd == "projection":
        return loop.projection(db, today=today)
    if args.cmd == "project":
        from runtime import session
        return session.project(db, args.vault, args.state_dir, apply=args.apply, today=today, scope=args.scope)
    if args.cmd == "worksheet":
        from runtime import session
        return session.start_worksheet(db, _read_json(args.spec), args.vault, args.capability, args.goal,
                                       args.engine, args.state_dir, args.mode)
    if args.cmd == "document-status":
        from runtime import session
        return session.document_status(db, args.attempt, args.vault)
    if args.cmd == "snapshot":
        from runtime import session
        return session.freeze_submission(db, args.attempt, args.vault, args.state_dir, args.confirm_complete,
                                         args.accept_kept_ink)
    raise ValueError(f"unknown command {args.cmd}")


DB_COMMANDS = {"task", "goal", "admit", "requires", "next", "practice", "submit", "status", "projection", "project",
               "worksheet", "document-status", "snapshot", "bind-attempt", "abandon", "relabel-mode"}


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")   # JSON output is UTF-8 on every platform
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "kag":
            from runtime.kag import commands as kag_commands
            result = kag_commands.dispatch(args)
        elif args.cmd == "file":
            from runtime.workspace import filing
            result = filing.dispatch(args)
        elif args.cmd == "sync":
            from runtime.kag.sync import sync
            result = sync(args.kag_db, args.profile, vault=args.vault, dry_run=args.dry_run,
                          confirm_removals=args.confirm_removals, accept=args.accept, everything=args.all,
                          state_dir=args.state_dir)
        elif args.cmd in ("retrieve", "kag-link", "kag-propose"):
            from runtime.kag import knowledge_commands
            result = knowledge_commands.dispatch(args)
        elif args.cmd == "project" and getattr(args, "projection", None):
            result = _workspace_commands().dispatch(args)   # render a supplied ProjectionModel file
        elif args.cmd in ("export", "import-data"):
            result = run_data(args)
        elif args.cmd in DB_COMMANDS:
            result = run_db(args)
        else:
            commands = _workspace_commands()
            if commands is None:
                raise ValueError(f"{args.cmd} needs runtime.workspace, which is not installed")
            result = commands.dispatch(args)
        print(store.as_json(result))
    except (ValueError, OSError, sqlite3.Error, KeyError, RuntimeError) as exc:
        # RuntimeError covers missing optional tools (worksheet.ToolUnavailable) with a clean message.
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
