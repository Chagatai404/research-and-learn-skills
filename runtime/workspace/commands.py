"""Argparse entry points for the native Obsidian workspace."""

import argparse
import json
from pathlib import Path

from runtime.contracts import STATE_DIR_NAME

from . import provision, render

STATE_DIR = Path.home() / STATE_DIR_NAME / "workspace"


def add_commands(subparsers):
    handlers = {
        "setup": "Initialize the native Obsidian workspace",
        "configure-obsidian": "Merge supported local Obsidian settings",
        "doctor": "Inspect the selected vault and local Obsidian capabilities",
        "repair": "Regenerate managed workspace views",
        "rollback": "Restore files from a workspace receipt",
        "status": "Report workspace projection and receipt status",
        "project": "Render a ProjectionModel JSON file into the vault",
    }
    for name, description in handlers.items():
        existing = subparsers.choices.get(name)
        parser = existing if existing is not None else subparsers.add_parser(name, help=description)
        # The host may also expose profile-backed status and project commands.
        for flag, options in (("--vault", {"type": Path, "required": existing is None}),
                              ("--state-dir", {"type": Path, "default": STATE_DIR})):
            if flag not in parser._option_string_actions:
                parser.add_argument(flag, **options)
        if "--apply" in parser._option_string_actions:
            parser.add_argument("--dry-run", dest="apply", action="store_false", default=argparse.SUPPRESS)
        else:
            mode = parser.add_mutually_exclusive_group()
            mode.add_argument("--apply", action="store_true")
            mode.add_argument("--dry-run", dest="apply", action="store_false")
            parser.set_defaults(apply=False)
        if name in {"setup", "configure-obsidian"}:
            parser.add_argument("--graph-filter", action="store_true")
        if name in {"doctor", "status"}:
            parser.add_argument("--json", action="store_true", help="Output JSON (the default)")
        if name == "rollback":
            parser.add_argument("--receipt-id", "--backup-id", dest="receipt_id", required=True)
        if name == "project":
            parser.add_argument("--projection", type=Path, required=existing is None)


def dispatch(args):
    command = getattr(args, "cmd", getattr(args, "command", None))
    if args.vault is None:
        raise ValueError("Choose a vault with --vault")
    if command == "doctor":
        return provision.doctor(args.vault)
    if command == "status":
        return provision.status(args.vault, args.state_dir)
    if command == "project":
        if args.projection is None:
            raise ValueError("Choose a projection JSON file with --projection")
        return render.render(json.loads(args.projection.read_bytes()), args.vault, args.state_dir, args.apply)
    if command == "rollback":
        return provision.rollback(args.receipt_id, args.vault, args.state_dir, args.apply)
    operations = {"setup": provision.setup, "configure-obsidian": provision.configure_obsidian,
                  "repair": provision.repair}
    if command not in operations:
        raise ValueError(f"Unsupported workspace command: {command}")
    options = {"graph_filter": args.graph_filter} if command != "repair" else {}
    return operations[command](args.vault, args.state_dir, args.apply, **options)
