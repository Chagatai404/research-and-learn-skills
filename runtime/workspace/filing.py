"""File user material in the vault with a write-ahead, per-vault undo journal."""

import fnmatch
import hashlib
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
from contextlib import nullcontext
from datetime import date
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

from runtime.contracts import GENERATED_ROOT, STATE_DIR_NAME
from runtime.documents import finenotes, snapshot
from runtime.documents._limits import CaptureBudget, MAX_NOTE_FILE_BYTES
from runtime.documents._paths import _at, _parent, _same_path, check_node, make_dirs, read_stable
from runtime.kag import paths as kag_paths

from . import vault
from .receipts import RECEIPT_ID

DEFAULT_STATE = Path(os.getenv("RESEARCH_LEARN_FILING_STATE") or Path.home() / STATE_DIR_NAME / "filing")
PROJECTS = "01 Projects"
INBOXES = {"00 inbox", "finenotes inbox"}
NOTEBOOK = ".notebook.md"
HOLD_SECONDS = 30 * 60
SHOWN = 5
OFFICE = {".pdf", ".doc", ".docx", ".odt", ".rtf", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods"}
STUDY = OFFICE | {".md", ".tex", ".html", ".txt"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".heic", ".avif", ".tiff"}
PROTECTED = {"90 templates", "99 archive", "99 attachments", "templates", "archive", "attachments",
             GENERATED_ROOT.casefold()} | kag_paths.HARD_DIRS
TRANSIENT = (".syncthing.*", "~syncthing~*", "*.sync-conflict-*")
GLOBAL_FOLDERS = {"03 Sources/Papers", "03 Sources/Books", "03 Sources/Documentation", "04 Decisions", "05 Daily"}
SCOPED_FOLDERS = {"Lectures", "Topics", "Handouts", "Sources", "Notebooks", "Notes"}
PROJECT_FOLDERS = {"Questions", "Experiments", "Repositories", "Sources/Papers"}
TYPED_FOLDERS = {"lecture": "Lectures", "topic": "Topics", "source": "Sources"}
FRONT = re.compile(r"\A---[ \t]*\r?\n(?P<rows>.*?)^(?P<close>---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.M | re.S)
ROW = re.compile(r'''^(?P<indent> *)(?P<key>[^\s:'"#][^:\r\n]*|"[^"\r\n]+"|'[^'\r\n]+'):[ \t]*(?P<value>[^\r\n]*)''', re.M)
SCALAR = re.compile(r'''("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\r\n]*?)(?:[ \t]+#.*)?\s*$''')
LIST_ITEM = re.compile(r'''"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s,\[\]'\"][^,\[\]]*''')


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


def _standalone(anchor):
    if not _notebook(anchor.name):
        return False
    if _key(anchor.parent.name) in INBOXES:
        return False
    for path in anchor.parent.iterdir():
        if path != anchor:
            if path.name != "Pages" or not vault.checked(path).is_dir():
                return False
    return True


def inbox_place(root, relative):
    """Whether a vault-relative file is in one of the user's filing inboxes."""
    parts = PurePosixPath(relative).parts
    if not parts or any(_protected(part) for part in parts) or "pages" in map(_key, parts[:-1]):
        return False
    top = _key(parts[0])
    if len(parts) == 1:
        return top != "home.md"
    if top in INBOXES or (len(parts) == 2 and top == PROJECTS.casefold()):
        return True
    canonical = {PROJECTS.casefold(), "02 knowledge", "03 sources", "04 decisions", "05 daily"}
    if len(parts) == 2 and top not in canonical and _notebook(parts[-1]):
        try:
            return _standalone(vault.within(Path(root), relative))
        except (OSError, ValueError):
            return False
    return False


def _relative(root, value):
    path = Path(value)
    relative = path.relative_to(root).as_posix() if path.is_absolute() else os.fspath(value).replace("\\", "/")
    vault.within(root, relative)
    return relative


def _identity(info):
    return [info.st_dev, info.st_ino] if info and info.st_ino else None


def _stamp(path):
    info = check_node(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path.name}")
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _hash(path):
    if check_node(path) is None:
        return None
    before = _stamp(path)
    with path.open("rb") as handle:
        if _identity(os.fstat(handle.fileno())) != before[0]:
            raise ValueError(f"File identity changed: {path.name}")
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    if before != _stamp(path):
        raise ValueError(f"File changed during read: {path.name}")
    return checksum


def _info(path):
    before = _stamp(path)
    result = {"before": _hash(path), "identity": before[0]}
    if before != _stamp(path):
        raise ValueError(f"File changed during read: {path.name}")
    return result


def _text(content):
    return content.decode("utf-8-sig")


def _encode(text, before):
    return (b"\xef\xbb\xbf" if before.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")


def _scalar(written):
    match = SCALAR.fullmatch(written)
    value = match[1].strip() if match else ""
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _properties(text):
    front = FRONT.match(text)
    result = {}
    rows = list(ROW.finditer(front["rows"])) if front else []
    indent = min((row["indent"] for row in rows), default="")
    for row in rows:
        if row["indent"] != indent:
            continue
        key = row["key"].strip().strip("'\"")
        result[key] = _scalar(row["value"]) if key not in result else ""
    return front, result


def _aliases(front, properties):
    if not front or "aliases" not in properties:
        return set()
    value = properties["aliases"]
    if value.startswith("[") and value.endswith("]"):
        return {alias for item in LIST_ITEM.finditer(value[1:-1]) if (alias := _scalar(item[0]))}
    if value:
        return {value}
    rows = front["rows"]
    for row in ROW.finditer(rows):
        if row["key"].strip().strip("'\"") == "aliases":
            aliases = set()
            for line in rows[row.end():].splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                item = re.match(r"( *)-[ \t]+(.+)", line)
                if not item or len(item[1]) < len(row["indent"]):
                    break
                if alias := _scalar(item[2]):
                    aliases.add(alias)
            return aliases
    return set()


def _add_properties(text, additions):
    front, existing = _properties(text)
    additions = [(key, value) for key, value in additions if key not in existing]
    if not additions:
        return text
    if not front and re.match(r"\A---[ \t]*\r?\n", text):
        raise ValueError("Unclosed frontmatter")
    if front and re.search(r"^(?!\s*#)\s*[\[{]", front["rows"], re.M):
        raise ValueError("Filing needs block-style YAML properties to add missing properties")
    newline = "\r\n" if "\r\n" in text else "\n"
    indent = min((row["indent"] for row in ROW.finditer(front["rows"])), default="") if front else ""
    rows = "".join(f"{indent}{key}: {value}{newline}" for key, value in additions)
    if front:
        end = front.start("close")
        return text[:end] + rows + text[end:]
    return f"---{newline}{rows}---{newline}{text}"


def _note_name(path):
    return path.name[:-len(NOTEBOOK)] if _notebook(path.name) else path.stem


def _title(path, text, properties):
    title = properties.get("title") or ""
    front = FRONT.match(text)
    if not title:
        heading = re.search(r"^ {0,3}#[ \t]+([^\r\n]+)", _code_mask(text[front.end():] if front else text), re.M)
        title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip() if heading else ""
    return title or _note_name(path)


def _walk(root, *, strict=False):
    """Walk without following reparse points. Sidecars are visible to link resolution."""
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            vault.checked(folder)
        except ValueError:
            if strict:
                raise
            continue
        for path in sorted(folder.iterdir(), reverse=True):
            if _protected(path.name) and not strict:
                continue
            try:
                info = check_node(path)
            except ValueError:
                if strict:
                    raise
                continue
            if info is None:
                continue
            if _hidden(info):
                if strict:
                    raise ValueError(f"Notebook unit contains a hidden path: {path.name}")
                continue
            if stat.S_ISDIR(info.st_mode):
                yield path, True
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                yield path, False
            elif strict:
                raise ValueError(f"Unsupported notebook path: {path.name}")


def _candidate_file(relative):
    parts = PurePosixPath(relative).parts
    name = parts[-1]
    return (not any(_protected(part) for part in parts) and "pages" not in map(_key, parts[:-1])
            and not _transient(name) and PurePosixPath(name).suffix.casefold() in STUDY | IMAGES
            and not any(fnmatch.fnmatchcase(_key(name), pattern) for pattern in kag_paths.HARD_FILES))


def _same_word(text, token):
    def word(char):
        return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")

    text, token = _key(text), _key(token)
    return any((start == 0 or not word(text[start - 1])) and (end == len(text) or not word(text[end]))
               for start, end in (match.span() for match in re.finditer(re.escape(token), text)))


def _scope_folder(base, kind, path):
    folder = TYPED_FOLDERS.get(kind)
    if not folder:
        folder = "Notebooks" if _notebook(path.name) else "Sources" if path.suffix.casefold() in OFFICE else "Notes"
    return f"{base}/{folder}"


def _signals(scopes, codes, repositories, domains, path, title, properties, body, backgrounds):
    matches, candidates = defaultdict(set), set()
    uncertain = False
    kind = _key(properties.get("type", ""))
    for prop in ("course", "project"):
        if prop not in properties:
            continue
        link = re.fullmatch(r"\[\[([^\[\]#|]+)(?:\\?\|[^\[\]]*)?\]\]", properties[prop])
        target = _key(link[1].strip(" /\\").replace("\\", "/")).removesuffix(".md") if link else ""
        found = [base for base, (scope, _) in scopes.items() if scope == prop and target in
                 {_key(base), _key(PurePosixPath(base).name), _key(f"{base}/{PurePosixPath(base).name}")}]
        uncertain |= not found
        for base in found:
            matches[_scope_folder(base, kind, path)].add(f"{prop} property")
    filename = _note_name(path)
    for base, (scope, scope_id) in scopes.items():
        name = PurePosixPath(base).name
        tokens = {name, scope_id} | codes.get(base, set())
        folder = _scope_folder(base, kind, path)
        if any(_same_word(label, token) for token in tokens if token for label in (filename, title)):
            matches[folder].add(f"{scope} name or ID in title or filename")
        repo_names = repositories.get(base, set())
        if any(_same_word(title, name) for name in repo_names):
            matches[folder].add("repository name or alias in title")
        if scope == "course" and any(_key(link).startswith(_key(base) + "/") for link in backgrounds):
            matches[folder].add("PDF background in course folder")
        if any(_same_word(body, token) for token in tokens | repo_names if token):
            candidates.add(folder)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
        try:
            date.fromisoformat(path.stem)
        except ValueError:
            pass
        else:
            matches["05 Daily"].add("date filename")
    if kind in {"decision", "paper"}:
        matches["04 Decisions" if kind == "decision" else "03 Sources/Papers"].add(f"type: {kind}")
    if kind == "concept":
        domain = domains.get(_key(properties.get("domain", "")))
        if domain:
            matches[domain].add("concept domain")
        else:
            uncertain = True
    return matches, sorted(candidates | matches.keys()), uncertain


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|%%.*?%%|<!--.*?-->", re.S)
YAML_COMMENT = re.compile(r'''(?<!\S)(\#[^\r\n]*)|"(?:[^"\\]|\\.)*"|'(?:[^']|'')*' ''', re.X)
LINKS = re.compile(
    r"(?<!\\)\[\[(?P<wiki>[^\[\]\r\n]+)\]\]"
    r"|(?<!\\)\[(?:\\.|[^\[\]\r\n]|\[[^\[\]\r\n]*\])*\]\([ \t]*"
    r"(?:<(?P<angled>[^<>\r\n]*)>|(?P<markdown>(?:\\.|[^\s()\\]|\([^()\r\n]*\))*))"
    r"(?=[\s)])"
    r"|^ {0,3}\[[^\[\]\r\n]+\]:[ \t]*"
    r"(?:<(?P<ref_angled>[^<>\r\n]*)>|(?P<reference>[^\s<>]+))", re.M)
JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[{}\[\]:]')


def _blank(text):
    return re.sub(r"[^\r\n]", " ", text)


def _code_mask(text):
    """Hide comments and code without changing any offsets in the source."""
    lines, fence, paragraph = [], None, False
    front = FRONT.match(text)
    offset = 0
    for line in text.splitlines(keepends=True):
        payload = re.sub(r"^(?: {0,3}> ?)+", "", line)
        mark = FENCE.match(payload)
        if front and offset < front.end():
            lines.append(YAML_COMMENT.sub(lambda token: _blank(token[0]) if token[1] else token[0], line))
        elif fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
            lines.append(_blank(line))
        elif mark:
            fence = mark[1]
            lines.append(_blank(line))
            paragraph = False
        elif not paragraph and payload.startswith(("    ", "\t")):
            lines.append(_blank(line))
        else:
            lines.append(line)
            paragraph = bool(payload.strip())
        offset += len(line)
    return INLINE_CODE.sub(lambda match: _blank(match[0]), "".join(lines))


def _without_md(path):
    return path[:-3] if path.casefold().endswith(".md") else path


class LinkIndex:
    def __init__(self, files):
        self.files = {_key(relative): relative for relative in files}
        self.wiki = defaultdict(set)
        for relative in files:
            parts = relative.split("/")
            for start in range(len(parts)):
                suffix = _key("/".join(parts[start:]))
                self.wiki[suffix].add(relative)
                self.wiki[_without_md(suffix)].add(relative)

    def resolve(self, target, owner, *, wiki):
        if wiki and not target.startswith(("./", "../", "/")):
            key = _key(target)
            if "/" in key and (exact := self.files.get(key) or self.files.get(key + ".md")):
                return exact
            candidates = self.wiki[key]
            return next(iter(candidates)) if len(candidates) == 1 else None
        full = _local_target(target, owner)
        return self.files.get(_key(full)) or self.files.get(_key(full + ".md"))


def _local_target(target, owner):
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(owner), target))


def _link_target(written, owner, relocated, before, after, moves, *, wiki=False, angled=False):
    if wiki:
        target = re.split(r"\\?\||#", written, maxsplit=1)[0]
        suffix = written[len(target):]
    else:
        target, end, tail = written.partition("#")
        suffix = end + tail
    trimmed = target.strip()
    decoded = unquote(trimmed if wiki else re.sub(r"\\([\\ ()])", r"\1", trimmed))
    if not decoded or decoded.startswith("//") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", decoded):
        return written
    old = before.resolve(decoded, owner, wiki=wiki)
    wanted = moves.get(old, old)
    if after.resolve(decoded, relocated, wiki=wiki) == wanted and wanted is not None:
        return written
    if old not in moves and (relocated == owner or wiki and not decoded.startswith(("./", "../"))):
        return written
    if wanted is None:
        if wiki or decoded.startswith("/"):
            return written
        wanted = _local_target(decoded, owner)
    if (wiki or old is not None) and not decoded.casefold().endswith(".md"):
        wanted = _without_md(wanted)
    if decoded.startswith("/"):
        target_path = "/" + wanted
    elif wiki and not decoded.startswith(("./", "../")):
        short = posixpath.basename(wanted)
        target_path = short if "/" not in decoded and after.resolve(short, relocated, wiki=True) == moves.get(old, old) else wanted
    else:
        target_path = posixpath.relpath(wanted, posixpath.dirname(relocated) or ".")
        if decoded.startswith("./") and not target_path.startswith("../"):
            target_path = "./" + target_path
    if not wiki and (not angled or "%" in trimmed):
        target_path = quote(target_path, safe="/!$&'*+,-.;=@_~")
    return target[:len(target) - len(target.lstrip())] + target_path + target[len(target.rstrip()):] + suffix


def _replacements(text, edits):
    pieces = []
    offset = 0
    for start, end, replacement in edits:
        pieces.extend((text[offset:start], replacement))
        offset = end
    return "".join([*pieces, text[offset:]])


def _markdown(text, owner, before, after, moves):
    relocated = moves.get(owner, owner)
    edits = []
    for match in LINKS.finditer(_code_mask(text)):
        group = match.lastgroup
        start, end = match.span(group)
        written = text[start:end]
        changed = _link_target(written, owner, relocated, before, after, moves, wiki=group == "wiki",
                               angled=group in {"angled", "ref_angled"})
        if changed != written:
            edits.append((start, end, changed))
    return _replacements(text, edits)


def _canvas(text, moves):
    """Patch only string values in Canvas file nodes, preserving other bytes."""
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        return text
    if not isinstance(document, dict) or not isinstance(document.get("nodes"), list):
        return text
    moved = {_key(relative): target for relative, target in moves.items()}
    edits, depth, nodes_depth, properties = [], 0, None, {}
    tokens = list(JSON_TOKEN.finditer(text))
    for index, token in enumerate(tokens):
        value = token[0]
        if value == '"nodes"' and depth == 1 and [entry[0] for entry in tokens[index+1:index+3]] == [":", "["]:
            nodes_depth = depth + 1
        if value in {"{", "["}:
            depth += 1
            if nodes_depth and depth == nodes_depth + 1:
                properties = {}
        elif value in {"}", "]"}:
            if depth == nodes_depth:
                nodes_depth = None
            elif nodes_depth and depth == nodes_depth + 1 and properties.get('"type"') == '"file"' and '"file"' in properties:
                field = properties['"file"']
                target = moved.get(_key(json.loads(field[0])))
                if target:
                    edits.append((field.start(), field.end(), json.dumps(target, ensure_ascii=False)))
            depth -= 1
        elif nodes_depth and depth == nodes_depth + 1 and value in {'"type"', '"file"'}:
            following = tokens[index+1:index+3]
            if len(following) == 2 and following[0][0] == ":" and following[1][0].startswith('"'):
                properties[value] = following[1][0] if value == '"type"' else following[1]
    return _replacements(text, edits)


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


def _sidecar(path, budget):
    match = finenotes._DEVICE_FILE.fullmatch(path.name)
    if not match:
        raise ValueError(f"Invalid FineNotes sidecar: {path.name}")
    meta, device = match[1] == "_meta", match[2]
    record, _ = _payload(path, "finenotes-meta" if meta else "finenotes-page", budget)
    if record.get("dev") != device or (not meta and
            (not isinstance(record.get("page"), str) or not finenotes._count(record.get("rev")))):
        raise ValueError(f"Invalid FineNotes sidecar identity or revision: {path.name}")
    return record, meta


def _check_temps(folder):
    if any(_transient(path.name) for path in folder.iterdir()):
        raise ValueError(f"Syncthing temporary or conflict file in {folder.name}")


def _quiet(path):
    stamp = _stamp(path)
    if max(stamp[2:]) > time.time_ns() - HOLD_SECONDS * 10**9:
        raise ValueError(f"Changed or arrived within 30 minutes: {path.name}")
    return stamp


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
    for path, directory in _walk(home, strict=True):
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
    if any(_protected(path.name) for path in folders + sidecars):
        raise ValueError("Notebook unit contains a protected path")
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


def _notebook_assets(root, notebooks):
    assets, unreadable = set(), False
    for anchor in notebooks:
        try:
            budget = CaptureBudget()
            record, label = _payload(anchor, "goodobsidian", budget)
            assets.update(map(_key, _asset_refs(record)))
            _, sidecars = _owned_paths(root, anchor, label)
            for sidecar in sidecars:
                if sidecar.suffix.casefold() == ".md" and not _transient(sidecar.name):
                    record, _ = _sidecar(sidecar, budget)
                    assets.update(map(_key, _asset_refs(record)))
        except (OSError, ValueError, zlib.error):
            unreadable = True
    return assets, unreadable


def _transfer(source, target, expected):
    """Move one file exclusively. POSIX can leave two names after an interruption."""
    with _parent(source) as (src_fd, src_dir), _parent(target) as (dst_fd, dst_dir):
        _same_path(source.parent, src_dir)
        _same_path(target.parent, dst_dir)
        info = check_node(source)
        if _hash(source) != expected or not info:
            raise ValueError(f"Source changed: {source.name}")
        _same_path(source, info)
        if os.name == "nt":
            os.rename(source, target)
        else:
            src_name, src_options = _at(source, src_fd)
            dst_name, _ = _at(target, dst_fd)
            os.link(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd, follow_symlinks=False)
            _same_path(target, info)
            _same_path(source, info)
            if _hash(target) != expected:
                raise ValueError(f"File changed while being moved: {source.name}")
            os.unlink(src_name, **src_options)


def _unlink(path, expected):
    with _parent(path) as (descriptor, parent):
        info = check_node(path)
        if _hash(path) != expected or not info:
            raise ValueError(f"File changed: {path.name}")
        _same_path(path.parent, parent)
        _same_path(path, info)
        name, options = _at(path, descriptor)
        os.unlink(name, **options)


def _edit_temporary(path, receipt):
    tag = vault.digest(os.fsencode(path.name))[:12]
    return path.with_name(f".rl-filing-{receipt}-{tag}.tmp")


def _clean_edit(path, receipt):
    temporary = _edit_temporary(path, receipt)
    if (current := _hash(temporary)) is not None:
        _unlink(temporary, current)


def _replace_edit(path, content, expected, receipt):
    """Replace only the expected bytes, leaving a journal-addressable stage on interruption."""
    _clean_edit(path, receipt)
    temporary = _edit_temporary(path, receipt)
    with _parent(path) as (descriptor, parent):
        original = check_node(path)
        if original is None or _hash(path) != expected:
            raise ValueError(f"File changed since filing preview: {path.name}")
        stage, options = _at(temporary, descriptor)
        target, _ = _at(path, descriptor)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        identity = None
        try:
            with os.fdopen(os.open(stage, flags, stat.S_IMODE(original.st_mode), **options), "wb") as handle:
                identity = os.fstat(handle.fileno())
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _same_path(temporary, identity)
            _same_path(path.parent, parent)
            _same_path(path, original)
            if _hash(path) != expected:
                raise ValueError(f"File changed since filing preview: {path.name}")
            if descriptor is None:
                os.replace(stage, target)
            else:
                os.replace(stage, target, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        finally:
            current = check_node(temporary)
            if identity and current and os.path.samestat(identity, current):
                os.unlink(stage, **options)


def _history(state):
    if state.is_dir():
        for path in sorted(state.glob("*.json"), reverse=True):
            if RECEIPT_ID.fullmatch(path.stem):
                yield json.loads(vault.read(path))


def _state(root, state_dir):
    base = vault.state_root(root, state_dir)
    return vault.checked(base / vault.digest(os.fsencode(os.path.normcase(root))))


def _cap(result, key, values, limit=SHOWN):
    result[key] = values[:limit]
    if len(values) > limit:
        result[f"more_{key}"] = len(values) - limit


class Filing:
    def __init__(self, root, state_dir, sources=()):
        self.root = vault.vault_root(root)
        self.state = _state(self.root, state_dir)
        self.scopes = {}
        self.codes = defaultdict(set)
        self.repositories = defaultdict(set)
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
                    base = folder.relative_to(self.root).as_posix()
                    self.scopes[base] = kind, source["scope_id"]
                    if kind == "course":
                        main = self._path(f"{base}/{folder.name}.md")
                        code = folder.name.split()[0]
                        if code.isupper() or any(char.isdecimal() for char in code):
                            self.codes[base].add(code)
                        if main.is_file():
                            _, props = _properties(_text(read_stable(main, max_bytes=MAX_NOTE_FILE_BYTES)[0]))
                            if props.get("code"):
                                self.codes[base].add(props["code"])
                    else:
                        self.repositories[base] = self._repository_names(folder / "Repositories")
            except (OSError, ValueError):
                continue
        knowledge = self.root / "02 Knowledge"
        self.domains = {}
        if self._directory(knowledge):
            for folder in knowledge.iterdir():
                try:
                    info = check_node(folder)
                except ValueError:
                    continue
                if info and stat.S_ISDIR(info.st_mode) and not _protected(folder.name):
                    self.domains[_key(folder.name)] = folder.relative_to(self.root).as_posix()

    @staticmethod
    def _directory(path):
        try:
            return vault.checked(path).is_dir()
        except ValueError:
            return False

    def _repository_names(self, folder):
        names = set()
        if not self._directory(folder):
            return names
        for path in folder.iterdir():
            if not _candidate_file(path.name) or _notebook(path.name) or path.suffix.casefold() != ".md":
                continue
            try:
                content, _ = read_stable(vault.checked(path), max_bytes=MAX_NOTE_FILE_BYTES)
                text = _text(content)
                front, properties = _properties(text)
                names.update({path.stem, _title(path, text, properties)} | _aliases(front, properties))
            except (OSError, ValueError):
                continue
        return names

    def _lock(self, dry_run):
        if dry_run:
            return nullcontext()
        self.state.mkdir(parents=True, exist_ok=True)
        return vault.lock(self.state / ".lock")

    def _path(self, relative):
        return vault.within(self.root, relative)

    def _rel(self, path):
        return path.relative_to(self.root).as_posix()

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

    def _files(self):
        return {self._rel(path) for path, directory in _walk(self.root) if not directory}

    def _check_asset(self, source, files, unit=()):
        anchors = [self._path(relative) for relative in files if _notebook(relative)]
        generated = self.root / GENERATED_ROOT
        if self._directory(generated):
            anchors.extend(path for path, directory in _walk(generated) if not directory and _notebook(path.name))
        assets, unreadable = _notebook_assets(self.root, anchors)
        relatives = {source} | {self._rel(path) for path in unit}
        if any(_key(relative) in assets for relative in relatives):
            raise ValueError("A FineNotes notebook refers to this file by path")
        if unreadable and any(PurePosixPath(relative).suffix.casefold() not in {".md", ".txt", ".tex"}
                              for relative in relatives):
            raise ValueError("An unreadable FineNotes notebook may refer to this file by path")

    def _destination(self, relative):
        allowed = GLOBAL_FOLDERS | set(self.domains.values())
        for base, (kind, _) in self.scopes.items():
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

    def _collision(self, source, target, files):
        # A move or rename must not create a new ambiguity for an Obsidian short link.
        stem = _without_md(_key(target.name))
        if any(_without_md(_key(posixpath.basename(path))) == stem and path != source for path in files):
            raise ValueError(f"Name would be ambiguous: {target.name}. Choose a unique --name.")

    def _additions(self, destination, properties):
        kind = {"Lectures": "lecture", "Topics": "topic", "Sources": "source", "Papers": "paper",
                "Books": "source", "Documentation": "source", "Handouts": "source", "04 Decisions": "decision",
                "05 Daily": "daily"}.get(destination.name, "concept" if destination.parent.name == "02 Knowledge" else "note")
        additions = [("type", kind)]
        for base, (scope, _) in self.scopes.items():
            if destination.is_relative_to(self._path(base)) and not ({"course", "project"} & properties.keys()):
                additions.append((scope, json.dumps(f"[[{PurePosixPath(base).name}]]", ensure_ascii=False)))
                break
        return additions

    def _edits(self, files, moves, target, source):
        before, after = LinkIndex(files), LinkIndex((files - moves.keys()) | set(moves.values()))
        changes = {}
        for relative in sorted(files):
            path = self._path(relative)
            ext = path.suffix.casefold()
            if (ext not in {".md", ".canvas"} or _transient(path.name)
                    or "pages" in map(_key, path.relative_to(self.root).parts[:-1])):
                continue
            content, _ = read_stable(path)
            try:
                text = _text(content)
            except UnicodeError:
                if relative == source:
                    raise ValueError("The note is not UTF-8") from None
                continue
            rewritten = _markdown(text, relative, before, after, moves) if ext == ".md" else _canvas(text, moves)
            if _notebook(relative) and rewritten != text:
                raise ValueError(f"The move would break a link in FineNotes notebook {path.name}")
            if relative == source and ext == ".md" and not _notebook(relative):
                _, properties = _properties(text)
                rewritten = _add_properties(rewritten, self._additions(target.parent, properties))
            if rewritten != text:
                changes[relative] = content, _encode(rewritten, content)
        return changes

    def _plan(self, source, destination, name, reason, files, unit):
        anchor = self._path(source)
        folder = self._destination(destination)
        keep_folder = anchor.parent != self.root and anchor.parent.name != PROJECTS and _standalone(anchor)
        if keep_folder:
            folder = self._path(f"{destination}/{anchor.parent.name}")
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
        self._collision(source, target, files)
        stamps, folders, label, _ = unit
        moves = {source: self._rel(target)}
        relocated = folder != anchor.parent
        self._check_asset(source, files, stamps if relocated else ())
        old_dirs = [self._rel(path) for path in folders] if relocated else []
        new_dirs = [self._rel(folder / path.relative_to(anchor.parent)) for path in folders] if relocated else []
        if keep_folder:
            old_dirs = [self._rel(anchor.parent), *([self._rel(anchor.parent / "Pages")]
                        if (anchor.parent / "Pages").is_dir() else []), *old_dirs]
            if (anchor.parent / "Pages").is_dir():
                new_dirs.insert(0, self._rel(folder / "Pages"))
        if relocated and label:
            home = self._path(f"{destination}/Pages/{label}")
            if check_node(home) is not None:
                raise ValueError(f"Destination already contains Pages/{label}")
            if folder.is_dir():
                budget = CaptureBudget()
                for path in folder.iterdir():
                    if _notebook(path.name) and _payload(vault.checked(path), "goodobsidian", budget)[1] == label:
                        raise ValueError(f"Destination already has a notebook for Pages/{label}")
        for path in stamps:
            if path != anchor and relocated:
                moves[self._rel(path)] = self._rel(folder / path.relative_to(anchor.parent))
        edits = self._edits(files, moves, target, source)
        record = {"id": f"{time.time_ns()}-{uuid.uuid4().hex}", "from": source, "to": self._rel(target),
                  "because": reason, "phase": "prepared", "label": label, "old_dirs": old_dirs,
                  "new_dirs": new_dirs, "created_dirs": {}, "files": [], "edits": [], "reunions": []}
        for old, new in moves.items():
            self._path(new)  # Validate all sidecar targets before journaling.
            record["files"].append({"from": old, "to": new, **_info(self._path(old))})
        return record, edits

    def _mkdir(self, relative, record):
        for made in make_dirs(self.root, relative):
            record["created_dirs"][self._rel(made)] = _identity(check_node(made))
        self._save(record)

    def _apply(self, record, edits, unit):
        for relative, (before, after) in edits.items():
            updated = record["to"] if relative == record["from"] else relative
            record["edits"].append({"from": relative, "to": updated,
                                    "before": self._backup(before), "after": vault.digest(after)})
        self._save(record, new=True)
        self._mkdir(posixpath.dirname(record["to"]), record)
        for relative in record["new_dirs"]:
            self._mkdir(relative, record)
        source = self._path(record["from"])
        self._check_asset(record["from"], self._files(), (self._path(entry["from"]) for entry in record["files"]))
        if _unit(self.root, source) != unit:
            raise ValueError("The source unit changed during filing; use undo to clear the journal")
        for entry in record["files"]:
            old, new = self._path(entry["from"]), self._path(entry["to"])
            _check_temps(old.parent)
            if _quiet(old) != unit[0][old]:
                raise ValueError(f"File changed before move: {old.name}")
            _transfer(old, new, entry["before"])
        for edit in record["edits"]:
            path = self._path(edit["to"])
            _replace_edit(path, edits[edit["from"]][1], edit["before"], record["id"])
            if edit["from"] == record["from"]:
                record["files"][0]["applied_identity"] = _identity(check_node(path))
        for relative in reversed(record["old_dirs"]):
            folder = self._path(relative)
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        record["phase"] = "filed"
        self._save(record)

    @staticmethod
    def _summary(record, dry_run=False):
        return {"id": None if dry_run else record["id"], "from": record["from"], "to": record["to"],
                "because": record["because"]}

    def _process(self, source, destination, name, reason, files, unit, dry_run):
        record, edits = self._plan(source, destination, name, reason, files, unit)
        if not dry_run:
            try:
                self._apply(record, edits, unit)
            except (OSError, ValueError, zlib.error) as error:
                if (self.state / f"{record['id']}.json").exists():
                    raise ValueError(f"{error}. Recovery: file undo {record['id']}") from error
                raise
        return self._summary(record, dry_run)

    def auto(self, *, dry_run=False):
        filed, undecided, waiting = [], [], []
        with self._lock(dry_run):
            files = self._files()
            hashes, identities = {}, {}
            for record in _history(self.state):
                anchor = record["files"][0]
                checksums = [anchor["before"], anchor.get("restored_hash")]
                checksums.extend(edit["after"] for edit in record["edits"] if edit["from"] == record["from"])
                checksums.extend(item["kept"] for item in record["reunions"] if item["from"] == record["from"])
                fingerprints = [anchor["identity"], anchor.get("applied_identity"), anchor.get("restored_identity")]
                fingerprints.extend(record.get("returned", []))
                hashes.update((value, record) for value in checksums if value)
                identities.update((tuple(value), record) for value in fingerprints if value)
            for relative in sorted(files):
                if not _candidate_file(relative) or not inbox_place(self.root, relative):
                    continue
                path = self._path(relative)
                try:
                    identity = _stamp(path)[0]
                    prior = identities.get(tuple(identity or ()))
                    if prior is None and hashes:
                        prior = hashes.get(_hash(path))
                        if prior is not None and identity and not dry_run:
                            prior.setdefault("returned", []).append(identity)
                            self._save(prior)
                            identities[tuple(identity)] = prior
                    if prior is not None:
                        raise ValueError("Previously filed; the user returned it or undid filing")
                    unit = _unit(self.root, path)
                    self._check_asset(relative, files)
                    if path.suffix.casefold() in IMAGES:
                        continue
                    text = (_text(read_stable(path, max_bytes=MAX_NOTE_FILE_BYTES)[0])
                            if path.suffix.casefold() in {".md", ".txt", ".tex", ".html"} else "")
                    front, properties = _properties(text)
                    body = text[front.end():] if front else text
                    title = _title(path, text, properties)
                    matches, candidates, uncertain = _signals(self.scopes, self.codes, self.repositories, self.domains,
                                                               path, title, properties, _code_mask(body), unit[3])
                    if len(matches) != 1 or uncertain:
                        excerpt = " ".join(_code_mask(body).split())[:200]
                        item = {"path": relative, "title": title[:200], "excerpt": excerpt}
                        _cap(item, "candidates", candidates)
                        undecided.append(item)
                        continue
                    destination, evidence = next(iter(matches.items()))
                    filed.append(self._process(relative, destination, None, ", ".join(sorted(evidence)), files,
                                               unit, dry_run))
                    if not dry_run:
                        files = self._files()
                except (OSError, ValueError, zlib.error) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
        result = {"dry_run": dry_run}
        _cap(result, "filed", filed)
        _cap(result, "undecided", undecided)
        _cap(result, "waiting", waiting)
        return result

    def move(self, source, destination, *, reason, name=None, asked=False, dry_run=False):
        source, destination = _relative(self.root, source), _relative(self.root, destination)
        if not _candidate_file(source):
            raise ValueError(f"Protected or unsupported source: {source}")
        if not asked and not inbox_place(self.root, source):
            raise ValueError("Outside the filing inboxes, use --asked only at the user's request")
        if not reason.strip():
            raise ValueError("Provide a filing reason")
        with self._lock(dry_run):
            path = self._path(source)
            files = self._files()
            if source not in files:
                raise ValueError(f"No eligible source file: {source}")
            unit = _unit(self.root, path)
            summary = self._process(source, destination, name, reason.strip()[:200], files, unit, dry_run)
        return {**summary, "dry_run": dry_run}

    def list(self, limit=SHOWN):
        if not 1 <= limit <= 50:
            raise ValueError("Expected --limit from 1 to 50")
        result = {}
        _cap(result, "moves", [{**self._summary(record), "status": record["phase"]}
                               for record in _history(self.state)], limit)
        return result

    def _move_back(self, entry, after):
        old, new = self._path(entry["from"]), self._path(entry["to"])
        source, destination = check_node(old), check_node(new)
        known = {entry["before"], after, entry.get("reunited_hash")} - {None}
        if destination is None:
            if source is None or not stat.S_ISREG(source.st_mode):
                raise ValueError("Both copies are missing")
            return
        if source:
            if not os.path.samestat(source, destination):
                raise ValueError("The old place contains another file")
            _unlink(new, _hash(new))
            return
        current = _hash(new)
        if current not in known and not any(identity and identity == _identity(destination) for identity in
                                           (entry["identity"], entry.get("applied_identity"))):
            raise ValueError("The filed path contains a different file")
        if old.parent != self.root:
            make_dirs(self.root, self._rel(old.parent))
        _transfer(new, old, current)

    def _include_new_sidecars(self, record):
        old_anchor, new_anchor = self._path(record["from"]), self._path(record["to"])
        if old_anchor.parent == new_anchor.parent or not record["label"]:
            return
        if new_anchor.is_file():
            _, label = _payload(new_anchor, "goodobsidian", CaptureBudget())
            if label != record["label"]:
                raise ValueError("The filed path contains a different notebook")
        _, files = _owned_paths(self.root, new_anchor, record["label"])
        known = {entry["to"] for entry in record["files"]}
        for path in files:
            to = self._rel(path)
            if to not in known:
                old = old_anchor.parent / path.relative_to(new_anchor.parent)
                record["files"].append({"from": self._rel(old), "to": to, **_info(path)})

    def undo(self, receipt):
        with self._lock(False):
            record = self._record(receipt)
            result = {"id": receipt, "status": record["phase"]}
            if record["phase"] == "undone":
                return result
            self._include_new_sidecars(record)
            record["phase"] = "undoing"
            self._save(record)
            waiting, skipped, conflicts = [], [], set()
            edited = {edit["from"]: edit["after"] for edit in record["edits"]}
            for relative in record["old_dirs"]:
                try:
                    make_dirs(self.root, relative)
                except (ValueError, OSError) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
            for entry in reversed(record["files"]):
                try:
                    self._move_back(entry, edited.get(entry["from"]))
                except (ValueError, OSError) as error:
                    relative = entry["from"]
                    waiting.append({"path": relative, "reason": str(error)[:400]})
                    conflicts.add(relative)
            for edit in record["edits"]:
                relative = edit["from"]
                if relative in conflicts:
                    continue
                try:
                    path = self._path(relative)
                    _clean_edit(self._path(edit["to"]), receipt)
                    current = _hash(path)
                    if current == edit["after"]:
                        _replace_edit(path, self._read_backup(edit["before"]), current, receipt)
                    elif current != edit["before"]:
                        skipped.append({"path": relative, "reason": "Edited since filing"})
                except (ValueError, OSError) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
            for relative in sorted(record["created_dirs"], reverse=True):
                try:
                    folder = self._path(relative)
                    if (_identity(check_node(folder)) == record["created_dirs"][relative] and folder.is_dir()
                            and not any(folder.iterdir())):
                        folder.rmdir()
                except (ValueError, OSError) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
            if record["from"] not in conflicts:
                anchor = self._path(record["from"])
                if anchor.is_file():
                    info = _info(anchor)
                    record["files"][0].update(restored_identity=info["identity"], restored_hash=info["before"])
            record["phase"] = "undo_partial" if waiting else "undone"
            self._save(record)
            result["status"] = record["phase"]
            _cap(result, "waiting", waiting)
            _cap(result, "skipped_edits", skipped)
            return result

    def _reunite_one(self, record, old, new):
        _check_temps(old.parent)
        _quiet(old)
        info = _info(old)
        relative, target = self._rel(old), self._rel(new)
        old_hash, new_hash = info["before"], _hash(new)
        last = next((item for item in reversed(record["reunions"])
                     if item["status"] == "pending" and item["from"] == relative and item["old"] == old_hash
                     and item["kept"] == new_hash and item["identity"] == info["identity"]), None)
        if last:
            # A previous attempt backed up the old content and published the selected copy.
            self._read_backup(old_hash)
            _clean_edit(new, record["id"])
            _unlink(old, old_hash)
            last["status"] = "completed"
            self._save(record)
            return "finished interrupted reunion"
        if new_hash is None:
            entry = next((file for file in record["files"] if file["from"] == relative), None)
            if entry is None:
                record["files"].append({"from": relative, "to": target, **info})
            else:
                entry.update(reunited_hash=old_hash, applied_identity=info["identity"])
            content = vault.read(old)
            if vault.digest(content) != old_hash:
                raise ValueError("The old copy changed during read")
            self._backup(content)
            reunion = {"from": relative, "to": target, "old": old_hash, "kept": old_hash,
                       "identity": info["identity"], "status": "pending"}
            record["reunions"].append(reunion)
            self._save(record)
            if new.parent != self.root:
                self._mkdir(self._rel(new.parent), record)
            _transfer(old, new, old_hash)
            reunion["status"] = "completed"
            self._save(record)
            return "filled missing file"
        if not record["label"] or old == self._path(record["from"]):
            raise ValueError("Both copies exist; user decision required")
        _check_temps(new.parent)
        _quiet(new)
        old_page, old_meta = _sidecar(old, CaptureBudget())
        new_page, new_meta = _sidecar(new, CaptureBudget())
        same = (not old_meta and not new_meta and (old_page["dev"], old_page["page"]) ==
                (new_page["dev"], new_page["page"]))
        if not same or old_page["rev"] == new_page["rev"]:
            raise ValueError("Both copies exist; user decision required")
        use_old = old_page["rev"] > new_page["rev"]
        old_data, new_data = vault.read(old), vault.read(new)
        if vault.digest(old_data) != old_hash or vault.digest(new_data) != new_hash:
            raise ValueError("A sidecar changed during comparison")
        self._backup(old_data)
        self._backup(new_data)
        kept = old_hash if use_old else new_hash
        for entry in record["files"]:
            if entry["from"] == relative:
                entry["reunited_hash"] = kept
                break
        reunion = {"from": relative, "to": target, "old": old_hash, "kept": kept, "previous": new_hash,
                   "identity": info["identity"], "status": "pending"}
        record["reunions"].append(reunion)
        self._save(record)
        if use_old:
            _replace_edit(new, old_data, new_hash, record["id"])
        _unlink(old, old_hash)
        reunion["status"] = "completed"
        self._save(record)
        return "kept higher page revision"

    def reunite(self, receipt):
        with self._lock(False):
            record = self._record(receipt)
            if record["phase"] != "filed":
                raise ValueError("Reunite requires a completed filing")
            moved, waiting = [], []
            for relative, target in _late_paths(self.root, record).items():
                try:
                    because = self._reunite_one(record, self._path(relative), self._path(target))
                    moved.append({"from": relative, "to": target, "because": because})
                except (ValueError, OSError, zlib.error) as error:
                    waiting.append({"path": relative, "reason": str(error)[:400]})
            result = {"id": receipt}
            _cap(result, "reunited", moved)
            _cap(result, "waiting", waiting)
            return result


def _late_paths(root, record):
    found = {}
    for entry in record["files"]:
        try:
            if check_node(vault.within(root, entry["from"])) is not None:
                found[entry["from"]] = entry["to"]
        except ValueError:
            found[entry["from"]] = entry["to"]  # Report a replacement link without following it.
    source, target = root / record["from"], root / record["to"]
    if source.parent != target.parent and record["label"]:
        try:
            _, extra = _owned_paths(root, source, record["label"])
        except (ValueError, OSError):
            extra = []
            relative = source.parent / "Pages" / record["label"]
            found[relative.relative_to(root).as_posix()] = (target.parent / "Pages" /
                                                           record["label"]).relative_to(root).as_posix()
        for path in extra:
            relative = path.relative_to(root).as_posix()
            found[relative] = (target.parent / path.relative_to(source.parent)).relative_to(root).as_posix()
    return dict(sorted(found.items()))


def late_edits(root, state_dir=DEFAULT_STATE):
    """Read the completed journals and find files reappearing in their old places."""
    root = vault.vault_root(root)
    return {record["id"]: list(found) for record in _history(_state(root, state_dir))
            if record["phase"] == "filed" and (found := _late_paths(root, record))}


def dispatch(args):
    from runtime.kag import store, sync

    chosen = vault.vault_root(args.vault) if args.vault is not None else None
    if chosen is not None and not (chosen / ".obsidian").is_dir():
        raise ValueError(f"Not an Obsidian vault: {chosen}")
    with store.connect(args.kag_db) as db:
        sources = store._sources(db)
        root = sync._vault(db, sources, chosen)
    if root is None:
        raise ValueError("No Obsidian vault found. Use --vault or run sync with --vault once.")
    filing = Filing(root, args.state_dir, sources)
    if args.action == "auto":
        return filing.auto(dry_run=args.dry_run)
    if args.action == "move":
        return filing.move(args.source, args.dest_folder, reason=args.reason, name=args.name,
                           asked=args.asked, dry_run=args.dry_run)
    if args.action == "list":
        return filing.list(args.limit)
    if args.action == "undo":
        return filing.undo(args.id)
    return filing.reunite(args.id)
