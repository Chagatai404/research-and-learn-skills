"""File user material in the vault with a write-ahead, per-vault undo journal.

Strict on purpose: an undecided note costs one question, a wrong or damaging move costs trust.
"""

import fnmatch
import json
import os
import posixpath
import re
import stat
import tempfile
import time
import unicodedata
import uuid
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from runtime.contracts import GENERATED_ROOT, STATE_DIR_NAME
from runtime.documents import finenotes, snapshot
from runtime.documents._limits import CaptureBudget, MAX_NOTE_FILE_BYTES
from runtime.documents._paths import check_node, make_dirs, read_stable
from runtime.kag import paths as kag_paths

from . import vault
from .filing_io import _clean_edit, _edit_temporary, _hash, _identity, _info, _replace_edit, _stamp, _transfer, _unlink
from .filing_text import (FRONT, SCHEME, TARGET, _add_properties, _drop_properties, _encode, _mask, _properties,
                          _rewrite, _scalar, _suffix, _targets, _text)
from .receipts import RECEIPT_ID

DEFAULT_STATE = Path(os.getenv("RESEARCH_LEARN_FILING_STATE") or Path.home() / STATE_DIR_NAME / "filing")
COMMAND = "python scripts/workspace.py file"
PROJECTS = "01 Projects"
INBOXES = {"00 inbox", "finenotes inbox"}
NOTEBOOK = ".notebook.md"
HOLD_SECONDS = 30 * 60
TIME_LIMIT = 60  # seconds; stop between moves so that a caller's timeout never lands inside one
MAX_FILED = 50
PAGE = 10
LONG_TEXT = 200  # shorter notes are too alike to be recognised by their content
OFFICE = {".pdf", ".doc", ".docx", ".odt", ".rtf", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods"}
STUDY = OFFICE | {".md", ".tex", ".html", ".txt"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".heic", ".avif", ".tiff"}
LINKING = {".md", ".canvas"}
PROTECTED = {"90 templates", "99 archive", "99 attachments", "templates", "archive", "attachments",
             GENERATED_ROOT.casefold()} | kag_paths.HARD_DIRS
TRANSIENT = (".syncthing.*", "~syncthing~*", "*.sync-conflict-*")
GLOBAL_FOLDERS = {"03 Sources/Papers", "03 Sources/Books", "03 Sources/Documentation", "04 Decisions", "05 Daily"}
SCOPED_FOLDERS = {"Lectures", "Topics", "Handouts", "Sources", "Notebooks", "Notes"}
PROJECT_FOLDERS = {"Questions", "Experiments", "Repositories", "Sources/Papers"}
TYPED_FOLDERS = {"lecture": "Lectures", "topic": "Topics", "source": "Sources"}


# --- names and places --------------------------------------------------------------------------

def _key(text):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _protected(part):
    return part.startswith(".") or _key(part) in PROTECTED


def _hidden(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN)


def _transient(name):
    return any(fnmatch.fnmatchcase(_key(name), pattern) for pattern in TRANSIENT)


def _notebook(relative):
    return relative.casefold().endswith(NOTEBOOK)


def _stem(relative):
    """The name a short link uses: without `.md`, but with any other extension."""
    return _key(posixpath.basename(relative)).removesuffix(".md")


def _standalone(anchor):
    """Whether a notebook is the only thing in its folder."""
    if not _notebook(anchor.name) or _key(anchor.parent.name) in INBOXES:
        return False
    return all(path == anchor or path.name == "Pages" and vault.checked(path).is_dir()
               for path in anchor.parent.iterdir())


def _born_since(path, first):
    """Whether a root file was created after filing was first used in this vault."""
    info = check_node(path)
    if not info or _key(path.name) in first["names"] or _identity(info) in first["identities"]:
        return False
    born = getattr(info, "st_birthtime", None)
    born = born * 10**9 if born else info.st_ctime_ns if os.name == "nt" else info.st_mtime_ns
    return born >= first["at"] - 2 * 10**9  # file clocks are coarser than time_ns


def inbox_place(root, relative, first=None):
    """Whether a vault-relative file is in one of the user's filing inboxes.

    With the record of the first use, an older file or notebook folder at the vault root, or an older
    loose file in 01 Projects, is not.
    """
    parts = PurePosixPath(relative).parts
    if not parts or any(_protected(part) for part in parts) or "pages" in map(_key, parts[:-1]):
        return False
    top = _key(parts[0])
    if len(parts) == 1 or len(parts) == 2 and top == PROJECTS.casefold():
        return top != "home.md" and (first is None or _born_since(Path(root) / relative, first))
    if top in INBOXES:
        return True
    canonical = {PROJECTS.casefold(), "02 knowledge", "03 sources", "04 decisions", "05 daily"}
    if len(parts) == 2 and top not in canonical and _notebook(parts[-1]):
        try:
            path = vault.within(Path(root), relative)
            return _standalone(path) and (first is None or _born_since(path, first))
        except (OSError, ValueError):
            return False
    return False


def _candidate_file(relative):
    parts = PurePosixPath(relative).parts
    name = parts[-1]
    return (not any(_protected(part) for part in parts) and "pages" not in map(_key, parts[:-1])
            and not _transient(name) and _suffix(name) in STUDY | IMAGES
            and not any(fnmatch.fnmatchcase(_key(name), pattern) for pattern in kag_paths.HARD_FILES))


def _check_temps(folder):
    if any(_transient(path.name) for path in folder.iterdir()):
        raise ValueError(f"Syncthing temporary or conflict file in {folder.name}")


def _quiet(path):
    stamp = _stamp(path)
    if max(stamp[2:]) > time.time_ns() - HOLD_SECONDS * 10**9:
        raise ValueError(f"Changed or arrived within 30 minutes: {path.name}")
    return stamp


# --- links -------------------------------------------------------------------------------------


class Snapshot:
    """The vault as listed once per run, with each text read at most once; moves keep it current."""

    def __init__(self, root):
        self.root = root
        self.files, self.names, self._texts, self._assets = {}, defaultdict(set), {}, None
        pending = [("", root)]
        while pending:
            prefix, folder = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.name.startswith(".") or entry.name.casefold() in kag_paths.HARD_DIRS:
                            continue
                        info = entry.stat(follow_symlinks=False)
                        attributes = getattr(info, "st_file_attributes", 0)
                        if attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            pending.append((f"{prefix}{entry.name}/", entry.path))
                        elif stat.S_ISREG(info.st_mode):
                            self._add(prefix + entry.name)
            except OSError:
                continue

    def _add(self, relative):
        self.files[_key(relative)] = relative
        for name in (_key(posixpath.basename(relative)), _stem(relative)):
            self.names[name].add(relative)

    def moved(self, moves, edited):
        for old, new in moves.items():
            self.files.pop(_key(old), None)
            for name in (_key(posixpath.basename(old)), _stem(old)):
                self.names[name].discard(old)
            self._add(new)
        for relative in (*moves, *moves.values(), *edited):
            self._texts.pop(relative, None)

    def _read(self, relative):
        """The searchable form of a text file. Files that cannot contain a link are left out cheaply."""
        data = b""
        if "pages" not in map(_key, relative.split("/")[:-1]):
            try:
                data = (self.root / relative).read_bytes()
            except OSError:
                pass
        if _suffix(relative) in LINKING and not any(
                mark in data for mark in (b"[[", b"](", b"]:", b'"file"', b"src=", b"href=")):
            data = b""
        text = data.decode("utf-8", "replace")
        if "%" in text:  # both forms: a name may itself contain a percent escape
            text += " " + unquote(text)
        return _key(text)

    def mentioning(self, words, suffixes=LINKING):
        words = [_key(word) for word in words]
        wanted = [relative for relative in self.files.values() if _suffix(relative) in suffixes]
        if missing := [relative for relative in wanted if relative not in self._texts]:
            with ThreadPoolExecutor(8) as pool:  # a virus scanner delays each first read
                self._texts.update(zip(missing, pool.map(self._read, missing)))
        return sorted(relative for relative in wanted if any(word in self._texts[relative] for word in words))

    def resolve(self, target, owner, moves={}):
        """The files a link in `owner` can mean, as Obsidian looks them up, once `moves` are made."""
        target = target.strip()
        if not target or target.startswith("//") or SCHEME.match(target):
            return frozenset()
        gone = {_key(old) for old in moves}
        added = {_key(new): new for new in moves.values()}
        beside = posixpath.normpath(posixpath.join(posixpath.dirname(owner), target))
        rooted = target.startswith("/")
        relative = target.startswith(("./", "../"))
        for path in [target.lstrip("/")] if rooted else [beside] if relative else [beside, target]:
            for key in (_key(path), _key(path) + ".md"):
                if key in added or key not in gone and key in self.files:
                    return frozenset([added.get(key) or self.files[key]])
        if rooted or relative:
            return frozenset()
        tail = _key(target)
        base = tail.rsplit("/", 1)[-1]
        pool = [path for path in self.names.get(base, ()) if _key(path) not in gone]
        pool += [new for new in moves.values() if base in (_key(posixpath.basename(new)), _stem(new))]
        return frozenset(path for path in pool for key in (_key(path), _key(path).removesuffix(".md"))
                         if key == tail or key.endswith("/" + tail))

    def assets(self):
        """Paths that FineNotes notebooks refer to, and whether any notebook could not be read."""
        if self._assets is None:
            found, unreadable = set(), False
            for anchor in filter(_notebook, list(self.files.values())):
                try:
                    budget = CaptureBudget()
                    record, label = _payload(vault.within(self.root, anchor), "goodobsidian", budget)
                    found.update(map(_key, _asset_refs(record)))
                    for path in _owned_paths(self.root, self.root / anchor, label)[1]:
                        match = finenotes._DEVICE_FILE.fullmatch(path.name)
                        if match:
                            kind = "finenotes-meta" if match[1] == "_meta" else "finenotes-page"
                            found.update(map(_key, _asset_refs(_payload(path, kind, budget)[0])))
                        elif path.suffix.casefold() == ".md" and not _transient(path.name):
                            unreadable = True
                except (OSError, ValueError, zlib.error):
                    unreadable = True
            self._assets = found, unreadable
        return self._assets


# --- notebooks ---------------------------------------------------------------------------------

def _payload(path, label, budget):
    content, _ = read_stable(path, max_bytes=min(MAX_NOTE_FILE_BYTES, budget.remaining))
    budget.charge(len(content))
    try:
        return finenotes._decode(finenotes._block(_text(content), label), budget)
    except zlib.error as error:
        raise ValueError(f"Unreadable FineNotes payload: {path.name}") from error


def _asset_refs(payload):
    """Include path fields on virtual pages and PDF tabs omitted by the worksheet view."""
    pending = [payload]
    while pending:
        record = pending.pop()
        if isinstance(record, dict):
            path = record.get("path")
            if isinstance(path, str):
                yield path.replace("\\", "/")
            pending.extend(record.values())
        elif isinstance(record, list):
            pending.extend(record)


def _capture(root, anchor, files, siblings):
    if len(siblings) == 1 and anchor.parent != root and anchor.name.endswith(NOTEBOOK):
        return finenotes.read_notebook(root, anchor.parent.relative_to(root))
    # The worksheet adapter takes a folder with one anchor. Give it a private view
    # of just this anchor and its sidecars, including for notebooks at the vault root.
    with tempfile.TemporaryDirectory(prefix="rl-filing-notebook-") as temp:
        folder = Path(temp).resolve() / "Notebook"
        folder.mkdir()
        budget = CaptureBudget()
        for path in files:
            target = (folder / ('Anchor' + NOTEBOOK) if path == anchor
                      else folder / path.relative_to(anchor.parent))
            target.parent.mkdir(parents=True, exist_ok=True)
            data, _ = read_stable(path, max_bytes=min(MAX_NOTE_FILE_BYTES, budget.remaining))
            budget.charge(len(data))
            target.write_bytes(data)
        return finenotes.read_notebook(folder.parent, folder.name)


def _unit_walk(folder):
    for path in sorted(folder.iterdir()):
        info = check_node(path)
        if info is None:
            continue
        if _protected(path.name) or _hidden(info):
            raise ValueError(f"Notebook unit contains a protected or hidden path: {path.name}")
        if stat.S_ISDIR(info.st_mode):
            yield path, True
            yield from _unit_walk(path)
        elif stat.S_ISREG(info.st_mode):
            yield path, False
        else:
            raise ValueError(f"Unsupported notebook path: {path.name}")


def _owned_paths(root, anchor, label):
    if not label:
        return [], []
    home = vault.within(root, (anchor.parent / "Pages" / label).relative_to(root))
    info = check_node(home)
    if not info:
        return [], []
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a notebook folder: {home.name}")
    folders, files = [home], []
    for path, directory in _unit_walk(home):
        (folders if directory else files).append(path)
    return sorted(folders), sorted(files)


def _unit(root, anchor):
    _check_temps(anchor.parent)
    stamp = _quiet(anchor)
    if not _notebook(anchor.name):
        return {anchor: stamp}, [], None, []
    budget = CaptureBudget()
    _, label = _payload(anchor, "goodobsidian", budget)
    siblings = [path for path in anchor.parent.iterdir() if _notebook(path.name)]
    for path in siblings:
        if path != anchor and label:
            _, other = _payload(vault.checked(path), "goodobsidian", budget)
            if other and _key(other) == _key(label):
                raise ValueError(f"Two notebooks own Pages/{label}")
    folders, sidecars = _owned_paths(root, anchor, label)
    for folder in folders:
        _check_temps(folder)
    if folders:
        _check_temps(folders[0].parent)
    stamps = {anchor: stamp} | {path: _quiet(path) for path in sidecars}
    view = _capture(root, anchor, stamps, siblings)
    warnings = [warning for warning in view["warnings"] if "outside the worksheet page view" not in warning]
    if view["awaiting_metadata"] or warnings:
        raise ValueError(warnings[0] if warnings else "FineNotes metadata is pending")
    if any(_stamp(path) != expected for path, expected in stamps.items()):
        raise ValueError("Notebook changed during capture")
    backgrounds = []
    for page in view["pages"]:
        for asset in snapshot._asset_paths(page):
            if not isinstance(asset, str) or not vault.within(root, asset).is_file():
                raise ValueError("FineNotes asset is missing")
        backdrop = page["backdrop"]
        if backdrop.get("kind") == "pdf":
            backgrounds.append(backdrop["path"].replace("\\", "/"))
    return stamps, folders, label, backgrounds


def _history(state):
    if state.is_dir():
        for path in sorted(state.glob("*.json"), reverse=True):
            if RECEIPT_ID.fullmatch(path.stem):
                yield json.loads(vault.read(path))


def _state(root, state_dir):
    base = vault.state_root(root, state_dir)
    return vault.checked(base / vault.digest(os.fsencode(os.path.normcase(root))))


def follow_vault(old, root, state_dir=DEFAULT_STATE):
    """Keep the journal of a vault that was renamed or moved. It is stored by vault path."""
    after = _state(root, state_dir)
    before = after.parent / vault.digest(os.fsencode(os.path.normcase(old)))
    if before != after and before.is_dir() and not after.exists():
        os.rename(before, after)


def _read_first_use(state):
    content = vault.read(state / "first-use.json")
    return None if content is None else json.loads(content)


def first_use(root, state_dir=DEFAULT_STATE):
    """The record that tells `inbox_place` which root files are old, or None before filing was used."""
    return _read_first_use(_state(vault.vault_root(root), state_dir))


def _unfinished(record):
    return record["phase"] in {"prepared", "undoing"}


def _written(history):
    """What filing itself wrote at each path, oldest first: time, content hash and file identity."""
    found = defaultdict(list)
    for record in history:
        for edit in record["edits"]:
            found[edit["to"]].append((record["id"], edit["after"], edit.get("identity")))
            if "reverted" in edit:
                relative, identity, at = edit["reverted"]
                found[relative].append((at, None, identity))
    for writes in found.values():
        writes.sort(key=lambda write: write[0])
    return found


def _since(written, record):
    """The writes to this filing's note, by itself or by a later filing that changed a link in it."""
    return [entry for entry in written.get(record["to"], ()) if entry[0] >= record["id"]]


# --- where a note belongs ----------------------------------------------------------------------

CODE = re.compile(r"([^\W\d_]+) ?(\d{2,}[^\W\d_]?)(?!\w)")
SEPARATOR = re.compile(r" [-–—] |:")


def _has(text, words):
    return bool(words) and re.search(rf"(?<!\w){re.escape(_key(words))}(?!\w)", _key(text)) is not None


def _has_code(text, letters, digits):
    """`QC101` in any case; with a space only as `MATH 120`, so that ordinary prose does not match."""
    found = re.finditer(rf"(?<!\w){re.escape(letters)}( ?){re.escape(digits)}(?![\w%])",
                        unicodedata.normalize("NFC", text), re.I)
    return any(not match[1] or match[0][:len(letters)].isupper() for match in found)


def _full_name(label, name):
    """The folder name set off before a separator, or alone. Elsewhere it may be ordinary words."""
    return _key(SEPARATOR.split(label, maxsplit=1)[0].strip()) == _key(name)


# Names that apps give to every new note, so a second one is not the first one coming back.
GENERIC = re.compile(r"(?:untitled|new note|new notebook|adsız|isimsiz|yeni not)(?:[ -]?\d+)?")


def _note_name(path):
    return path.name[:-len(NOTEBOOK)] if _notebook(path.name) else path.stem


def _title(path, text, properties):
    title = properties.get("title") or ""
    if not title:
        front = FRONT.match(text)
        # Only a heading that opens the note is its title. A planner has one section per course.
        heading = re.match(r"﻿?(?:[ \t]*\r?\n)* {0,3}#[ \t]+([^\r\n]+)",
                           _mask(text)[front.end() if front else 0:])
        title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip() if heading else ""
    return title or _note_name(path)


def _scope_folder(base, kind, path):
    folder = TYPED_FOLDERS.get(kind)
    if not folder:
        folder = "Notebooks" if _notebook(path.name) else "Sources" if path.suffix.casefold() in OFFICE else "Notes"
    return f"{base}/{folder}"


# --- filing ------------------------------------------------------------------------------------

class Filing:
    def __init__(self, root, state_dir, sources=()):
        self.root = vault.vault_root(root)
        self.state = _state(self.root, state_dir)
        self.scopes = {}
        self.codes = defaultdict(set)
        self.hints = defaultdict(set)  # words that only suggest a scope
        for source in sources:
            folder = Path(source["root"])
            kind = source["scope_kind"]
            if kind not in {"course", "project"} or not folder.is_relative_to(self.root):
                continue
            parts = folder.relative_to(self.root).parts
            if len(parts) != 2 or parts[0] != PROJECTS or _protected(parts[1]):
                continue
            try:
                if vault.checked(folder).is_dir():
                    self._scope(folder, kind, source["scope_id"])
            except (OSError, ValueError):
                continue
        self.domains = {_key(folder.name): self._rel(folder) for folder in self._children("02 Knowledge")
                        if folder.is_dir() and not _protected(folder.name)}

    def _scope(self, folder, kind, scope_id):
        base = self._rel(folder)
        self.scopes[base] = kind
        self.hints[base].update({scope_id, folder.name})
        if kind == "course":
            written = [folder.name]
            main = self._path(f"{base}/{folder.name}.md")
            if main.is_file():
                written.append(_properties(_text(read_stable(main, max_bytes=MAX_NOTE_FILE_BYTES)[0]))[1].get("code", ""))
            for code in filter(str.strip, written):
                self.hints[base].add(code.split()[0])
                if (match := CODE.match(code)) and match[1].isupper():
                    self.codes[base].add((match[1], match[2]))
        for note in self._children(f"{base}/Repositories"):
            if note.suffix.casefold() == ".md" and _candidate_file(note.name):
                try:
                    text = _text(read_stable(note, max_bytes=MAX_NOTE_FILE_BYTES)[0])
                except (OSError, ValueError):
                    continue
                front, properties = _properties(text)
                aliases = re.findall(r"[^\[\],'\"]+", properties.get("aliases", ""))
                if front and not aliases:
                    block = re.search(r"^aliases:[ \t]*\r?\n((?:[ \t]*-[^\r\n]*\r?\n)+)", front["rows"], re.M)
                    aliases = [_scalar(row.split("-", 1)[1].strip()) for row in block[1].splitlines()] if block else []
                self.hints[base].update({note.stem, _title(note, text, properties), *map(str.strip, aliases)})

    def _children(self, relative):
        try:
            folder = vault.within(self.root, relative)
            return sorted(path for path in folder.iterdir() if check_node(path)) if folder.is_dir() else []
        except (OSError, ValueError):
            return []

    def _classify(self, path, text, backgrounds):
        """Certain destinations with their evidence, whether a property contradicts them, and a summary."""
        front, properties = _properties(text)
        title = _title(path, text, properties)
        body = _mask(text)[front.end() if front else 0:]
        labels = (_note_name(path), title)
        matches, candidates, uncertain = defaultdict(set), set(), False
        kind = _key(properties.get("type", ""))
        for prop in ("course", "project"):
            if prop not in properties:
                continue
            link = re.fullmatch(r"\[\[([^\[\]#|]+)(?:\\?\|[^\[\]]*)?\]\]", properties[prop])
            target = _key(link[1].strip(" /\\").replace("\\", "/")).removesuffix(".md") if link else ""
            found = [base for base, scope in self.scopes.items() if scope == prop and target in
                     {_key(base), _key(PurePosixPath(base).name), _key(f"{base}/{PurePosixPath(base).name}")}]
            uncertain |= not found
            for base in found:
                matches[_scope_folder(base, kind, path)].add(f"{prop} property")
        for base, scope in self.scopes.items():
            folder = _scope_folder(base, kind, path)
            if any(_has_code(label, *code) for code in self.codes[base] for label in labels):
                matches[folder].add("course code in title or filename")
            if any(_full_name(label, PurePosixPath(base).name) for label in labels):
                matches[folder].add(f"{scope} folder name in title or filename")
            if scope == "course" and any(_key(link).startswith(_key(base) + "/") for link in backgrounds):
                matches[folder].add("PDF background in course folder")
            if any(_has(label, word) for word in self.hints[base] for label in (*labels, body)):
                candidates.add(folder)
        if path.suffix.casefold() == ".md" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                day = None
            if day and day >= date.today():
                raise ValueError("This daily note may still be in use. It is filed after its day")
            if day:
                matches["05 Daily"].add("date filename")
        if kind in {"decision", "paper"}:
            matches["04 Decisions" if kind == "decision" else "03 Sources/Papers"].add(f"type: {kind}")
        if kind == "concept":
            domain = self.domains.get(_key(properties.get("domain", "")))
            if domain:
                matches[domain].add("concept domain")
            else:
                uncertain = True
        item = {"title": title[:200], "excerpt": " ".join(body.split())[:200],
                "candidates": sorted(candidates | matches.keys())[:5]}
        return matches, uncertain, item

    # --- state ---------------------------------------------------------------------------------

    def _lock(self, dry_run):
        if dry_run:
            return nullcontext()
        self.state.mkdir(parents=True, exist_ok=True)
        return vault.lock(self.state / ".lock")

    def _path(self, relative):
        return vault.within(self.root, relative)

    def _rel(self, path):
        return path.relative_to(self.root).as_posix()

    def _first_use(self, dry_run):
        """When filing was first used here, and which files and notebook folders were at the vault root by then."""
        first = _read_first_use(self.state)
        if first is None and not dry_run:
            notebooks = (path for path in self.root.glob("*/*" + NOTEBOOK) if inbox_place(self.root, self._rel(path)))
            present = [(path.name, _identity(os.stat(path, follow_symlinks=False)))
                       for path in (*self.root.iterdir(), *self.root.glob(f"{PROJECTS}/*"), *notebooks)
                       if path.is_file() and not path.is_symlink()]
            first = {"at": time.time_ns(), "names": [_key(name) for name, _ in present],
                     "identities": [identity for _, identity in present]}
            vault.write(self.state / "first-use.json", vault.json_bytes(first), None)
        return first

    def _inbox(self, relative, first):
        """An inbox place; before the first use nothing at the vault root counts."""
        named = _key(relative.split("/")[0]) in INBOXES
        return (named or first is not None) and inbox_place(self.root, relative, first)

    def _save(self, record, *, new=False):
        path = self.state / f"{record['id']}.json"
        expected = None if new else _hash(path)
        vault.write(path, vault.json_bytes(record), expected)

    def _backup(self, content):
        checksum = vault.digest(content)
        path = self.state / "backups" / checksum
        old = vault.read(path)
        if old is None:
            vault.write(path, content, None)
        elif old != content:
            raise ValueError("Filing backup failed verification")
        return checksum

    def _read_backup(self, checksum):
        content = vault.read(self.state / "backups" / checksum)
        if content is None or vault.digest(content) != checksum:
            raise ValueError("Filing backup is missing or does not match the journal")
        return content

    def _record(self, receipt):
        if not RECEIPT_ID.fullmatch(receipt):
            raise ValueError("Invalid filing ID")
        content = vault.read(self.state / f"{receipt}.json")
        if content is None:
            raise ValueError(f"Unknown filing ID: {receipt}")
        return json.loads(content)

    # --- checks --------------------------------------------------------------------------------

    def _returned(self, relative, history):
        """Whether this inbox file is a filed note that came back. Receipts are only read."""
        path = self._path(relative)
        identity = _identity(check_node(path))
        checksum, written = None, _written(history)
        for record in history:
            if record["phase"] in {"prepared", "cancelled"} or record.get("cancel"):
                continue  # never filed
            anchor = record["files"][0]
            versions = [version for *_, version in _since(written, record) if version]
            own = anchor.get("restored_identity") or (versions or [anchor["identity"]])[-1]
            same_file = identity is not None and identity == own
            same_place = _key(record["from"]) == _key(relative) and not GENERIC.fullmatch(_key(_note_name(path)))
            if same_file or same_place:
                filed = check_node(self.root / record["to"])
                if same_file and _identity(filed) != own or same_place and filed is None:
                    return True
            if checksum is None:
                content, _ = read_stable(path)
                text = content.decode("utf-8-sig", "replace")
                front = FRONT.match(text)
                long = len(text[front.end() if front else 0:].strip()) > LONG_TEXT
                checksum = vault.digest(content) if long else ""
            after = [edit["after"] for edit in record["edits"] if edit["from"] == record["from"]]
            if checksum and checksum in [anchor["before"], *after]:
                return True
        return False

    def _held(self, snap, relative):
        """Why a file may be moved only when the user asks for it."""
        suffix = _suffix(relative)
        if suffix in {".tex", ".html"}:
            return "LaTeX and HTML files depend on the files beside them"
        if suffix in OFFICE:
            name = posixpath.basename(relative)
            users = snap.mentioning([name], LINKING | {".tex", ".html", ".txt"})
            users += snap.mentioning([posixpath.splitext(name)[0]], {".tex"})
            if others := sorted(set(users) - {relative}):
                return f"Other files refer to it: {', '.join(others[:3])}"
        return None

    def _check_asset(self, snap, relatives):
        assets, unreadable = snap.assets()
        if any(_key(relative) in assets for relative in relatives):
            raise ValueError("A FineNotes notebook refers to this file by path")
        if unreadable and any(_suffix(relative) not in {".md", ".txt", ".tex"} for relative in relatives):
            raise ValueError("An unreadable FineNotes notebook may refer to this file by path")

    def _destination(self, relative):
        allowed = GLOBAL_FOLDERS | set(self.domains.values())
        for base, kind in self.scopes.items():
            suffixes = SCOPED_FOLDERS | (PROJECT_FOLDERS if kind == "project" else set())
            allowed.update(f"{base}/{suffix}" for suffix in suffixes)
        if relative not in allowed:
            raise ValueError(f"Expected a canonical filing folder: {relative}")
        dest = self._path(relative)
        for folder in (dest, *dest.parents):
            if folder == self.root:
                break
            if _protected(folder.name) or _hidden(check_node(folder)):
                raise ValueError(f"Protected filing folder: {relative}")
        if dest.exists() and not dest.is_dir():
            raise ValueError(f"Expected a filing folder: {relative}")
        return dest

    def _additions(self, destination, properties):
        kind = {"Lectures": "lecture", "Topics": "topic", "Sources": "source", "Papers": "paper",
                "Books": "source", "Documentation": "source", "Handouts": "source", "04 Decisions": "decision",
                "05 Daily": "daily"}.get(destination.name, "concept" if destination.parent.name == "02 Knowledge" else "note")
        additions = [("type", kind)]
        for base, scope in self.scopes.items():
            if destination.is_relative_to(self._path(base)) and not ({"course", "project"} & properties.keys()):
                additions.append((scope, json.dumps(f"[[{PurePosixPath(base).name}]]", ensure_ascii=False)))
                break
        return additions

    def _edits(self, snap, moves, source, target):
        """The link and property changes of a move, and the links that would stop working."""
        affected = set(snap.mentioning(_stem(old) for old in moves)) | {source}
        changes, added, broken = {}, None, []
        for relative in sorted(affected):
            ext = _suffix(relative)
            parts = relative.split("/")
            if ext not in LINKING or _transient(parts[-1]) or "pages" in map(_key, parts[:-1]):
                continue
            content, _ = read_stable(self._path(relative))
            try:
                text = _text(content)
            except UnicodeError:
                if relative == source:
                    raise ValueError("The note is not UTF-8") from None
                continue
            canvas = ext == ".canvas"
            rewritten = text if any(map(_protected, parts)) else _rewrite(text, moves, canvas)
            if _notebook(relative) and rewritten != text:
                raise ValueError(f"The move would change a link inside FineNotes notebook {parts[-1]}")
            for old, new in zip(_targets(text, canvas), _targets(rewritten, canvas)):
                meant = snap.resolve(old, relative)
                if meant and snap.resolve(new, moves.get(relative, relative), moves) != {moves.get(m, m) for m in meant}:
                    broken.append(f"{relative}: {old}")
            if relative == source and ext == ".md" and not _notebook(relative):
                rewritten, added = _add_properties(rewritten, self._additions(target.parent, _properties(text)[1]))
            if rewritten != text:
                changes[relative] = content, _encode(rewritten, content)
        return changes, added, broken

    # --- a move --------------------------------------------------------------------------------

    def _plan(self, snap, source, destination, name, reason, unit):
        anchor = self._path(source)
        folder = self._destination(destination)
        parent = anchor.parent
        # A notebook's own folder moves with it. A shared or canonical folder never does.
        keep_folder = (parent != self.root and parent.name != PROJECTS and _standalone(anchor)
                       and (inbox_place(self.root, source) or parent.parent.name == "Notebooks"))
        if keep_folder:
            folder = self._path(f"{destination}/{parent.name}")
            if check_node(folder) is not None:
                raise ValueError(f"Destination notebook folder already exists: {self._rel(folder)}")
        destination = self._rel(folder)
        suffix = NOTEBOOK if _notebook(source) else anchor.suffix
        name = name or anchor.name
        if not name.casefold().endswith(suffix.casefold()):
            name += suffix
        if "/" in name or "\\" in name or not _candidate_file(name):
            raise ValueError("--name must be a safe filename with the original extension")
        target = self._path(f"{destination}/{name}")
        if target == anchor or check_node(target) is not None:
            raise ValueError(f"Destination already exists: {self._rel(target)}")
        # A move or rename must not make a short link mean two files.
        stem = _stem(name)
        if other := sorted(path for path in snap.names.get(stem, ()) if _stem(path) == stem and path != source):
            raise ValueError(f"Another file has the same name ({other[0]}), so a short link would be ambiguous. "
                             "Rename one of them, or move with a different --name.")
        stamps, folders, label, _ = unit
        moves = {source: self._rel(target)}
        relocated = folder != parent
        self._check_asset(snap, [source, *(self._rel(path) for path in stamps if relocated)])
        old_dirs = [self._rel(path) for path in folders] if relocated else []
        new_dirs = [self._rel(folder / path.relative_to(parent)) for path in folders] if relocated else []
        if keep_folder:
            pages = (parent / "Pages").is_dir()
            old_dirs = [self._rel(parent), *([self._rel(parent / "Pages")] if pages else []), *old_dirs]
            if pages:
                new_dirs.insert(0, self._rel(folder / "Pages"))
        if relocated and label:
            if check_node(self._path(f"{destination}/Pages/{label}")) is not None:
                raise ValueError(f"Destination already contains Pages/{label}")
            if folder.is_dir():
                budget = CaptureBudget()
                for path in folder.iterdir():
                    if _notebook(path.name) and _payload(vault.checked(path), "goodobsidian", budget)[1] == label:
                        raise ValueError(f"Destination already has a notebook for Pages/{label}")
        for path in stamps:
            if path != anchor and relocated:
                moves[self._rel(path)] = self._rel(folder / path.relative_to(parent))
        edits, added, broken = self._edits(snap, moves, source, target)
        record = {"id": f"{time.time_ns()}-{uuid.uuid4().hex}", "from": source, "to": self._rel(target),
                  "because": reason, "phase": "prepared", "label": label, "old_dirs": old_dirs,
                  "new_dirs": new_dirs, "created_dirs": {}, "files": [], "edits": [], "added": added}
        for old, new in moves.items():
            self._path(new)  # Validate all sidecar targets before journaling.
            record["files"].append({"from": old, "to": new, **_info(self._path(old))})
        return record, edits, broken

    def _mkdir(self, relative, record):
        for made in make_dirs(self.root, relative):
            record["created_dirs"][self._rel(made)] = _identity(check_node(made))
        self._save(record)

    def _remove_empty(self, relatives):
        for relative in relatives:
            folder = self._path(relative)
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()

    def _apply(self, record, edits, unit):
        for relative, (before, after) in edits.items():
            updated = record["to"] if relative == record["from"] else relative
            record["edits"].append({"from": relative, "to": updated,
                                    "before": self._backup(before), "after": vault.digest(after)})
        self._save(record, new=True)
        self._mkdir(posixpath.dirname(record["to"]), record)
        for relative in record["new_dirs"]:
            self._mkdir(relative, record)
        if _unit(self.root, self._path(record["from"])) != unit:
            raise ValueError("The source unit changed during filing")
        for entry in record["files"]:
            old, new = self._path(entry["from"]), self._path(entry["to"])
            _check_temps(old.parent)
            if _quiet(old) != unit[0][old]:
                raise ValueError(f"File changed before move: {old.name}")
            _transfer(old, new, entry["before"])
        for edit in record["edits"]:
            path = self._path(edit["to"])
            _replace_edit(path, edits[edit["from"]][1], edit["before"], record["id"])
            edit["identity"] = _identity(check_node(path))
        self._remove_empty(reversed(record["old_dirs"]))
        record["phase"] = "filed"
        self._save(record)

    def _run(self, snap, record, edits, unit):
        """Apply a planned move. After a failure, put everything back at once."""
        try:
            self._apply(record, edits, unit)
        except (OSError, ValueError, zlib.error) as error:
            if not (self.state / f"{record['id']}.json").exists():
                raise
            try:
                restored = self._undo(self._record(record["id"]))["status"] == "cancelled"
            except (OSError, ValueError, zlib.error):
                restored = False
            outcome = "Nothing was changed" if restored else f"Recovery: {COMMAND} undo {record['id']}"
            raise ValueError(f"{error}. {outcome}") from error
        snap.moved({entry["from"]: entry["to"] for entry in record["files"]}, [edit["to"] for edit in record["edits"]])

    # --- commands ------------------------------------------------------------------------------

    def auto(self, *, dry_run=False, tablet_synced=False, offset=0, kept=()):
        deadline = time.monotonic() + TIME_LIMIT
        filed, undecided, waiting, ready, recovered = [], [], [], [], []
        remaining, busy = 0, set()
        if offset < 0:
            raise ValueError("Expected --offset of 0 or more")
        with self._lock(dry_run):
            first = self._first_use(dry_run)
            for record in list(filter(_unfinished, _history(self.state))):
                command = f"{COMMAND} undo {record['id']}"
                try:
                    if dry_run or (_notebook(record["from"]) and not tablet_synced):
                        raise ValueError(f"An earlier filing is unfinished. Run: {command}")
                    status = self._undo(record)["status"]
                    if status == "refused":
                        raise ValueError(f"An earlier filing cannot be settled yet. Run: {command}")
                    recovered.append(f"{status}: {record['from']} -> {record['to']} [{record['id']}]")
                except (OSError, ValueError, zlib.error) as error:
                    waiting.append({"path": record["from"], "reason": str(error)[:400]})
                    busy.update(entry[key] for entry in record["files"] for key in ("from", "to"))
            snap = Snapshot(self.root)
            history = list(_history(self.state))
            for relative in sorted(snap.files.values()):
                if (not _candidate_file(relative) or _suffix(relative) in IMAGES or relative in busy
                        or relative in kept or not self._inbox(relative, first)):
                    continue
                if time.monotonic() >= deadline or len(filed) >= MAX_FILED:
                    remaining += 1
                    continue
                try:
                    path = self._path(relative)
                    returned = self._returned(relative, history)
                    unit = None if returned else _unit(self.root, path)
                    text = (_text(read_stable(path, max_bytes=MAX_NOTE_FILE_BYTES)[0])
                            if _suffix(relative) in {".md", ".txt", ".tex", ".html"} else "")
                    matches, uncertain, item = self._classify(path, text, unit[3] if unit else ())
                    if returned:
                        undecided.append({"path": relative, **item, "returned": True})
                        continue
                    if held := self._held(snap, relative):
                        raise ValueError(f"{held}. Move it only if the user asks (--asked)")
                    if len(matches) != 1 or uncertain:
                        self._check_asset(snap, [relative])
                        undecided.append({"path": relative, **item})
                        continue
                    destination, evidence = next(iter(matches.items()))
                    record, edits, broken = self._plan(snap, relative, destination, None,
                                                       ", ".join(sorted(evidence)), unit)
                    if broken:
                        raise ValueError(f"Moving it to {destination} would break these links: {'; '.join(broken[:3])}")
                    if _notebook(relative) and not tablet_synced:
                        ready.append(f"{relative} -> {record['to']}")
                        continue
                    if not dry_run:
                        self._run(snap, record, edits, unit)
                    filed.append(f"{relative} -> {record['to']}" + ("" if dry_run else f" [{record['id']}]"))
                except (OSError, ValueError, zlib.error) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
        result = {"dry_run": dry_run, "filed": filed}
        for key, values in (("undecided", undecided), ("waiting", waiting)):
            result[key] = values[offset:offset + PAGE]
            if len(values) > len(result[key]):
                result[f"{key}_total"] = len(values)
        for key, value in (("ready_notebooks", ready), ("recovered", recovered), ("remaining", remaining)):
            if value:
                result[key] = value
        return result

    def move(self, source, destination, *, reason, name=None, asked=False, tablet_synced=False, dry_run=False):
        source, destination = _relative(self.root, source), _relative(self.root, destination)
        if not _candidate_file(source):
            raise ValueError(f"Protected or unsupported source: {source}")
        if not reason.strip():
            raise ValueError("Provide a filing reason")
        if _notebook(source) and not (tablet_synced or dry_run):
            raise ValueError("Moving a notebook needs --tablet-synced: first the user confirms that the tablet shows "
                             "everything as synced and that they are not writing in it")
        with self._lock(dry_run):
            first = self._first_use(dry_run)
            snap = Snapshot(self.root)
            if source not in snap.files.values():
                raise ValueError(f"No eligible source file: {source}")
            history = list(_history(self.state))
            for record in filter(_unfinished, history):
                if any(source in (entry["from"], entry["to"]) for entry in record["files"]):
                    raise ValueError(f"An earlier filing is unfinished. Run: {COMMAND} undo {record['id']}")
            if not asked:
                if not self._inbox(source, first):
                    raise ValueError("Outside the filing inboxes, use --asked only at the user's request")
                if self._returned(source, history):
                    raise ValueError("This note was filed before and came back. Use --asked only at the user's request")
                if held := self._held(snap, source):
                    raise ValueError(f"{held}. Use --asked only at the user's request")
            unit = _unit(self.root, self._path(source))
            record, edits, broken = self._plan(snap, source, destination, name, reason.strip()[:200], unit)
            if broken and not asked:
                raise ValueError(f"The move would break these links: {'; '.join(broken[:5])}. "
                                 "Use --asked only if the user accepts that")
            if not dry_run:
                self._run(snap, record, edits, unit)
        result = {"id": None if dry_run else record["id"], "from": source, "to": record["to"],
                  "because": record["because"], "dry_run": dry_run}
        if broken:
            result["broken_links"] = broken[:10]
        return result

    def list(self, limit=PAGE, offset=0):
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("Expected --limit from 1 to 50 and --offset of 0 or more")
        records = list(_history(self.state))
        moves = [{"id": record["id"], "from": record["from"], "to": record["to"], "status": record["phase"]}
                 for record in records[offset:offset + limit]]
        return {"moves": moves, "total": len(records)}

    # --- undo and recovery ---------------------------------------------------------------------

    def _include_new_sidecars(self, record):
        """Pages that the tablet added to the filed notebook move back with it."""
        old_anchor, new_anchor = self._path(record["from"]), self._path(record["to"])
        if old_anchor.parent == new_anchor.parent or not record["label"]:
            return
        known = {entry["to"] for entry in record["files"]}
        for path in _owned_paths(self.root, new_anchor, record["label"])[1]:
            if self._rel(path) not in known:
                old = old_anchor.parent / path.relative_to(new_anchor.parent)
                record["files"].append({"from": self._rel(old), "to": self._rel(path), **_info(path)})

    def _ours(self, record, entry, path):
        if record["label"]:
            if entry is not record["files"][0]:
                return True  # a page in the notebook's own Pages folder
            try:
                return _payload(path, "goodobsidian", CaptureBudget())[1] == record["label"]
            except (OSError, ValueError, zlib.error):
                return False
        writes = _since(_written(_history(self.state)), record) if entry is record["files"][0] else []
        if _hash(path) in {entry["before"], *(checksum for _, checksum, _ in writes)}:
            return True
        identity = _identity(check_node(path))
        versions = [version for *_, version in writes if version]
        return identity is not None and identity == (versions or [entry["identity"]])[-1]  # a freed number is reused

    def _obstacles(self, record):
        """Why this filing cannot be put back as a whole."""
        problems = []
        for index, entry in enumerate(record["files"]):
            try:
                old, new = self._path(entry["from"]), self._path(entry["to"])
                source, destination = check_node(old), check_node(new)
                if any((info := check_node(folder)) and not stat.S_ISDIR(info.st_mode)
                       for folder in old.parents if folder.is_relative_to(self.root)):
                    raise ValueError("A file now stands where its folder was")
                if source and destination:
                    if not os.path.samestat(source, destination):
                        raise ValueError("The old place contains another file")
                elif destination:
                    if not self._ours(record, entry, new):
                        raise ValueError("The filed path contains a different file")
                elif source:
                    if record["phase"] == "filed" and not self._ours(record, entry, old):
                        raise ValueError("The filed file is gone and the old place contains another file")
                elif index == 0:
                    raise ValueError("The filed file was renamed, moved or deleted")
            except (OSError, ValueError) as error:
                problems.append({"path": entry["to"], "reason": str(error)[:400]})
        return problems

    def _move_back(self, entry):
        old, new = self._path(entry["from"]), self._path(entry["to"])
        source, destination = check_node(old), check_node(new)
        if destination is None:
            return
        if source:
            if not os.path.samestat(source, destination):
                raise ValueError("The old place contains another file")
            _unlink(new, _hash(new))
            return
        if old.parent != self.root:
            make_dirs(self.root, self._rel(old.parent))
        _transfer(new, old, _hash(new))

    def _locate(self, record, relative, history):
        """Where a note edited by this filing is now, if another filing or undo moved it since."""
        for other in history:
            for entry in other["files"]:
                if other["id"] > record["id"] and other["phase"] == "filed" and entry["from"] == relative:
                    return self._locate(other, entry["to"], history)
                if other["phase"] == "undone" and entry["to"] == relative and not (self.root / relative).exists():
                    return entry["from"]
        return relative

    def _revert(self, record):
        """Undo the link and property changes, keeping whatever the user wrote since."""
        kept = []
        reverse = {entry["to"]: entry["from"] for entry in record["files"]}
        own = {entry["from"] for entry in record["files"]}
        history = list(_history(self.state))
        for edit in record["edits"]:
            moved = edit["from"] in own
            relative = edit["from"] if moved else self._locate(record, edit["from"], history)
            _clean_edit(self._path(edit["to"] if moved else relative), record["id"])
            path = self._path(relative)
            current = _hash(path)
            if current is None or current == edit["before"]:
                continue
            if current == edit["after"]:
                _replace_edit(path, self._read_backup(edit["before"]), current, record["id"])
                edit["reverted"] = [relative, _identity(check_node(path)), str(time.time_ns())]
                continue
            content, _ = read_stable(path)
            try:
                text = _text(content)
            except UnicodeError:
                continue
            if edit["from"] == record["from"]:
                text = _drop_properties(text, record["added"])
            restored = _encode(_rewrite(text, reverse, _suffix(relative) == ".canvas"), content)
            if restored != content:
                _replace_edit(path, restored, vault.digest(content), record["id"])
                edit["reverted"] = [relative, _identity(check_node(path)), str(time.time_ns())]
            kept.append(relative)
        return kept

    def _undo(self, record):
        """All or nothing: nothing is touched unless every file of the filing can go back."""
        result = {"id": record["id"], "status": record["phase"]}
        if record["phase"] in {"undone", "cancelled"}:
            return result
        self._include_new_sidecars(record)
        cancel = record.get("cancel", record["phase"] == "prepared")  # an unfinished move was never filed
        final = "cancelled" if cancel else "undone"
        if problems := self._obstacles(record):
            result["waiting"] = problems[:PAGE]
            if _unfinished(record) and not any((self.root / entry["to"]).exists() for entry in record["files"]):
                record["phase"] = result["status"] = final  # nothing of this filing is left to bring back
                self._save(record)
            else:
                result["status"] = "refused"
            return result
        record.update(phase="undoing", cancel=cancel)
        self._save(record)
        for relative in record["old_dirs"]:
            make_dirs(self.root, relative)
        for entry in reversed(record["files"]):
            self._move_back(entry)
        if kept := self._revert(record):
            result["kept_edits"] = kept[:PAGE]
        for relative, identity in sorted(record["created_dirs"].items(), reverse=True):
            if _identity(check_node(self._path(relative))) == identity:
                self._remove_empty([relative])
        anchor = self._path(record["from"])
        if anchor.is_file():
            record["files"][0]["restored_identity"] = _identity(check_node(anchor))
        record["phase"] = result["status"] = final
        self._save(record)
        return result

    def undo(self, receipt):
        with self._lock(False):
            return self._undo(self._record(receipt))


# --- what sync reports -------------------------------------------------------------------------

def late_edits(root, state_dir=DEFAULT_STATE):
    """Page files of a filed notebook that appeared again at its old place."""
    root = vault.vault_root(root)
    found = {}
    for record in _history(_state(root, state_dir)):
        old, new = PurePosixPath(record["from"]), PurePosixPath(record["to"])
        if record["phase"] != "filed" or not record["label"] or old.parent == new.parent:
            continue
        pages = PurePosixPath("Pages") / record["label"]
        if not ((root / new).exists() or (root / new.parent / pages).is_dir()):
            continue  # the notebook was moved back, so these are not second copies
        try:
            home = vault.within(root, (old.parent / pages).as_posix())
        except ValueError:
            continue
        if files := sorted(path.relative_to(root).as_posix() for path in home.rglob("*")
                           if path.is_file() and not _transient(path.name)):
            found[record["id"]] = files
    return found


def unfinished(root, state_dir=DEFAULT_STATE):
    """Interrupted moves and undos as ID to source. Empty while a filing run holds the lock."""
    state = _state(vault.vault_root(root), state_dir)
    found = {record["id"]: record["from"] for record in filter(_unfinished, _history(state))}
    if found:
        try:
            with vault.lock(state / ".lock"):
                pass
        except ValueError:
            return {}
    return found


def sync_items(root, state_dir):
    """The filing items of a sync report: kind, subject, members, detail and action."""
    items = []
    if found := unfinished(root, state_dir):
        members = [f"{COMMAND} undo {receipt} ({source})" for receipt, source in found.items()]
        items.append(("unfinished_filing", "vault", members, "A filing move or undo was interrupted.",
                      f"Run the command shown for each entry: `{COMMAND} undo ID`."))
    if late := late_edits(root, state_dir):
        members = [f"{receipt}: {relative}" for receipt, files in late.items() for relative in files]
        items.append(("late_edits", "vault", members,
                      "Pages of a filed notebook appeared at its old place again. Both copies exist and nothing "
                      "was changed.", "Tell the user, who decides which copy to keep. Or accept."))
    return items


def _relative(root, value):
    path = Path(value)
    relative = path.relative_to(root).as_posix() if path.is_absolute() else os.fspath(value).replace("\\", "/")
    vault.within(root, relative)
    return relative


def dispatch(args):
    from runtime.kag import store, sync

    chosen = vault.vault_root(args.vault) if args.vault is not None else None
    if chosen is not None and not (chosen / ".obsidian").is_dir():
        raise ValueError(f"Not an Obsidian vault: {chosen}")
    with store.connect(args.kag_db) as db:
        sources = store._sources(db)
        root, lost, renamed = sync._vault(sources, chosen, sync._settings(db))
        kept = sync.kept_notes(db)
    if lost:
        raise ValueError(f"The vault is not where it was: {lost}. Run `python scripts/workspace.py sync` first.")
    if root is None:
        raise ValueError("No Obsidian vault found. Use --vault or run sync with --vault once.")
    if renamed and not getattr(args, "dry_run", False):
        follow_vault(renamed, root, args.state_dir)
    filing = Filing(root, args.state_dir, sources)
    if args.action == "auto":
        return filing.auto(dry_run=args.dry_run, tablet_synced=args.tablet_synced, offset=args.offset,
                           kept=kept)
    if args.action == "move":
        return filing.move(args.source, args.dest_folder, reason=args.reason, name=args.name,
                           asked=args.asked, tablet_synced=args.tablet_synced, dry_run=args.dry_run)
    if args.action == "list":
        return filing.list(args.limit, args.offset)
    return filing.undo(args.id)
