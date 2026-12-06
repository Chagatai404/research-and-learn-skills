"""Constrained adapter for the optional Obsidian desktop CLI."""

import os
import shutil
import subprocess
from pathlib import Path

from .vault import vault_root, within

DISABLED = "command line interface is not enabled"
PARAMETERS = {
    "version": set(),
    "vault": {"info"},
    "plugins": {"filter", "format", "versions"},
    "base:query": {"path", "view", "format"},
    "open": {"path"},
    "bookmark": {"file", "title"},
}


def executable():
    found = shutil.which("obsidian")
    if found:
        return found
    if os.name == "nt":
        path = Path(r"C:\Program Files\Obsidian\Obsidian.com")
        if path.is_file():
            return str(path)
    return None


def run(vault, command, **parameters):
    if command not in PARAMETERS or not parameters.keys() <= PARAMETERS[command]:
        raise ValueError(f"Unsupported Obsidian CLI command or parameters: {command}")
    if command == "vault" and parameters != {"info": "path"}:
        raise ValueError("Use vault info=path to verify the selected vault")
    root = vault_root(vault)
    if command in {"open", "base:query", "bookmark"}:
        key = "file" if command == "bookmark" else "path"
        if key not in parameters or not within(root, parameters[key]).is_file():
            raise ValueError("Specify an existing vault-relative file")
    binary = executable()
    if not binary:
        return {"enabled": False, "output": "", "diagnostic": "Obsidian CLI executable unavailable"}

    def invoke(action, **values):
        return subprocess.run(
            [binary, f"vault={root.name}", action, *(f"{k}={v}" for k, v in values.items())],
            cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
        )

    def parse(process):
        output = process.stdout.strip()
        detail = "\n".join((output, process.stderr.strip())).strip()
        if DISABLED in detail.casefold():
            return {"enabled": False, "output": output, "diagnostic": detail}
        return {"enabled": process.returncode == 0, "output": output,
                "diagnostic": detail if process.returncode else None}

    try:
        identity = parse(invoke("vault", info="path"))
        if not identity["enabled"]:
            return identity
        try:
            matches = Path(identity["output"]).samefile(root)
        except OSError:
            matches = False
        if not matches:
            return {"enabled": True, "output": "", "diagnostic": "Obsidian CLI selected a different vault"}
        return identity if command == "vault" else parse(invoke(command, **parameters))
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"enabled": None, "output": "", "diagnostic": str(error)}
