"""One deterministic check that brings the index and the user's folders back in step.

The user may add, edit, move or delete anything in the vault and in attached folders. ``sync`` reads
file stamps, updates the index, follows moved folders, and reports only what needs a decision. It
uses no model, never writes to the user's files, and prints one short line when nothing changed.
"""

import fnmatch
import hashlib
import os
import re
import time
from pathlib import Path

from . import knowledge, paths, store

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sync_accepted (
        item TEXT NOT NULL, member TEXT NOT NULL, accepted TEXT NOT NULL, PRIMARY KEY (item, member)
    )""",
    "CREATE TABLE IF NOT EXISTS sync_reported (item TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (item, member))",
    "CREATE TABLE IF NOT EXISTS sync_setting (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
URGENT = {"folder_missing", "many_files_gone", "sync_conflicts", "late_edits"}  # repeated until settled
SHOWN = 5                  # names listed per group; the rest is a count
MAX_ITEMS = 12             # decisions reported at once
SEARCH_DEPTH = 3           # folder levels searched for a moved folder
SEARCH_FOLDERS = 3000
VAULT_FILES = 20_000
NOTE_BYTES = 2_000_000
COURSES = "01 Projects"
INBOXES = {"00 inbox", "finenotes inbox"}  # new notes wait here until they are filed
UNINDEXED = {"90 templates", "99 archive", "99 attachments", "research and learn"}  # on purpose
ROOT_NOTES = {"home.md"}
STUDY_SUFFIXES = {".md", ".pdf", ".docx", ".pptx", ".odt", ".tex", ".html", ".txt"}
LINK = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
CODE = re.compile(r"^(```|~~~).*?^\1[^\n]*$|`[^`\n]*`|%%.*?%%", re.S | re.M)


def _names(values):
    values = sorted(values)
    shown = values[:SHOWN]
    return shown + [f"and {len(values) - SHOWN} more"] if len(values) > SHOWN else shown


def _item(kind, subject, members, detail, action):
    key = hashlib.sha256(f"{kind}\0{subject}".encode("utf-8")).hexdigest()[:8]
    return {"id": key, "kind": kind, "subject": subject, "members": set(members), "detail": detail, "action": action}


# --- moved folders -----------------------------------------------------------------------------

def _folders(bases):
    """Folders near the places the user already keeps material, nearest first."""
    seen, level = set(), [base for base in bases if base.is_dir()]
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
                if name.startswith(".") or name.casefold() in paths.HARD_DIRS or child in seen:
                    continue
                if len(seen) >= SEARCH_FOLDERS:
                    return
                seen.add(child)
                yield Path(child)
                following.append(Path(child))
        level = following


def _find_moved(db, source, sources):
    """The folder's new place when its identity proves it, and look-alikes to ask about."""
    old = Path(source["root"])
    if not Path(old.anchor).exists():
        return None, []  # the whole drive is absent: wait for it
    bases = []
    for base in (next((parent for parent in old.parents if parent.is_dir()), None),
                 *(Path(other["root"]).parent for other in sources)):
        if base is not None and base not in bases:
            bases.append(base)
    taken = {Path(other["root"]) for other in sources}
    similar = []
    for folder in _folders(bases):
        if folder in taken:
            continue
        share, known = store.content_match(db, source["id"], folder, sample=12)
        if source.get("identity") and store.folder_identity(folder) == source["identity"] \
                and (share is None or share >= 0.5):
            return folder, []
        if share is not None and share >= 0.8 and known >= 3 and len(similar) < SHOWN:
            similar.append(str(folder))  # could be a backup copy, so the user decides
    return None, similar


# --- the vault ---------------------------------------------------------------------------------

def _vault_of(path):
    return next((folder for folder in (path, *path.parents) if (folder / ".obsidian").is_dir()), None)


def _vault_files(vault):
    """Every user file in the vault as a relative path, without hidden, system and FineNotes page files."""
    found, pending = [], [vault]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            continue
        notebook = any(entry.name.casefold().endswith(".notebook.md") for entry in entries)
        for entry in entries:
            name = entry.name.casefold()
            if name.startswith(".") or (notebook and name == "pages"):
                continue
            if entry.is_dir(follow_symlinks=False):
                if name not in paths.HARD_DIRS:
                    pending.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                found.append(Path(entry.path).relative_to(vault).as_posix())
                if len(found) >= VAULT_FILES:
                    return found
    return found


def _conflict(name):
    return fnmatch.fnmatchcase(name.casefold(), "*.sync-conflict-*")


def _broken_links(vault, files):
    """Links in the user's notes whose target no longer exists anywhere in the vault."""
    if len(files) >= VAULT_FILES:
        return set()  # the listing is incomplete, so a missing target proves nothing
    known = set()
    for relative in files:
        parts = relative.casefold().split("/")
        for start in range(len(parts)):
            tail = "/".join(parts[start:])
            known.add(tail)
            known.add(tail.removesuffix(".md"))
    broken = set()
    for relative in files:
        name = relative.rsplit("/", 1)[-1]
        if not name.casefold().endswith(".md") or relative.split("/")[0].casefold() in UNINDEXED or _conflict(name):
            continue
        file = vault / relative
        try:
            if file.stat().st_size > NOTE_BYTES:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in LINK.finditer(CODE.sub(" ", text)):
            written = re.split(r"\\?\||#", match[1], maxsplit=1)[0].strip()
            target = written.strip("/").casefold()
            while target.startswith(("../", "./")):
                target = target.split("/", 1)[1]
            if target and target not in known:
                broken.add(f"{relative} -> {written}")
    return broken


def _inspect_vault(vault, sources):
    files = _vault_files(vault)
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
        elif len(parts) == 1:
            if top not in ROOT_NOTES:
                loose.add(relative)
        elif top in INBOXES or (top == COURSES.casefold() and len(parts) == 2):
            loose.add(relative)
        elif top == COURSES.casefold():
            unattached.add(parts[1])
        else:
            areas.add(parts[0])
    items = []
    if unattached:
        items.append(_item("vault_folder_not_attached", COURSES, unattached,
                           "These courses or projects in the vault are not attached.",
                           "Ask for the folder with the original files. Attach it and the vault folder with "
                           "`kag sources add` under one ID."))
    if loose:
        items.append(_item("unfiled_notes", "vault", loose, "These notes are outside every course, project and topic.",
                           "Find where each belongs (references/vault-structure.md) and propose the moves."))
    if areas:
        items.append(_item("vault_areas_not_indexed", "vault", areas, "Notes in these vault folders are not searchable.",
                           "Attach each with `kag sources add PATH --scope knowledge --id ID`, or accept."))
    if conflicts:
        items.append(_item("sync_conflicts", "vault", conflicts, "Two devices changed the same file.",
                           "Compare both versions with the user, keep the right one, then remove the conflict copy."))
    broken = _broken_links(vault, files)
    if broken:
        items.append(_item("broken_links", "vault", broken, "Notes link to something that was moved, renamed or deleted.",
                           "Repair links whose new target is certain. Ask about the rest."))
    return items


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
                           "Ask which folder holds the original files, then use `kag sources add`."))
    if no_vault:
        items.append(_item("no_vault_folder", "courses and projects", no_vault,
                           "These are searchable but have no folder and main note in the vault.",
                           "Offer to create one from the Course or Project template, or accept."))
    return items


# --- the index ---------------------------------------------------------------------------------

def _inspect_index(db, names, result, similar):
    items = []
    for entry in result["unavailable"]:
        places = similar.get(entry["source"])
        items.append(_item("folder_missing", entry["root"], [entry["root"]],
                           f"The folder of {entry['scope']} is gone. Its index is kept."
                           + (f" Similar folders: {', '.join(places)}." if places else ""),
                           f"Ask if it was moved, disconnected or deleted. Then `kag sources relocate {entry['source']} "
                           f"NEW_PATH`, wait, or `kag sources remove {entry['source']}`."))
    for entry in result["held_removals"]:
        share = f"{entry['missing']} of {entry['known']} files"
        items.append(_item("many_files_gone", entry["root"], [share],
                           f"{share} of {entry['scope']} disappeared at once. They are still in the index.",
                           f"Ask if that was intended. If so, `sync --confirm-removals {entry['source']}`."))
    unreadable = [f"{names[row['source']]}: {row['relpath']}" for row in
                  db.execute("SELECT source, relpath FROM document WHERE status = 'error'")]
    if unreadable:
        items.append(_item("unreadable_files", "index", unreadable, "These files could not be read.",
                           "Check `kag status` for missing tools. The file may also be damaged."))
    waiting = {}
    for row in db.execute("SELECT s.scope_id, d.relpath, count(*) AS pages FROM page p "
                          "JOIN document d ON d.id = p.document JOIN source s ON s.id = d.source "
                          "WHERE p.needs_transcription = 1 GROUP BY d.id"):
        waiting.setdefault(row["scope_id"], {})[row["relpath"]] = row["pages"]
    if waiting:
        pages = ", ".join(f"{scope} {sum(documents.values())}" for scope, documents in sorted(waiting.items()))
        items.append(_item("pages_to_transcribe", "index",
                           [f"{scope}: {relpath}" for scope, documents in waiting.items() for relpath in documents],
                           f"Scanned or handwritten pages are not searchable yet ({pages}).",
                           "Offer `kag transcribe next --scope-id ID`. It uses the model, so ask first."))
    return items


def _changes(events, names):
    """Group raw events by course or project, and pair a vanished file with its new place."""
    vanished, moved, paired = {}, [], set()
    for index, (kind, _, _, digest) in enumerate(events):
        if kind == "removed" and digest:
            vanished.setdefault(digest, []).append(index)
    for index, (kind, source, relpath, digest) in enumerate(events):
        if kind == "new" and vanished.get(digest):
            origin = vanished[digest].pop(0)
            paired |= {index, origin}
            moved.append(("moved", source, f"{events[origin][2]} -> {relpath}", digest))
    grouped = {}
    for kind, source, relpath, _ in [event for index, event in enumerate(events) if index not in paired] + moved:
        grouped.setdefault(names[source], {}).setdefault(kind, []).append(relpath)
    return {scope: {kind: _names(values) for kind, values in kinds.items()} for scope, kinds in sorted(grouped.items())}


def _vault(db, sources, chosen):
    if chosen is None and store._table_sql(db, "sync_setting"):
        row = db.execute("SELECT value FROM sync_setting WHERE key = 'vault'").fetchone()
        chosen = Path(row[0]) if row and (Path(row[0]) / ".obsidian").is_dir() else None
    return chosen or next(filter(None, (_vault_of(Path(source["root"])) for source in sources)), None)


def _remembered(db, table):
    known = {}
    if store._table_sql(db, table):
        for row in db.execute(f"SELECT item, member FROM {table}"):
            known.setdefault(row["item"], set()).add(row["member"])
    return known


def _accept(kag_db, items, ids):
    """Remember that the user is content with these items, until something new joins them."""
    members = {item["id"]: item["members"] for item in items}
    unknown = sorted(set(ids) - set(members))
    if unknown:
        raise ValueError(f"No open item {', '.join(unknown)}. Run `sync` to list the open items.")
    with store.connect(kag_db, write=True) as db:
        db.executemany("INSERT OR IGNORE INTO sync_accepted VALUES (?, ?, ?)",
                       [(key, member, store._now()) for key in ids for member in members[key]])


def sync(kag_db, profile_db=None, *, vault=None, dry_run=False, confirm_removals=(), accept=(), everything=False,
         state_dir=None):
    """Bring the index in step with the folders and report what needs the user's decision.

    An open item is described once, and again when something joins it. After that it is only
    counted, so a new session costs a few tokens. ``everything`` describes all open items.
    """
    started = time.perf_counter()
    if dry_run and (accept or confirm_removals):
        raise ValueError("--dry-run cannot accept items or confirm removals")
    kag_db = paths.normalize(kag_db)
    if vault is not None:
        vault = paths.normalize(vault)
        if not (vault / ".obsidian").is_dir():
            raise ValueError(f"Not an Obsidian vault: {vault}")
    if not kag_db.exists() and vault is None:
        return {"status": "not_set_up", "action": "Attach the first course or project with `kag sources add`."}
    if not dry_run:
        with store.connect(kag_db, write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            if vault is not None:
                db.execute("INSERT OR REPLACE INTO sync_setting VALUES ('vault', ?)", (str(vault),))

    similar, moves = {}, []
    with store.connect(kag_db) as db:
        sources = store._sources(db)
        for source in sources:
            if store.folder_identity(source["root"]) is None:
                place, similar[source["id"]] = _find_moved(db, source, sources)
                if place:
                    moves.append((source, place))
    if not dry_run:
        for source, place in moves:
            store.relocate_source(kag_db, str(source["id"]), place)

    events = []
    result = store.ingest(kag_db, dry_run=dry_run, events=events, confirm_removals=confirm_removals)
    if events and not dry_run and profile_db and Path(profile_db).exists():
        knowledge.link(kag_db, profile_db)

    with store.connect(kag_db) as db:
        sources = store._sources(db)
        names = {source["id"]: source["scope_id"] for source in sources}
        vault = _vault(db, sources, vault)
        found = {source["id"] for source, _ in moves}
        result["unavailable"] = [entry for entry in result["unavailable"] if entry["source"] not in found]
        items = _inspect_index(db, names, result, similar) + _inspect_scopes(sources, vault)
        if vault:
            items += _inspect_vault(vault, sources)
            from runtime.workspace import filing

            if late := filing.late_edits(vault, state_dir or filing.DEFAULT_STATE):
                members = [f"{receipt}: {relative}" for receipt, files in late.items() for relative in files]
                items.insert(0, _item("late_edits", "vault", members, "A filed note has files at its old place again.",
                                      "Use `file reunite ID` for the filing receipt shown. Review any files it leaves."))
    if accept:
        _accept(kag_db, items, accept)
    with store.connect(kag_db) as db:
        accepted, reported = _remembered(db, "sync_accepted"), _remembered(db, "sync_reported")

    attention, waiting, current = [], {}, []
    for item in items:
        members = item.pop("members")
        current += [(item["id"], member) for member in members]
        if item["kind"] != "late_edits":
            members = members - accepted.get(item["id"], set())
        fresh = members - reported.get(item["id"], set())
        if not members:
            continue
        if everything or item["kind"] in URGENT or fresh:
            attention.append({**item, "names": _names(members if everything or item["kind"] in URGENT else fresh)})
        else:
            waiting[item["kind"]] = len(members)
    for item in attention[MAX_ITEMS:]:  # not shown now, so it must not count as reported
        current = [pair for pair in current if pair[0] != item["id"]]
    if not dry_run and set(current) != {(key, member) for key, members in reported.items() for member in members}:
        with store.connect(kag_db, write=True) as db:
            db.execute("DELETE FROM sync_reported")  # a settled item that returns is described again
            db.executemany("INSERT INTO sync_reported VALUES (?, ?)", current)
    changes = _changes(events, names)
    report = {"status": "attention" if attention else "changed" if changes or moves else "clean"}
    if vault:
        report["vault"] = str(vault)
    if moves:
        report["followed_moves"] = [f"{source['root']} -> {place}" for source, place in moves]
    if changes:
        report["changes"] = changes
        if result["protected_names"]:
            report["skipped_credential_names"] = _names(result["protected_names"])
    if attention:
        report["attention"] = attention[:MAX_ITEMS]
        if len(attention) > MAX_ITEMS:
            report["more_attention"] = len(attention) - MAX_ITEMS
    if waiting:
        report["still_open"] = waiting
    if dry_run:
        report["dry_run"] = True
    report["seconds"] = round(time.perf_counter() - started, 1)
    return report
