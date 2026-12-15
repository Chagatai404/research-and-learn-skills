"""Argparse entry points for concept linking, admission proposals and hybrid retrieval."""

import json
from pathlib import Path

from runtime.contracts import STATE_DIR_NAME

from . import knowledge, retrieve, store, sync

DEFAULT_PROFILE = Path.home() / STATE_DIR_NAME / "profile.sqlite3"
COMMANDS = ("retrieve", "kag-link", "kag-propose", "sync")


def _options(parser, scope=True):
    parser.add_argument("--kag-db", type=Path, default=store.DEFAULT_DB,
                        help=f"Local index file (default: {store.DEFAULT_DB})")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE,
                        help="Learner profile, opened read-only; a missing file means lexical only")
    if scope:
        parser.add_argument("--scope-id")


def add_commands(subparsers):
    ask = subparsers.add_parser("retrieve", help="Retrieve passages using the index and the concept graph")
    ask.add_argument("question")
    ask.add_argument("--also", action="append", default=[], metavar="TEXT",
                     help="Another wording searched with the question, such as terms in another language "
                          "or a sentence a good answer would contain (repeatable)")
    ask.add_argument("--goal")
    ask.add_argument("--budget", type=int, default=6000, help="Maximum characters of passage text")
    ask.add_argument("--limit", type=int, default=8)
    ask.set_defaults(kag_knowledge_command="retrieve")
    linking = subparsers.add_parser("kag-link", help="Link indexed passages to admitted concepts")
    linking.set_defaults(kag_knowledge_command="kag-link")
    propose = subparsers.add_parser("kag-propose", help="Check host concept proposals against the index")
    propose.add_argument("file", type=Path, help="JSON list of {title, kind, locator, purpose, aliases}")
    propose.set_defaults(kag_knowledge_command="kag-propose")
    for parser in (ask, linking, propose):
        _options(parser)
    check = subparsers.add_parser("sync", help="Refresh attached folders and report changes",
                                 description="Refresh search, follow verified folder moves and retain missing files for 60 days.")
    check.add_argument("--vault", type=Path, help="Obsidian vault; needed once, and only if no vault folder is attached")
    check.add_argument("--forget-vault", action="store_true", help="Stop looking for a vault that is gone for good")
    check.add_argument("--dry-run", action="store_true", help="Report without changing the index")
    check.add_argument("--accept", action="append", default=[], metavar="ITEM_ID",
                       help="Accept previously listed names for this item")
    check.add_argument("--all", action="store_true", help="Describe every open item with every name")
    _options(check, scope=False)
    check.set_defaults(kag_knowledge_command="sync")


def dispatch(args) -> dict:
    command = args.kag_knowledge_command
    if command == "retrieve":
        return retrieve.retrieve(args.kag_db, args.question, args.profile, args.scope_id,
                                 args.goal, args.budget, args.limit, also=args.also)
    if command == "kag-link":
        return knowledge.link(args.kag_db, args.profile, args.scope_id)
    if command == "sync":
        return sync.sync(args.kag_db, args.profile, vault=args.vault, dry_run=args.dry_run,
                         accept=args.accept, everything=args.all, forget_vault=args.forget_vault,
                         state_dir=getattr(args, "state_dir", None))
    if command == "kag-propose":
        items = json.loads(Path(args.file).read_text(encoding="utf-8"))
        return knowledge.propose(args.kag_db, items, args.scope_id)
    raise ValueError(f"Unsupported KAG knowledge command: {command}")
