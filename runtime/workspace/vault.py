"""Vault path validation and recoverable, hash-checked file writes."""

import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from runtime.contracts import GENERATED_ROOT

CONFIG_FILES = {"core-plugins.json", "graph.json", "types.json", "bookmarks.json"}
GENERATED = (
    r"(Home|Help)\.md",
    r"(Goals|Knowledge/(Concepts|Capabilities)|Learning/Reviews)/[^/]+\.md",
    r"Learning/Sessions/[^/]+/Session\.md",
    r"Research/Projects/[^/]+/(Index|Tasks/[^/]+|Evidence/[^/]+)\.md",
    r"Views/(Goals|Frontier|Reviews|Sessions|Research|Knowledge)\.base",
    r"Maps/[^/]+\.canvas",
)
UNSAFE = re.compile(r'[\x00-\x1f<>:"|?*]|[ .]$')
DEVICES = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)', re.I)


def check_node(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise ValueError(f"Linked path is unsupported: {path}")


def checked(path):
    path = Path(path)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise ValueError(f"Use a path without traversal: {path}")
    path = path.absolute()
    for part in reversed((path, *path.parents)):
        check_node(part)
    return path


def vault_root(vault):
    root = checked(vault)
    if not root.is_dir():
        raise NotADirectoryError(root)
    return root.resolve(strict=True)


def within(root, relative):
    parts = os.fspath(relative).replace("\\", "/").split("/")
    if any(not part or part in {".", ".."} or UNSAFE.search(part) or DEVICES.match(part)
           for part in parts):
        raise ValueError(f"Expected a safe vault-relative path: {relative}")
    return checked(root.joinpath(*parts))


def generated_path(root, relative):
    # Conflict proposals are siblings of reserved paths and use a Markdown extension.
    name = relative.removesuffix(".rl-conflict.md")
    if name != relative and not name.endswith((".base", ".canvas")):
        name += ".md"
    if not name.startswith(GENERATED_ROOT + "/"):
        raise ValueError(f"Path is outside the generated root: {relative}")
    tail = name[len(GENERATED_ROOT) + 1:]
    if not any(re.fullmatch(pattern, tail) for pattern in GENERATED):
        raise ValueError(f"Path is not reserved for the workspace: {relative}")
    return within(root, relative)


def config_folder(root):
    candidates = []
    for child in sorted(root.iterdir()):
        try:
            check_node(child)
        except ValueError:
            continue
        if not child.is_dir() or child.name.casefold() == GENERATED_ROOT.casefold():
            continue
        markers = [within(root, f"{child.name}/{name}") for name in ("app.json", "core-plugins.json")]
        if any(marker.is_file() for marker in markers):
            candidates.append(child)
    if len(candidates) > 1:
        raise ValueError("Multiple Obsidian config folders found: " + ", ".join(p.name for p in candidates))
    return candidates[0] if candidates else None


def state_root(root, state_dir):
    state = checked(state_dir)
    if state.resolve().is_relative_to(root):
        raise ValueError("Receipts and backups must be outside the vault")
    return state


def read(path):
    path = checked(path)
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        return path.read_bytes()
    except FileNotFoundError:
        return None


def digest(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


@contextmanager
def lock(path):
    """Lock a persistent state file until the owning process closes it or exits."""
    path = checked(path)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (PermissionError, BlockingIOError) as error:
            raise ValueError(f"Another workspace operation holds the state lock: {path}") from error
        # Closing the handle releases the lock. Keep the same file for future holders.
        yield


def write(path, content, expected, guard=None):
    """Publish a temporary sibling after verifying the preview hash again."""
    path = checked(path)
    if content is None and expected is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if digest(read(path)) != expected:
        raise ValueError(f"File changed since preview: {path}")
    if content is None:
        if guard:
            guard()
        path.unlink()
        return
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if digest(read(path)) != expected:
            raise ValueError(f"Concurrent edit detected: {path}")
        if guard:
            guard()
        if expected is not None:
            os.replace(temporary, path)
        elif os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
