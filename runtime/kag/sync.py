"""One deterministic check that brings the index and the user's folders back in step.

The user may add, edit, move or delete anything in the vault and in attached folders. ``sync`` reads
file stamps, updates the index, follows moved folders, and reports only what needs a decision. It
uses no model, never writes to the user's files, and prints one short line when nothing changed.
"""

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
from contextlib import closing
from pathlib import Path

from . import knowledge, paths, store

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sync_accepted (
        item TEXT NOT NULL, member TEXT NOT NULL, accepted TEXT NOT NULL, PRIMARY KEY (item, member)
    )""",
    # Names printed one by one, which the user can accept, and everything a printed item stood for.
    "CREATE TABLE IF NOT EXISTS sync_reported (item TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (item, member))",
    "CREATE TABLE IF NOT EXISTS sync_described (item TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (item, member))",
    "CREATE TABLE IF NOT EXISTS sync_setting (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    # Link targets that resolved at some sync, so a note not written yet is never called broken.
    """CREATE TABLE IF NOT EXISTS sync_link (
        note TEXT NOT NULL, target TEXT NOT NULL, digest TEXT, PRIMARY KEY (note, target)
    )""",
)
# Repeated in full until they are settled, and never accepted.
URGENT = {"folder_missing", "folder_replaced", "unreadable_folders", "source_failed", "sync_conflicts",
          "vault_missing", "profile_unreadable", "unfinished_filing"}
SHOWN = 5                  # names listed per group; the rest is a count
MAX_ITEMS = 12             # decisions reported at once
SEARCH_DEPTH = 3           # folder levels searched for a moved folder
SEARCH_FOLDERS = 3000
SYSTEM_FOLDERS = {"$recycle.bin", "system volume information"}
VAULT_FILES = 20_000
NOTE_BYTES = 2_000_000
CLI = "python scripts/workspace.py"
COURSES = "01 Projects"
UNINDEXED = {"90 templates", "99 archive", "99 attachments", "research and learn"}  # on purpose
STUDY_SUFFIXES = {".md", ".pdf", ".docx", ".pptx", ".odt", ".tex", ".html", ".txt"}
LINK = re.compile(r"(?<!\\)\[\[([^\[\]\n]+?)\]\]")
QUOTE = re.compile(r"^[ \t]*(?:>[ \t]?)+")
FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
LIST = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]")
HIDDEN = re.compile(
    r"(?<![\\`])(`+)(?!`)(?:(?!\n[ \t]*\n).)*?(?<!`)\1(?!`)"              # code span
    r"|(?<!\\)\$\$.*?\$\$|%%.*?%%|<!--.*?-->"                              # math block and comments
    r"|(?<![\\$])\$(?![\s$])(?:\\.|[^$\\\n])*?(?<![\s\\])\$(?![\d$])",     # inline math
    re.S)


def _names(values, limit=SHOWN):
    values = sorted(values)
    if limit is None or len(values) <= limit:
        return values
    return values[:limit] + [f"and {len(values) - limit} more"]


def _item(kind, subject, members, detail, action):
    key = hashlib.sha256(f"{kind}\0{subject}".encode("utf-8")).hexdigest()[:8]
    return {"id": key, "kind": kind, "subject": subject, "members": set(members), "detail": detail, "action": action}


# --- moved folders -----------------------------------------------------------------------------

def _temp_folders():
    if os.name != "nt":
        return []
    return [Path(tempfile.gettempdir()).resolve(), Path(os.environ.get("SystemRoot", "C:/Windows")) / "Temp"]


def _discarded(folder, origin):
    """True in a trash or system place: what is there was thrown away, so it is never followed."""
    parts = [part.casefold() for part in folder.parts]
    return (any(part in SYSTEM_FOLDERS or part.startswith(".trash") for part in parts)
            or any(parts[start:start + 3] == [".local", "share", "trash"] for start in range(len(parts)))
            or any(folder.is_relative_to(temporary) and not origin.is_relative_to(temporary)
                   for temporary in _temp_folders()))


def _folders(bases):
    """Folders near the places the user already keeps material, nearest first."""
    seen, level = set(), [base for base in bases if store.is_folder(base)]
    for _ in range(SEARCH_DEPTH):
        following = []
        for base in level:
            try:
                with os.scandir(base) as entries:
                    children = sorted((entry.name, entry.path) for entry in entries
                                      if entry.is_dir(follow_symlinks=False))
            except OSError:
                continue
            for name, child in children:
                folded = name.casefold()
                if name.startswith(".") or folded in paths.HARD_DIRS or folded in SYSTEM_FOLDERS or child in seen:
                    continue
                if len(seen) >= SEARCH_FOLDERS:
                    return
                seen.add(child)
                yield Path(child)
                following.append(Path(child))
        level = following


def _bases(lost, sources):
    """Where to look: the nearest folder still above each lost one, then beside every source."""
    bases = [next((parent for parent in Path(root).parents if store.is_folder(parent)), None) for root in lost]
    bases += [Path(source["root"]).parent for source in sources]
    return list(dict.fromkeys(base for base in bases if base is not None))


def _plan_moves(db, sources):
    """Where each folder that is no longer at its path went.

    The same identity and at least one known file prove a move.
    """
    current = {source["id"]: store.folder_identity(source["root"]) for source in sources}
    present = {source["id"]: store.is_folder(source["root"]) for source in sources}

    def displaced(source):
        key = source["id"]
        return not present[key] or bool(current[key] and source.get("identity")
                                        and not store.same_identity(current[key], source["identity"]))

    lost = [source for source in sources
            if displaced(source) and Path(Path(source["root"]).anchor).exists()]  # an absent drive: wait for it
    moves, similar, nearby = {}, {}, []

    def search():
        if not nearby:
            bases = _bases([source["root"] for source in lost], sources)
            nearby.extend((folder, store.folder_identity(folder))
                          for folder in dict.fromkeys([*bases, *_folders(bases)]))
        return nearby

    def match(source, places):
        old = Path(source["root"])
        return next((folder for folder, identity in places if folder != old
                     and store.same_identity(identity, source["identity"]) and not _discarded(folder, old)
                     and store.holds_known_file(db, source["id"], folder)), None)

    registered = [(Path(source["root"]), current[source["id"]]) for source in sources]
    for source in lost:
        if source.get("identity"):
            place = match(source, registered) or match(source, search())
            if place:
                moves[source["id"]] = place
    attached = {folder for folder, _ in registered}
    for source in lost:
        if present[source["id"]] or source["id"] in moves:
            continue
        known = sorted(store._source_files(db, source["id"]))[:12]
        if len(known) < 3:
            continue
        suggestions = similar.setdefault(source["id"], [])
        for folder, _ in search():
            if folder not in attached and not _discarded(folder, Path(source["root"])):
                if store.content_match(known, folder) >= 0.8:
                    suggestions.append(str(folder))
                    if len(suggestions) == SHOWN:
                        break

    owner = {Path(source["root"]): source["id"] for source in sources}
    while True:  # a folder cannot move onto another source that stays
        blocked = [key for key, place in moves.items() if place in owner and owner[place] not in moves]
        if not blocked:
            break
        for key in blocked:
            del moves[key]
    return {"moves": moves, "similar": similar}


# --- the vault ---------------------------------------------------------------------------------

def _vault_of(path):
    return next((folder for folder in (path, *path.parents) if store.is_folder(folder / ".obsidian")), None)


def _vault_files(vault):
    """Vault paths and folders whose contents could not be checked."""
    found, unreadable, pending = {}, [], [vault]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            unreadable.append(str(folder))
            continue
        notebook = any(entry.name.casefold().endswith(".notebook.md") for entry in entries)
        for entry in entries:
            name = entry.name.casefold()
            if name.startswith(".") or (notebook and name == "pages"):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if name != "node_modules" and not paths.is_link(entry.stat(follow_symlinks=False)):
                        pending.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    found[Path(entry.path).relative_to(vault).as_posix()] = entry.stat(follow_symlinks=False).st_size
                    if len(found) >= VAULT_FILES:
                        return found, unreadable
            except OSError:
                unreadable.append(str(entry.path))
    return found, unreadable


def _conflict(name):
    return fnmatch.fnmatchcase(name.casefold(), "*.sync-conflict-*")


def _prose(text):
    """The note without code blocks, including those inside lists and callouts."""
    kept, fence = [], None
    for line in text.splitlines():
        quote = QUOTE.match(line)
        depth = quote[0].count(">") if quote else 0
        body = line[quote.end():] if quote else line
        if fence:
            if depth >= fence[1]:
                closing = FENCE.match(body)
                if closing and closing[1].startswith(fence[0]) and not closing[2].strip():
                    fence = None
                continue
            fence = None  # the quote ended, and its code block with it
        opening = FENCE.match(body)
        if opening and not (opening[1][0] == "`" and "`" in opening[2]):
            fence = opening[1], depth
            continue
        indent = body[:len(body) - len(body.lstrip(" \t"))]
        kept.append(body if (len(indent) < 4 and "\t" not in indent) or LIST.match(body) else "")
    return "\n".join(kept)


def _links(text):
    """Link targets as written, outside code, math and comments."""
    found = LINK.findall(HIDDEN.sub(" ", _prose(text)))
    return [re.split(r"\\?\||#", link, maxsplit=1)[0].strip() for link in found]


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _broken_links(vault, files, before):
    """Links that resolved at an earlier sync and no longer do, and the resolved targets to remember."""
    if len(files) >= VAULT_FILES:
        return set(), before  # the listing is incomplete, so a missing target proves nothing
    known = set()
    for relative in files:
        parts = _key(relative).split("/")
        for start in range(len(parts)):
            tail = "/".join(parts[start:])
            known.add(tail)
            known.add(tail.removesuffix(".md"))
    history, moved = {}, {}
    for note, target, digest in before:
        history.setdefault(note, set()).add((target, digest))
        if digest and note not in files:
            moved.setdefault(digest, set()).add(target)
    broken, after = set(), set()
    for relative in files:
        name = relative.rsplit("/", 1)[-1]
        if not name.casefold().endswith(".md") or relative.split("/")[0].casefold() in UNINDEXED or _conflict(name):
            continue
        file, resolved = vault / relative, history.get(relative, set())
        try:
            if files[relative] > NOTE_BYTES:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            after.update((relative, target, digest) for target, digest in resolved)
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        resolved = {target for target, _ in resolved} | moved.get(digest, set())
        for written in _links(text):
            target = _key(written).strip("/")
            while target.startswith(("../", "./")):
                target = target.split("/", 1)[1]
            if target in known:
                after.add((relative, target, digest))
            elif target in resolved:
                after.add((relative, target, digest))
                broken.add(f"{relative} -> {written}")
    return broken, after


def _inspect_vault(vault, sources, links, first_use=None):
    """Decisions about the vault, and the link targets to remember."""
    from runtime.workspace import filing

    files, unreadable = _vault_files(vault)
    roots = [Path(source["root"]).relative_to(vault).as_posix() for source in sources
             if Path(source["root"]).is_relative_to(vault)]

    def covered(relative):
        return any(root == "." or relative.startswith(root + "/") for root in roots)

    unattached, loose, areas, conflicts = set(), set(), set(), set()
    for relative in files:
        parts = relative.split("/")
        top = parts[0].casefold()
        if _conflict(parts[-1]):
            conflicts.add(relative)
        elif Path(relative).suffix.casefold() not in STUDY_SUFFIXES or covered(relative) or top in UNINDEXED:
            continue
        elif any(part.casefold() in paths.HARD_DIRS for part in parts[:-1]):
            continue  # links to it work, but the index refuses such folders, so there is nothing to offer
        elif filing.inbox_place(vault, relative, first_use):
            loose.add(relative)
        elif len(parts) == 1 or top in filing.INBOXES:
            continue  # the home note, and page files left in an inbox
        elif top == COURSES.casefold():
            unattached.add(parts[1])
        else:
            areas.add(parts[0])
    items = []
    if unattached:
        items.append(_item("vault_folder_not_attached", COURSES, unattached,
                           "These courses or projects in the vault are not attached.",
                           f'Ask for the folder with the original files. Run `{CLI} kag sources add "FOLDER" '
                           "--scope course --id SCOPE_ID` (or `--scope project`) for it, and again for the vault "
                           "folder with the same scope ID."))
    if loose:
        items.append(_item("unfiled_notes", "vault", loose, "These notes are outside every course, project and topic.",
                           f"Run `{CLI} file auto`, then follow references/session-start.md."))
    if areas:
        items.append(_item("vault_areas_not_indexed", "vault", areas, "Notes in these vault folders are not searchable.",
                           f'Attach each with `{CLI} kag sources add "VAULT_FOLDER" --scope knowledge --id SCOPE_ID`, '
                           "or accept."))
    if conflicts:
        items.append(_item("sync_conflicts", "vault", conflicts, "Two devices changed the same file.",
                           "Compare both versions with the user, keep the right one, remove the conflict copy, "
                           f"then run `{CLI} sync`."))
    broken, links = _broken_links(vault, files, links) if not unreadable else (set(), links)
    if broken:
        items.append(_item("broken_links", "vault", broken, "Notes link to something that was moved, renamed or deleted.",
                           "Repair links whose new target is certain. Ask about the rest."))
    return items, links, unreadable, files


def _inspect_scopes(sources, vault):
    scopes = {}
    for source in sources:
        if source["scope_kind"] != "knowledge":
            scopes.setdefault(source["scope_id"], []).append(Path(source["root"]))
    no_original, no_vault = [], []
    for scope, roots in scopes.items():
        inside = [root for root in roots if vault and root.is_relative_to(vault)]
        if len(inside) == len(roots):
            no_original.append(scope)
        if vault and not inside:
            no_vault.append(scope)
    items = []
    if no_original:
        items.append(_item("no_original_folder", "courses and projects", no_original,
                           "Every course and project needs at least one attached folder outside the vault.",
                           f'Ask which folder holds the original files, then run `{CLI} kag sources add "FOLDER" '
                           "--scope course --id SCOPE_ID` (or `--scope project`)."))
    if no_vault:
        items.append(_item("no_vault_folder", "courses and projects", no_vault,
                           "These are searchable but have no folder and main note in the vault.",
                           "Offer to create one from the Course or Project template, or accept."))
    return items


# --- the index ---------------------------------------------------------------------------------

def _inspect_index(db, result, plan, failed):
    sources = {source["id"]: source for source in store._sources(db)}
    names = {number: source["scope_id"] for number, source in sources.items()}
    items = []
    for entry in result["unavailable"]:
        number = entry["source"]
        places = plan["similar"].get(number)
        items.append(_item("folder_missing", entry["root"], [entry["root"]],
                           f"The folder of {entry['scope']} (source {number}) is gone. Its index is kept."
                           + (f" Similar folders: {', '.join(places)}." if places else ""),
                           f'Ask if it was moved, disconnected or deleted. Then run `{CLI} kag sources relocate '
                           f'{number} "NEW_PATH"`, wait, or run `{CLI} kag sources remove {number}`.'))
    for entry in result["replaced"]:
        number, root = entry["source"], entry["root"]
        items.append(_item("folder_replaced", root, [root],
                           f"A different folder is at the path of {entry['scope']} (source {number}). Its index is kept.",
                           f'Run `{CLI} kag sources relocate {number} "OLD_FOLDER_NEW_PATH"` to follow the old folder. '
                           f'To attach the replacement, run `{CLI} kag sources relocate {number} "{root}" --force`. '
                           f'To detach the source, run `{CLI} kag sources remove {number}`.'))
    broken = result["failed"] + [{"source": number, "scope": names[number], "root": sources[number]["root"],
                                  "error": error} for number, error in failed.items() if number in sources]
    for entry in broken:
        items.append(_item("source_failed", entry["root"], [entry["root"]],
                           f"{entry['scope']} (source {entry['source']}) was not refreshed: {entry['error']}",
                           f"Fix the cause and run `{CLI} sync`. To stop indexing the folder, run "
                           f"`{CLI} kag sources remove {entry['source']}`."))
    unreadable = [f"{names[row['source']]}: {row['relpath']}" for row in
                  db.execute(f"SELECT source, relpath FROM document d WHERE status = 'error' AND {store.active(db)}")]
    if unreadable:
        items.append(_item("unreadable_files", "index", unreadable, "These files could not be read.",
                           f"Check `{CLI} kag status` for missing tools. The file may also be damaged."))
    waiting, labels = {}, []
    for row in db.execute("SELECT s.scope_id, d.relpath, s.root, count(*) AS pages FROM page p "
                          "JOIN document d ON d.id = p.document JOIN source s ON s.id = d.source "
                          f"WHERE p.needs_transcription = 1 AND {store.active(db)} GROUP BY d.id"):
        waiting[row["scope_id"]] = waiting.get(row["scope_id"], 0) + row["pages"]
        labels.append(f"{row['scope_id']}: {Path(row['root']) / row['relpath']}")
    if waiting:
        pages = ", ".join(f"{scope} {total}" for scope, total in sorted(waiting.items()))
        items.append(_item("pages_to_transcribe", "index", labels,
                           f"Scanned or handwritten pages are not searchable yet ({pages}).",
                           f"Offer `{CLI} kag transcribe next --scope-id SCOPE_ID`. It uses the model, so ask first."))
    return items


def _changes(events, names, limit):
    """Group file changes by scope."""
    grouped = {}
    for kind, source, relpath, _ in events:
        if source in names:
            grouped.setdefault(names[source], {}).setdefault(kind, []).append(relpath)
    return {scope: {kind: _names(values, limit) for kind, values in kinds.items()}
            for scope, kinds in sorted(grouped.items())}


def _settings(db):
    if not store._table_sql(db, "sync_setting"):
        return {}
    return dict(db.execute("SELECT key, value FROM sync_setting").fetchall())


def _vault(sources, chosen, settings):
    """The vault to check, a remembered one that is gone, and where a renamed one was."""
    if chosen:
        return chosen, None, None
    attached = next(filter(None, (_vault_of(Path(source["root"])) for source in sources)), None)
    explicit = settings.get("vault")
    last = explicit or settings.get("vault_seen")
    if not last:
        return attached, None, None
    last = Path(last)
    identity = settings.get("vault_identity")
    known = json.loads(settings.get("vault_files", "[]"))
    valid = store.is_folder(last / ".obsidian")
    if valid and (not identity or not known or store.same_identity(store.folder_identity(last), identity)
                  and store.has_known_file(known, last)):
        return last, None, None
    if identity:
        near = dict.fromkeys(([attached] if attached else []) + _bases([last], sources))
        for folder in dict.fromkeys([*near, *_folders(list(near))]):
            if (store.same_identity(store.folder_identity(folder), identity) and store.is_folder(folder / ".obsidian")
                    and not _discarded(folder, last) and store.has_known_file(known, folder)):
                return folder, None, last
    if valid:
        return last, None, None
    return attached, last if explicit or attached is None else None, None


def _remembered(db, table):
    known = {}
    if store._table_sql(db, table):
        for row in db.execute(f"SELECT item, member FROM {table}"):
            known.setdefault(row["item"], set()).add(row["member"])
    return known


def kept_notes(db):
    """Unfiled notes the user wants to keep where they are (``sync --accept``)."""
    return _remembered(db, "sync_accepted").get(_item("unfiled_notes", "vault", (), "", "")["id"], set())


def _accept(kag_db, items, ids):
    """Accept only names the user could have seen in an earlier report."""
    found = {item["id"]: item for item in items}
    unknown = sorted(set(ids) - set(found))
    if unknown:
        raise ValueError(f"No open item {', '.join(unknown)}. Run `{CLI} sync --all` to list the open items.")
    urgent = [f"{key} ({found[key]['kind']}) cannot be accepted. {found[key]['action']}"
              for key in ids if found[key]["kind"] in URGENT]
    if urgent:
        raise ValueError(" ".join(urgent))
    with store.connect(kag_db, write=True) as db:
        reported = _remembered(db, "sync_reported")
        shown = {key: found[key]["members"] & reported.get(key, set()) for key in ids}
        db.executemany("INSERT OR IGNORE INTO sync_accepted VALUES (?, ?, ?)",
                       [(key, member, store._now()) for key, members in shown.items() for member in members])
    return ({key: len(members) for key, members in shown.items()},
            {key: len(found[key]["members"] - members) for key, members in shown.items()
             if found[key]["members"] - members})


def sync(kag_db, profile_db=None, *, vault=None, dry_run=False, accept=(), everything=False,
         forget_vault=False, state_dir=None):
    """Bring the index in step with the folders and report what needs the user's decision.

    An open item is described once, and again when something joins it. After that it is only
    counted, so a new session costs a few tokens. ``everything`` describes all open items in full.
    """
    started = time.perf_counter()
    if dry_run and (accept or forget_vault):
        raise ValueError("--dry-run cannot accept items or forget the vault")
    kag_db = paths.normalize(kag_db)
    if vault is not None:
        vault = paths.normalize(vault)
        if not store.is_folder(vault / ".obsidian"):
            raise ValueError(f"Not an Obsidian vault: {vault}")
    if not kag_db.exists() and vault is None:
        return {"status": "not_set_up",
                "action": f'Attach the first folder with `{CLI} kag sources add "FOLDER" --scope course --id SCOPE_ID`.'}
    if not dry_run:
        with store.connect(kag_db, write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            if "digest" not in knowledge._columns(db, "sync_link"):
                db.execute("ALTER TABLE sync_link ADD COLUMN digest TEXT")
                db.execute("DELETE FROM sync_reported")  # older versions included names they had never printed
                db.execute("DELETE FROM sync_accepted")
            if forget_vault:
                db.execute("DELETE FROM sync_setting WHERE key LIKE 'vault%'")
            if vault is not None:
                db.execute("INSERT OR REPLACE INTO sync_setting VALUES ('vault', ?)", (str(vault),))

    with store.connect(kag_db) as db:
        sources = store._sources(db)
        plan = _plan_moves(db, sources)
    moves = plan["moves"]
    failed = store.relocate_sources(kag_db, moves) if moves and not dry_run else {}
    followed = [(Path(source["root"]), moves[source["id"]]) for source in sources
                if source["id"] in moves and source["id"] not in failed]

    events = []
    skip = set(failed) | (set(moves) if dry_run else set())
    result = store.ingest(kag_db, dry_run=dry_run, events=events, skip=skip)
    profile_error = None
    if profile_db:
        try:
            profile = knowledge.open_profile(profile_db)
            if profile is not None:
                with closing(profile):
                    knowledge._tables(profile)
                if not dry_run:  # cheap when nothing changed, and it catches up after an interruption
                    knowledge.link(kag_db, profile_db)
        except (OSError, sqlite3.Error, ValueError) as exc:
            profile_error = str(exc)

    with store.connect(kag_db) as db:
        sources = store._sources(db)
        names = {source["id"]: source["scope_id"] for source in sources}
        settings = _settings(db)
        vault, lost_vault, renamed = _vault(sources, vault, settings)
        digest = "digest" if "digest" in knowledge._columns(db, "sync_link") else "NULL"
        links = {tuple(row) for row in db.execute(f"SELECT note, target, {digest} FROM sync_link")} \
            if store._table_sql(db, "sync_link") else set()
        linked_before = links
        items = _inspect_index(db, result, plan, failed) + _inspect_scopes(sources, vault)
        unreadable = set(result["unreadable_folders"])
        if profile_error:
            items.append(_item("profile_unreadable", str(profile_db), [str(profile_db)],
                               f"The learner profile could not be read: {profile_error}",
                               "Check the profile path and permissions. The document index can still be searched."))
        if lost_vault:
            items.append(_item("vault_missing", str(lost_vault), [str(lost_vault)],
                               "The vault is gone or is no longer a vault, so its notes are not checked.",
                               f'Ask where it is, then run `{CLI} sync --vault "NEW_PATH"`. Wait if the drive is '
                               f"away. If it is gone for good, run `{CLI} sync --forget-vault`."))
        if vault:
            from runtime.workspace import filing

            journal = state_dir or filing.DEFAULT_STATE
            if renamed and not dry_run:
                filing.follow_vault(renamed, vault, journal)
            found, links, unreadable_vault, vault_files = _inspect_vault(vault, sources, links,
                                                                         filing.first_use(vault, journal))
            items += found
            items[:0] = [_item(*parts) for parts in filing.sync_items(vault, journal)]
            unreadable.update(unreadable_vault)
        if unreadable:
            items.append(_item("unreadable_folders", "folders", unreadable, "These folders could not be checked.",
                               "Check the folders' permissions or reconnect their storage."))
        external = [file for file in result["conflicts"] if not vault or not Path(file).is_relative_to(vault)]
        if external:
            items.append(_item("sync_conflicts", "attached sources", external, "Two devices changed the same file.",
                               "Compare both versions with the user before resolving the conflict."))
    accepted_now, remaining = _accept(kag_db, items, accept) if accept else ({}, {})
    with store.connect(kag_db) as db:
        accepted, reported, described = (_remembered(db, table)
                                         for table in ("sync_accepted", "sync_reported", "sync_described"))

    attention, waiting, current = [], {}, set()
    for item in items:
        members = item.pop("members")
        current |= {(item["id"], member) for member in members}
        urgent = item["kind"] in URGENT
        if not urgent:
            members = members - accepted.get(item["id"], set())
        fresh = members - (set() if item["id"] in accept else described.get(item["id"], set()))  # accepting shows the rest
        if not members:
            continue
        if everything or urgent or fresh:
            listed = sorted(members if everything or urgent and not fresh else fresh)
            names_shown = listed if everything else listed[:SHOWN]
            attention.append((not fresh, {**item, "names": _names(listed, None if everything else SHOWN)},
                              names_shown, listed))
        else:
            waiting[item["kind"]] = waiting.get(item["kind"], 0) + len(members)
    attention.sort(key=lambda entry: entry[0])  # what was never shown goes first, so the limit cannot starve it
    shown = attention if everything else attention[:MAX_ITEMS]
    memory = {}
    for table, known, part in (("sync_reported", reported, 2), ("sync_described", described, 3)):
        before = {(key, member) for key, members in known.items() for member in members}
        now = (before & current) | {(entry[1]["id"], member) for entry in shown for member in entry[part]}
        if now != before:
            memory[table] = now

    if not dry_run:
        remember = {}
        if vault and not lost_vault:
            remember["vault_seen"] = str(vault)
            remember["vault_identity"] = store.folder_identity(vault) or ""
            if not unreadable_vault:
                remember["vault_files"] = json.dumps(sorted(vault_files.items()))
            if renamed and settings.get("vault"):
                remember["vault"] = str(vault)
        remember = {key: value for key, value in remember.items() if settings.get(key) != value}
        if remember or memory or links != linked_before:
            with store.connect(kag_db, write=True) as db:
                db.executemany("INSERT OR REPLACE INTO sync_setting VALUES (?, ?)", remember.items())
                for table, now in memory.items():
                    db.execute(f"DELETE FROM {table}")  # a settled item that returns is described again
                    db.executemany(f"INSERT INTO {table} VALUES (?, ?)", now)
                db.executemany("DELETE FROM sync_link WHERE note = ? AND target = ?",
                               ((note, target) for note, target, _ in linked_before - links))
                db.executemany("INSERT OR IGNORE INTO sync_link VALUES (?, ?, ?)", links - linked_before)

    changes = _changes(events, names, None if everything else SHOWN)
    roots = {Path(source["root"]) for source in sources}
    moved = [f"{old} -> {new}" + (" (another folder is now at the old place; it is not attached)"
                                  if old.is_dir() and old not in roots else "")
             for old, new in followed]
    if renamed and f"{renamed} -> {vault}" not in moved:
        moved.append(f"{renamed} -> {vault}")
    report = {"status": "attention" if attention else "changed" if changes or moved else "clean"}
    if vault:
        report["vault"] = str(vault)
    if moved:
        report["followed_moves"] = moved
    if changes:
        report["changes"] = changes
    if result["protected_names"]:
        report["skipped_credential_names"] = _names(result["protected_names"], None if everything else SHOWN)
    if attention:
        report["attention"] = [entry[1] for entry in shown]
        if len(attention) > len(shown):
            report["more_attention"] = len(attention) - len(shown)
    if waiting:
        report["still_open"] = waiting
    if accepted_now:
        report["accepted"] = accepted_now
    if remaining:
        report["accept_remaining"] = remaining
    if dry_run:
        report["dry_run"] = True
    report["seconds"] = round(time.perf_counter() - started, 1)
    return report
