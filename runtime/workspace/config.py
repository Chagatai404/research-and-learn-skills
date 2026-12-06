"""Scoped merges for the observed Obsidian settings formats."""

import json
import os
import platform
import re
import subprocess
import time
from pathlib import Path

from runtime.contracts import GENERATED_ROOT, PROPERTY_TYPES
from . import cli, vault

REQUIRED_PLUGINS = (
    "file-explorer", "global-search", "switcher", "graph", "canvas", "bases",
    "properties", "backlink", "outgoing-link", "bookmarks", "outline", "workspaces",
    "file-recovery",
)
HOME = f"{GENERATED_ROOT}/Home.md"
GRAPH_FILTER = (f'path:"{GENERATED_ROOT}/" [rl_graph_visible:true] '
                f'-path:"{GENERATED_ROOT}/Learning/Sessions/" -file:".rl-conflict.md"')
COLORS = (
    ("[rl_frontier:true]", 0xC59B51),
    ("[rl_kind:goal]", 0xD4AE65),
    ("[rl_kind:concept]", 0x699D85),
    ("[rl_kind:capability]", 0x7599BF),
    ("[rl_kind:research_project]", 0xA18BC5),
)
SYNC_PLUGINS = {"obsidian-livesync", "remotely-save", "remotely-secure", "obsidian-git", "livesync-webclip"}
LAYOUT_CHECKLIST = [
    "Open Home with File explorer on the left and Outline, Backlinks and local graph on the right. "
    "In Manage workspace layouts, save R&L — Home.",
    "Open the current worksheet or session and the goal Canvas in tabs. In Manage workspace layouts, "
    "save R&L — Learning.",
    "Open the current research decision and tasks or the Research Base. In Manage workspace layouts, "
    "save R&L — Research.",
    "Load each layout once and confirm the tabs and panes. On each tablet, bookmark Home, the active "
    "worksheet and the course index and open FineNotes in a single pane.",
]


def app_running():
    """Return None if the detector cannot establish the app state."""
    if os.name == "nt":
        return _windows_running("tasklist")
    if "microsoft" in platform.release().casefold():
        # An open Windows app can write a vault mounted in WSL.
        windows = _windows_running("tasklist.exe")
        if windows is not False:
            return windows
    result = _process_probe(["pgrep", "-ix", "obsidian"])
    return {0: True, 1: False}.get(result.returncode) if result else None


def _process_probe(command):
    try:
        return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _windows_running(binary):
    result = _process_probe([binary, "/FI", "IMAGENAME eq Obsidian.exe", "/FO", "CSV", "/NH"])
    if result is None or result.returncode or not result.stdout.strip():
        return None
    return any(line.lower().startswith('"obsidian.exe",') for line in result.stdout.splitlines())


def require_closed():
    running = app_running()
    if running is not False:
        reason = "Obsidian is running" if running else "Obsidian process state could not be verified"
        raise ValueError(f"{reason}. Close Obsidian and rerun to apply vault configuration.")


def load(raw, default):
    return json.loads(raw) if raw is not None else default


def mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"Unsupported {label} format; expected a JSON object")
    return value


def array(value, label):
    if not isinstance(value, list):
        raise ValueError(f"Unsupported {label} format; expected a JSON array")
    return value


def _hash(value):
    return vault.digest(vault.json_bytes(value))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key in configuration")
        result[key] = value
    return result


def undo_keys(name, current, backup, keys):
    """Restore only recorded settings when both sides match their receipt hashes."""
    if current is None or not isinstance(keys, dict) or not keys:
        raise ValueError("Missing current configuration or receipt keys")
    value = mapping(json.loads(current, object_pairs_hook=_unique_object), name)
    original = (mapping(json.loads(backup, object_pairs_hook=_unique_object), name)
                if backup is not None else {})
    allowed = {
        "core-plugins.json": REQUIRED_PLUGINS,
        "bookmarks.json": {"items"},
        "graph.json": {"colorGroups", "search", "showTags", "showAttachments", "hideUnresolved", "showOrphans"},
        "types.json": {"types." + key for key in PROPERTY_TYPES},
    }
    target, source = value, original
    if name == "types.json":
        target = mapping(value.setdefault("types", {}), "property types")
        source = mapping(original.get("types", {}), "backed-up property types")
    for key, hashes in keys.items():
        if key not in allowed.get(name, ()) or not isinstance(hashes, dict):
            raise ValueError(f"Unsupported receipt key {key}")
        field = key.removeprefix("types.") if name == "types.json" else key
        before = _hash(source[field]) if field in source else None
        after = _hash(target[field]) if field in target else None
        if hashes != {"before": before, "after": after}:
            raise ValueError(f"Configuration key {key} differs from receipt")
        if field in source:
            target[field] = source[field]
        else:
            target.pop(field, None)
    if name == "types.json" and not target and "types" not in original:
        del value["types"]
    merged = vault.json_bytes(value)
    return backup if merged == vault.json_bytes(original) else merged


def stage(changes, folder, graph_filter=False):
    if folder is None:
        changes.diagnostics.append("No Obsidian config folder found. Open the vault in Obsidian once, "
                                   "then close the app and run configure-obsidian.")
        return
    changes.diagnostics.extend(LAYOUT_CHECKLIST)
    try:
        require_closed()
    except ValueError as error:
        changes.diagnostics.append(str(error))
        if changes.apply:
            changes.refuse(folder.name, str(error))
            return

    for name, merge in (
        ("core-plugins.json", _core), ("types.json", _types),
        ("graph.json", lambda value, keys, report: _graph(value, keys, graph_filter)),
        ("bookmarks.json", _bookmarks),
    ):
        relative = f"{folder.name}/{name}"
        before = changes.read(relative)
        try:
            value = load(before, {})
            keys = {}
            merge(value, keys, changes)
            if keys:
                changes.stage(relative, before, vault.json_bytes(value), keys=keys, config=True)
        except ValueError as error:
            changes.refuse(relative, str(error))


def assign(value, key, new, keys, prefix=""):
    if key not in value or value[key] != new:
        keys[prefix + key] = {"before": _hash(value[key]) if key in value else None, "after": _hash(new)}
        value[key] = new


def _core(value, keys, changes):
    if isinstance(value, list):
        for plugin in REQUIRED_PLUGINS:
            if plugin not in value:
                value.append(plugin)
                keys[plugin] = {"before": None, "after": _hash(True)}
    else:
        mapping(value, "core plugins")
        for plugin in REQUIRED_PLUGINS:
            assign(value, plugin, True, keys)


def _types(value, keys, changes):
    props = mapping(mapping(value, "properties").get("types", {}), "property types")
    for key, kind in PROPERTY_TYPES.items():
        if key not in props:
            assign(props, key, kind, keys, "types.")
        elif props[key] != kind:
            changes.diagnostics.append(f"Property type collision for {key}: "
                                       f"found {props[key]!r}, expected {kind!r}.")
    value["types"] = props


def _graph(value, keys, graph_filter):
    mapping(value, "graph settings")
    groups = array(value.get("colorGroups", []), "graph color groups")
    known = {group.get("query") for group in groups if isinstance(group, dict)}
    additions = [{"query": query, "color": {"a": 1, "rgb": rgb}}
                 for query, rgb in COLORS if query not in known]
    if additions:
        assign(value, "colorGroups", groups + additions, keys)
    if graph_filter:
        for key, setting in {"search": GRAPH_FILTER, "showTags": False, "showAttachments": False,
                             "hideUnresolved": True, "showOrphans": False}.items():
            assign(value, key, setting, keys)


def _has_home(items):
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "file" and item.get("path") == HOME and not item.get("subpath"):
            return True
        if isinstance(item.get("items"), list) and _has_home(item["items"]):
            return True
    return False


def _bookmarks(value, keys, changes):
    items = array(mapping(value, "bookmarks").get("items", []), "bookmark items")
    if not _has_home(items):
        item = {"type": "file", "ctime": time.time_ns() // 1_000_000, "path": HOME, "title": "Research & Learn"}
        assign(value, "items", items + [item], keys)


def _asar_version():
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    versions = []
    for path in (Path(appdata) / "obsidian").glob("obsidian-*.asar"):
        match = re.fullmatch(r"obsidian-(\d+(?:\.\d+)+)\.asar", path.name)
        if match:
            versions.append(tuple(map(int, match[1].split("."))))
    return ".".join(map(str, max(versions))) if versions else None


def inspect(root):
    folder = vault.config_folder(root)
    running = app_running()
    probe = (cli.run(root, "version") if running else
             {"enabled": None if cli.executable() else False, "output": "",
              "diagnostic": "CLI was not probed while Obsidian was closed or process state was unknown"})
    version = re.search(r"\b\d+\.\d+(?:\.\d+)+\b", probe["output"])
    diagnostics = [probe["diagnostic"]] if probe["diagnostic"] else []

    def read_json(name, default):
        if folder is not None:
            try:
                return load(vault.read(vault.within(root, f"{folder.name}/{name}")), default)
            except (OSError, ValueError) as error:
                diagnostics.append(str(error))
        return default

    core = read_json("core-plugins.json", {})
    community = read_json("community-plugins.json", [])
    fine = read_json("plugins/finenotes/manifest.json", None)

    def enabled(plugin):
        if isinstance(core, dict):
            return core.get(plugin)
        if isinstance(core, list):
            return plugin in core
        return None

    return {"vault": str(root), "config_folder": str(folder) if folder else None,
            "generated_root": str(root / GENERATED_ROOT), "app_running": running,
            "app_version": version[0] if version else _asar_version(), "cli_enabled": probe["enabled"],
            "core_plugins": {plugin: enabled(plugin) for plugin in REQUIRED_PLUGINS},
            "finenotes": {"installed": isinstance(fine, dict),
                          "version": fine.get("version") if isinstance(fine, dict) else None},
            "sync": {"core": enabled("sync"), "community": sorted(SYNC_PLUGINS.intersection(
                item for item in community if isinstance(item, str))) if isinstance(community, list) else []},
            "diagnostics": diagnostics, "workspace_checklist": LAYOUT_CHECKLIST}
