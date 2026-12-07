"""Argparse entry points for the local document index."""

import argparse
from pathlib import Path

from . import store, transcribe


def _database_option(parser):
    parser.add_argument("--kag-db", type=Path, default=argparse.SUPPRESS,
                        help=f"Local index file (default: {store.DEFAULT_DB})")


def add_commands(subparsers):
    kag = subparsers.add_parser("kag", help="Index and search registered local documents")
    _database_option(kag)
    commands = kag.add_subparsers(dest="kag_command", required=True)
    sources = commands.add_parser("sources", help="Manage registered source folders")
    _database_option(sources)
    actions = sources.add_subparsers(dest="kag_source_command", required=True)
    add = actions.add_parser("add", help="Register a source folder")
    add.add_argument("path", type=Path)
    add.add_argument("--scope", choices=store.SCOPES, required=True)
    add.add_argument("--id", dest="scope_id", required=True)
    add.add_argument("--include", action="append", default=[])
    add.add_argument("--exclude", action="append", default=[])
    listing = actions.add_parser("list", help="List registered source folders")
    relocate = actions.add_parser("relocate", help="Point a source at its folder's new place and keep the index")
    relocate.add_argument("selector", metavar="id-or-path")
    relocate.add_argument("path", type=Path)
    relocate.add_argument("--force", action="store_true", help="Accept a folder with mostly different files")
    remove = actions.add_parser("remove", help="Remove a source and its indexed rows")
    remove.add_argument("selector", metavar="id-or-path")
    ingest = commands.add_parser("ingest", help="Refresh the index incrementally")
    ingest.add_argument("--source", metavar="ID")
    ingest.add_argument("--dry-run", action="store_true")
    ingest.add_argument("--rehash", action="store_true",
                        help="Hash every file instead of trusting size, mtime and ctime")
    ingest.add_argument("--confirm-removals", action="append", default=[], metavar="SOURCE_OR_SCOPE_ID",
                        help="Apply a held removal after the user confirmed the files are really gone")
    ask = commands.add_parser("ask", help="Find source passages with exact locators")
    ask.add_argument("query")
    ask.add_argument("--scope-id")
    ask.add_argument("--limit", type=int, default=8)
    status = commands.add_parser("status", help="Report index and extractor status")
    transcription = commands.add_parser("transcribe", help="Export pages and cache host transcriptions")
    actions = transcription.add_subparsers(dest="kag_transcribe_command", required=True)
    export = actions.add_parser("next", help="Export the next batch of page images")
    export.add_argument("--scope-id")
    export.add_argument("--limit", type=int, default=10)
    export.add_argument("--out", type=Path)
    submit = actions.add_parser("submit", help="Validate and index transcription JSON")
    submit.add_argument("file", type=Path)
    submit.add_argument("--engine", required=True)
    submit.add_argument("--replace", action="store_true")
    verify = actions.add_parser("verify", help="Mark the current transcript as verified")
    verify.add_argument("page_key", metavar="PAGE_KEY")
    progress = actions.add_parser("status", help="Count pending and completed pages by scope")
    require = actions.add_parser("require", help="Require transcription for matching PDFs")
    ignore = actions.add_parser("ignore", help="Keep the text layer for matching PDFs")
    for parser in (require, ignore):
        parser.add_argument("pattern", metavar="PATH_OR_GLOB")
    for parser in (add, listing, relocate, remove, ingest, ask, status, transcription, export, submit, verify, progress,
                   require, ignore):
        _database_option(parser)


def dispatch(args) -> dict:
    path = getattr(args, "kag_db", store.DEFAULT_DB)
    command = args.kag_command
    if command == "sources":
        action = args.kag_source_command
        if action == "add":
            return store.add_source(path, args.path, args.scope, args.scope_id, args.include, args.exclude)
        if action == "relocate":
            return store.relocate_source(path, args.selector, args.path, args.force)
        if action == "remove":
            return store.remove_source(path, args.selector)
        return store.list_sources(path)
    if command == "ingest":
        return store.ingest(path, args.source, args.dry_run, rehash=args.rehash,
                            confirm_removals=args.confirm_removals)
    if command == "ask":
        return store.ask(path, args.query, args.scope_id, args.limit)
    if command == "status":
        return store.status(path)
    if command == "transcribe":
        action = args.kag_transcribe_command
        if action == "next":
            return transcribe.next_batch(path, args.scope_id, args.limit, args.out)
        if action == "submit":
            return transcribe.submit(path, args.file, args.engine, args.replace)
        if action == "verify":
            return transcribe.verify(path, args.page_key)
        if action in {"require", "ignore"}:
            return transcribe.override(path, args.pattern, action)
        return transcribe.status(path)
    raise ValueError(f"Unsupported KAG command: {command}")
