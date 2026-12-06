"""Native Base tables and JSON Canvas 1.0 route maps."""

import json
from collections import defaultdict

from runtime.contracts import GENERATED_ROOT, sha256_text

from .vault import json_bytes


def _base_scalar(value):
    # Our view names and expressions are plain YAML scalars unless they
    # start with a flow sequence or tag indicator.
    if value.startswith(("[", "!")):
        return "'" + value.replace("'", "''") + "'"
    return value


def base_files():
    """Filters, views and columns follow https://obsidian.md/help/bases/syntax."""
    tables = {
        "Goals": (["goal"], ["rl_state", "rl_summary", "rl_updated"], "rl_updated", "DESC",
                  {"Active goals": 'note.rl_state == "active"', "Goal history": 'note.rl_state != "active"'}),
        "Frontier": (["concept", "capability", "research_task"],
                     ["rl_priority", "rl_state", "rl_goal", "rl_summary"], "rl_priority", "DESC",
                     {"Ready frontier": "note.rl_frontier == true"}),
        "Reviews": (["review"], ["rl_due", "rl_state", "rl_goal", "rl_summary"], "rl_due", "ASC",
                    {"Due reviews": 'note.rl_state == "due"', "Other reviews": 'note.rl_state != "due"'}),
        "Sessions": (["session"], ["rl_updated", "rl_state", "rl_goal", "file.links"], "rl_updated", "DESC",
                     {"Active sessions": '["planned","presented","draft"].contains(note.rl_state)',
                      "Submitted": '["submitted","assessment_proposed","needs_clarification"].contains(note.rl_state)',
                      "Assessed": '["committed","projected"].contains(note.rl_state)',
                      "Archived": '["closed","archived","historical"].contains(note.rl_state)'}),
        "Research": (["research_project", "research_task", "evidence"],
                     ["rl_kind", "rl_state", "rl_goal", "rl_summary", "rl_updated", "file.links"], "rl_updated", "DESC",
                     {"Open work": '!["accepted","rejected","inconclusive","closed","decided","cancelled","historical"].contains(note.rl_state)',
                      "Outcomes": '["accepted","rejected","inconclusive","closed","decided","cancelled","historical"].contains(note.rl_state)'}),
        "Knowledge": (["concept", "capability"], ["rl_kind", "rl_state", "rl_source"], "file.name", "ASC",
                      {"Knowledge": None}),
    }
    for name, (kinds, columns, key, direction, views) in tables.items():
        scope = ['file.ext == "md"', f'file.inFolder("{GENERATED_ROOT}")', "note.rl_managed == true",
                 '!file.path.endsWith(".rl-conflict.md")',
                 f"{json.dumps(kinds)}.contains(note.rl_kind)"]
        lines = ["filters:", "  and:", *(f"    - {_base_scalar(expr)}" for expr in scope), "views:"]
        order = ["file.name", *columns]
        for label, condition in views.items():
            lines += ["  - type: table", f"    name: {_base_scalar(label)}"]
            if condition:
                lines.append(f"    filters: {_base_scalar(condition)}")
            lines += ["    order:", *(f"      - {column}" for column in order), "    sort:"]
            lines += [f"      - property: {key}", f"        direction: {direction}"]
            if key != "file.name":
                lines += ["      - property: file.name", "        direction: ASC"]
        yield f"{GENERATED_ROOT}/Views/{name}.base", ("\n".join(lines) + "\n").encode()


def canvas(route, paths, items, link, text):
    """Lay out prerequisite layers left to right using stable graph identities."""
    goal = route["goal"]
    layers = [[item for item in sorted(set(layer)) if item != goal]
              for layer in route.get("layers", [])]
    placements = {item: column for column, layer in reversed(list(enumerate(layers))) for item in layer}
    placements[goal] = len(layers)
    visible = sorted(placements, key=lambda item: (placements[item], item))
    requirements = set(items.get(goal, {}).get("requires", []))
    priority = sorted((item for item in placements if item != goal),
                      key=lambda item: (item not in requirements,
                                        not items.get(item, {}).get("frontier"),
                                        -placements[item], item))
    selected = set(priority[:58]) | {goal}
    rows = defaultdict(int)
    nodes = []
    ids = {}
    for item in visible:
        if item not in selected:
            continue
        column = placements[item]
        key = ids[item] = sha256_text(f"node:{item}")[:24]
        node = {"id": key, "x": column * 420, "y": rows[column] * 240,
                "width": 340, "height": 180}
        rows[column] += 1
        entry = items.get(item, {})
        if item in paths:
            node.update(type="file", file=paths[item])
        else:
            node.update(type="text", text=text(entry.get("title") or item) + "\n\n"
                        + text(entry.get("summary") or entry.get("state") or ""))
        if entry.get("frontier"):
            node["color"] = "#C59B51"
        nodes.append(node)

    edges = []
    for source, target, label in sorted({tuple(edge) for edge in route.get("edges", [])}):
        if source in ids and target in ids:
            edges.append({"id": sha256_text(json.dumps([source, target, label]))[:24],
                          "fromNode": ids[source], "fromSide": "right", "toNode": ids[target],
                          "toSide": "left", "toEnd": "arrow", "label": str(label)})
    detail = ["## Selected route", link(f"{GENERATED_ROOT}/Views/Frontier.base", "Full frontier"),
              link(f"{GENERATED_ROOT}/Views/Goals.base", "Goals")]
    if route.get("approximate"):
        detail.append("The planner marked this route approximate.")
    if len(visible) > len(selected):
        detail.append(f"{len(visible) - len(selected)} more nodes are available through the goal and linked views.")
    alternatives = route.get("alternatives", [])
    if alternatives:
        detail.append("### Alternatives")
        for option in alternatives:
            members = [link(paths[item], items.get(item, {}).get("title") or item)
                       if item in paths else text(items.get(item, {}).get("title") or item)
                       for item in option.get("members", [])]
            label = "Selected route" if option.get("selected") else "Alternative not selected"
            target = option.get("target")
            for_target = f" for {text(items.get(target, {}).get('title') or target)}" if target else ""
            source = f" ({text(option['source'])})" if option.get("source") else ""
            group = text(option.get("group", ""))
            detail.append(f"- {label}: {group}{for_target} — " + ", ".join(members) + source)
    nodes.append({"id": sha256_text(f"summary:{goal}")[:24], "type": "text",
                  "x": 0, "y": -400, "width": 360, "height": 340, "text": "\n\n".join(detail)})
    return json_bytes({"nodes": nodes, "edges": edges})


def closed_canvas(path):
    return json_bytes({"nodes": [
        {"id": sha256_text(f"closed:{path}")[:24], "type": "text", "x": 0, "y": 0,
         "width": 340, "height": 160, "text": "## Goal closed / deferred\n\nThere is no active route."},
    ], "edges": []})
