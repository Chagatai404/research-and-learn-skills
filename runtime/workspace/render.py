"""Render a ProjectionModel into native Obsidian files."""

import html
import json
import re
from pathlib import PurePosixPath

from runtime.contracts import CONTRACT_VERSION, GENERATED_ROOT, NOTE_KINDS, PROPERTY_TYPES, sha256_text

from . import vault as pathsafety
from . import views
from .receipts import Changes, matches_receipt

HOME = f"{GENERATED_ROOT}/Home.md"
HELP = f"{GENERATED_ROOT}/Help.md"
FOOTER = "\n\n<small>Research & Learn — an open-source project by Ilimni · https://ilimni.io</small>\n"

PROPS = re.compile(
    r"(?m)^# rl:properties ([0-9a-f]{64})\r?\n(.*?)^# /rl:properties(?=\r?$)", re.S
)
BODY = re.compile(
    r"(?m)^<!-- rl:body ([0-9a-f]{64}) -->\r?\n(.*?)^<!-- /rl:body -->(?=\r?$)", re.S
)
FRONTMATTER = re.compile(r"\A(?:\ufeff)?---\r?\n(.*?)^---(?=\r?$)", re.S | re.M)


def _clean(value):
    # Keep untrusted display strings on one line, outside Markdown/wiki syntax.
    value = " ".join(str(value).split())
    value = html.escape(value, quote=False)
    for char in '[]|*_' + chr(96):
        value = value.replace(char, f"&#{ord(char)};")
    return value


def _link(path, title=None):
    if not title:
        title = PurePosixPath(path).stem
    return f"[[{path}|{_clean(title)}]]"


def _relative_link(path):
    if not isinstance(path, str) or any(char in path for char in "[]#|^"):
        return None
    return path.replace("\\", "/")


def _existing(root, path, note_only=False):
    relative = _relative_link(path)
    if relative and (not note_only or relative.lower().endswith(".md")):
        try:
            if pathsafety.within(root, relative).is_file():
                return relative
        except ValueError:
            pass
    return None


def _slug(value, default):
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:54].rstrip("-") or default


def _component(value):
    if re.fullmatch(r"[a-z0-9_-]{1,64}", value) and not pathsafety.DEVICES.match(value):
        return value
    return f"{_slug(value, 'item')[:32]}-{sha256_text(value)[:16]}"


def _note_path(entry, collection):
    item = _component(entry["id"])
    title = _slug(entry.get("title") or entry["id"], "note")
    kind = entry["kind"]
    if collection == "sessions":
        return f"{GENERATED_ROOT}/Learning/Sessions/{item}/Session.md"
    if kind in {"research_project", "research_task", "evidence"}:
        project = _component((entry.get("goal") or [entry["id"]])[0]) if kind != "research_project" else item
        name = {"research_project": "Index", "research_task": f"Tasks/{title}--{item}",
                "evidence": f"Evidence/{title}--{item}"}[kind]
        return f"{GENERATED_ROOT}/Research/Projects/{project}/{name}.md"
    directory = {"goal": "Goals", "concept": "Knowledge/Concepts", "capability": "Knowledge/Capabilities",
                 "review": "Learning/Reviews"}[kind]
    return f"{GENERATED_ROOT}/{directory}/{title}--{item}.md"


def _serialize_note(properties, body):
    front = "".join(f"{key}: {json.dumps(value, ensure_ascii=False, allow_nan=False)}\n"
                    for key, value in properties.items() if value is not None)
    return _serialize_regions(front, body)


def _serialize_regions(front, body):
    return (f"---\n# rl:properties {sha256_text(front)}\n{front}# /rl:properties\n---\n\n"
            f"<!-- rl:body {sha256_text(body)} -->\n{body}<!-- /rl:body -->\n").encode()


def _merge_note(before, proposed):
    source = before.decode("utf-8")
    target = proposed.decode("utf-8")
    front = FRONTMATTER.match(source)
    regions = list(PROPS.finditer(source)), list(BODY.finditer(source))
    if not front or any(len(matches) != 1 for matches in regions):
        raise ValueError("Managed region markers missing or ambiguous")
    properties, body = (matches[0] for matches in regions)
    if not (front.start(1) <= properties.start() < properties.end() <= front.end(1)
            and front.end() <= body.start()):
        raise ValueError("Managed regions are outside their expected locations")
    for region in (properties, body):
        if sha256_text(region[2].replace("\r\n", "\n")) != region[1]:
            raise ValueError("Managed region was edited")
    if _identity(properties[2]) != _identity(PROPS.search(target)[2]):
        raise ValueError("The existing managed note belongs to a different projection entry")
    outside = source[front.start(1):properties.start()] + source[properties.end():front.end(1)]
    if re.search(r"""(?m)^['"]?rl_[A-Za-z_]+['"]?[ \t]*:""", outside):
        raise ValueError("Reserved properties also appear outside the managed region")
    crlf = "\r\n" in source
    for region, pattern in ((body, BODY), (properties, PROPS)):
        updated = pattern.search(target)[0]
        if crlf:
            updated = updated.replace("\n", "\r\n")
        source = source[:region.start()] + updated + source[region.end():]
    return source.encode()


def _identity(properties):
    match = re.search(r"(?m)^rl_id: (.+)$", properties)
    return json.loads(match[1]) if match else None


def _reuse_renamed(root, previous, item):
    path = pathsafety.generated_path(root, previous)
    if path.exists():
        return previous
    for candidate in sorted(path.parent.glob("*.md")):
        relative = candidate.relative_to(root).as_posix()
        if not _relative_link(relative) or relative.endswith(".rl-conflict.md"):
            continue
        try:
            raw = pathsafety.read(pathsafety.generated_path(root, relative))
            region = PROPS.search(raw.decode("utf-8")) if raw is not None else None
            if region and _identity(region[2]) == item:
                return relative
        except ValueError:
            continue
    return previous


def _stage(changes, path, proposed):
    pathsafety.generated_path(changes.root, path)
    _stage_edit(changes, path, changes.read(path), proposed)


def _stage_edit(changes, path, before, proposed):
    if before is not None:
        try:
            if path.endswith(".md"):
                proposed = _merge_note(before, proposed)
            elif not matches_receipt(path, before, changes.hashes.get(path)):
                raise ValueError("Derived view was edited or has no ownership receipt")
        except ValueError as error:
            changes.refuse(path, str(error))
            conflict = path.removesuffix(".md") + ".rl-conflict.md"
            prior = changes.read(conflict)
            if prior is None or changes.hashes.get(conflict) == pathsafety.digest(prior):
                if not path.endswith(".md"):
                    language = "json" if path.endswith(".canvas") else "yaml"
                    fence = chr(96) * 3
                    proposed = (f"{fence}{language}\n".encode() + proposed + f"{fence}\n".encode())
                changes.stage(conflict, prior, proposed)
            else:
                changes.refuse(conflict, "Existing conflict proposal has user edits")
            return
    changes.stage(path, before, proposed)


def _retired_note(item, before):
    source = before.decode("utf-8", errors="replace").replace("\r\n", "\n")
    properties = PROPS.search(source)
    front = properties[2] if properties else ""
    # Keep the prior generated metadata. Force the identity check against the manifest ID.
    for key, value in (("rl_id", json.dumps(item, ensure_ascii=False)),
                       ("rl_state", '"historical"'), ("rl_frontier", "false")):
        field = f"{key}: {value}\n"
        front, replaced = re.subn(rf"(?m)^{key}: [^\n]*\n", lambda match: field, front)
        if not replaced:
            front += field
    body = BODY.search(source)
    title = re.match(r"^# [^\n]+", body[2]) if body else None
    heading = title[0] if title else f"# {_clean(item)}"
    return _serialize_regions(front, f"{heading}\n\nNo longer on an active route\n")


def _retire_notes(changes, entries):
    retired = {}
    for item in sorted(changes.identities.keys() - entries.keys()):
        path = _reuse_renamed(changes.root, changes.identities[item], item)
        before = changes.read(path)
        if before is not None:
            _stage_edit(changes, path, before, _retired_note(item, before))
            retired[item] = path
    return retired


def _locate(model, changes):
    paths, entries, generated = {}, {}, {}
    for collection in ("goals", "nodes", "sessions", "reviews", "research"):
        for entry in model.get(collection, []):
            item, kind = entry["id"], entry["kind"]
            if kind not in NOTE_KINDS:
                if kind == "task":
                    entry = dict(entry, kind="research_task")
                    kind = entry["kind"]
                else:
                    raise ValueError(f"Unsupported projection note kind: {kind}")
            if item in entries:
                continue
            entries[item] = entry
            adopted = _existing(changes.root, entry.get("path"), note_only=True)
            if adopted:
                paths[item] = adopted
                continue
            if entry.get("path"):
                changes.diagnostics.append(f"Adopted note for {item} is unavailable: {entry['path']}")
                continue
            if kind in {"concept", "capability"} and not entry.get("graph_visible"):
                continue
            previous = changes.identities.get(item)
            path = (_reuse_renamed(changes.root, previous, item) if previous
                    else _note_path(entry, collection))
            if collection == "sessions":
                for artifact in entry.get("links", []):
                    artifact = _relative_link(artifact)
                    if artifact and re.fullmatch(re.escape(GENERATED_ROOT) + r"/Learning/Sessions/[^/]+/Session\.md",
                                                 artifact):
                        path = artifact
                        break
            pathsafety.generated_path(changes.root, path)
            if path in generated.values():
                raise ValueError(f"Multiple projection entries target {path}")
            paths[item] = generated[item] = path
    return paths, entries, generated


def _entry_note(entry, links, revision):
    props = {f"rl_{key}": entry.get(key) for key in
             ("id", "kind", "state", "goal", "priority", "due", "updated", "revision", "summary")}
    props.update(rl_managed=True, rl_frontier=bool(entry.get("frontier")),
                 rl_graph_visible=bool(entry.get("graph_visible")),
                 rl_requires=[link for item in entry.get("requires", []) if (link := links(item))],
                 rl_source=[links(source) or str(source).replace("[[", "[").replace("]]", "]")
                            for source in entry.get("source", [])])
    if props["rl_revision"] is None:
        props["rl_revision"] = revision
    assert props.keys() <= PROPERTY_TYPES.keys()
    lines = [f"# {_clean(entry.get('title') or entry['id'])}"]
    for key in ("state", "summary", "due"):
        if entry.get(key):
            lines.append(_clean(entry[key]))
    for title, values in (("Goals", entry.get("goal", [])), ("Requirements", entry.get("requires", [])),
                          ("Related files", entry.get("links", []))):
        rows = [link for item in values if item != entry["id"] and (link := links(item))]
        if rows:
            lines.extend((f"## {title}", "\n".join(f"- {link}" for link in dict.fromkeys(rows))))
    if props["rl_source"]:
        lines.extend(("## Sources", "\n".join(f"- {source if source.startswith('[[') else _clean(source)}"
                                             for source in props["rl_source"])))
    return _serialize_note(props, "\n\n".join(lines) + "\n")


def _home(model, entry_link, maps):
    active = [g for g in model.get("goals", []) if g.get("state") == "active"]
    action = model.get("continue") or {}
    fallback = entry_link(active[0]["id"]) if active else _link(HELP, "Set up your first goal")
    action_title = entry_link(action.get("link"), action.get("title"))
    if action_title is None and action:
        action_title = _clean(action.get("title") or "Continue") + (f" · {fallback}" if fallback else "")
    sync = model.get("sync") or {}
    lines = ["# Research & Learn", "", "> [!tip] Continue", f"> {action_title or fallback or _link(HELP)}"]
    if action.get("reason"):
        lines.append(f"> {_clean(action['reason'])}")
    lines.append(f"> Sync observation: {_clean(sync.get('state') or 'unknown')}"
                 + (f" · {_clean(sync['observed_at'])}" if sync.get("observed_at") else ""))
    if active:
        lines += ["", "## Active goals", ""]
        for goal in active:
            title = entry_link(goal["id"]) or _clean(goal.get("title") or goal["id"])
            graph = f" · {_link(maps[goal['id']], 'Route Canvas')}" if goal["id"] in maps else ""
            reason = f" — {_clean(goal['summary'])}" if goal.get("summary") else ""
            lines.append(f"- {title}{graph}{reason}")
    else:
        lines += ["", "Add an active learning or research goal to see your next step here."]
    for name, key, base in (("Due reviews", "reviews", "Reviews"), ("Recent sessions", "sessions", "Sessions"),
                            ("Current research", "research", "Research")):
        items = model.get(key, [])
        if key == "reviews":
            items = [entry for entry in items if entry.get("state") == "due"]
        elif key == "sessions":
            items = sorted(items, key=lambda entry: entry.get("updated") or "", reverse=True)
            for entry in items:
                if entry.get("state") in {"planned", "presented", "draft"}:
                    worksheet = next((link for path in entry.get("links", []) if path.lower().endswith(".pdf")
                                      and (link := entry_link(path, "Pending worksheet"))), None)
                    if worksheet:
                        lines += ["", worksheet]
                        break
        elif key == "research":
            items = [entry for entry in items if entry.get("state") not in {"closed", "cancelled", "decided"}]
        lines += ["", f"## {name}", ""]
        for item in items[:5]:
            title = entry_link(item["id"]) or _clean(item.get("title") or item["id"])
            reason = item.get("due") or item.get("summary")
            lines.append(f"- {title}" + (f" — {_clean(reason)}" if reason else ""))
        lines.append(_link(f"{GENERATED_ROOT}/Views/{base}.base", f"Open {base}"))
    knowledge = _link(f"{GENERATED_ROOT}/Views/Knowledge.base", "Knowledge")
    frontier = _link(f"{GENERATED_ROOT}/Views/Frontier.base", "Frontier")
    lines += ["", f"{knowledge} · {frontier} · {_link(HELP)}", "",
              "Last projection: " + _clean(model.get("generated_at") or "pending")]
    return "\n".join(lines) + FOOTER


def stage(changes, model, *, derived_only=False):
    if model.get("contract") != CONTRACT_VERSION:
        raise ValueError(f"Expected projection contract {CONTRACT_VERSION}")
    paths, entries, generated = _locate(model, changes)
    revision = model.get("graph_revision", 0)
    active = {goal["id"] for goal in model.get("goals", []) if goal.get("state") == "active"}
    routes = {route["goal"]: route for route in model.get("routes", []) if route["goal"] in active}
    for goal in sorted(active):
        routes.setdefault(goal, {"goal": goal})
    maps = {goal: f"{GENERATED_ROOT}/Maps/{_component(goal)}.canvas" for goal in routes}
    planned = {HOME, HELP, *generated.values(), *maps.values(), *(path for path, _ in views.base_files())}

    def link(item, title=None):
        if item is None:
            return None
        path = paths.get(item)
        if path:
            title = title or entries[item].get("title")
        else:
            candidate = _relative_link(item)
            path = candidate if candidate in planned else _existing(changes.root, candidate)
        if path in generated.values() and derived_only and not _existing(changes.root, path):
            return None
        return _link(path, title) if path else None

    if not derived_only:
        for item, path in generated.items():
            _stage(changes, path, _entry_note(entries[item], link, revision))
        retired = _retire_notes(changes, entries)
        changes.metadata.update(projection=model, identities=retired | generated)
    _stage(changes, HOME, _serialize_note(
        {"rl_id": "rl-home", "rl_managed": True, "rl_revision": revision}, _home(model, link, maps)))
    _stage(changes, HELP, _serialize_note({"rl_id": "rl-help", "rl_managed": True},
        "# Workspace help\n\n"
        f"Open {_link(HOME)} and follow Continue. Return to Home after completing a session.\n\n"
        "Use the goal Canvas to inspect prerequisites and the Frontier and Reviews tables to find work. "
        "Record assessments in the learning workflow so the next projection reflects your progress.\n\n"
        "On tablets, bookmark Home and open the worksheet in FineNotes. "
        "When Bases is unavailable, use the links and lists on Home.\n"))
    for path, content in views.base_files():
        _stage(changes, path, content)
    canvas_paths = {item: path for item, path in paths.items()
                    if item not in generated or not derived_only or _existing(changes.root, path)}
    for goal, route in routes.items():
        _stage(changes, maps[goal], views.canvas(route, canvas_paths, entries, _link, _clean))
    previous_maps = {path for path, hash_value in changes.hashes.items()
                     if hash_value and path.startswith(f"{GENERATED_ROOT}/Maps/") and path.endswith(".canvas")}
    for path in sorted(previous_maps - set(maps.values())):
        pathsafety.generated_path(changes.root, path)
        before = changes.read(path)
        if before is None:
            changes.refuse(path, "Previously managed Canvas is missing")
            continue
        _stage_edit(changes, path, before, views.closed_canvas(path))


def render(projection, vault, state_dir, apply=False):
    with Changes(pathsafety.vault_root(vault), state_dir, "project", apply) as changes:
        stage(changes, projection)
        return changes.finish()
