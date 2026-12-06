"""AND/OR requirement graph. Members of a group are AND; groups of one target are OR."""
from __future__ import annotations

from math import isfinite


class CycleError(ValueError):
    def __init__(self, path: list):
        super().__init__("prerequisite cycle: " + " -> ".join(path))
        self.path = path


class Graph:
    def __init__(self, nodes: list, groups: list):
        self.nodes: dict = {}
        for node in nodes:
            if node["id"] in self.nodes:
                raise ValueError(f"duplicate node: {node['id']}")
            for field in ("est_minutes", "friction_minutes", "cost_minutes"):
                value = node.get(field, 0)
                if not isinstance(value, (int, float)) or value < 0 or not isfinite(value):
                    raise ValueError(f"{field} for {node['id']} must be finite and nonnegative")
            self.nodes[node["id"]] = dict(node)
        # A group target may be a goal ID, which is not a node; members must be nodes.
        self._groups: dict = {}
        for item in groups:
            target, name = item["target"], item["group"]
            members = sorted(set(item["members"]))
            unknown = [member for member in members if member not in self.nodes]
            if unknown:
                raise ValueError(f"group {name} of {target} has unknown members: {unknown}")
            if not members and not item.get("optional"):
                raise ValueError(f"group {name} of {target} has no members")
            owned = self._groups.setdefault(target, {})
            if name in owned:
                raise ValueError(f"duplicate group {name} for {target}")
            owned[name] = {**item, "members": members, "optional": bool(item.get("optional"))}
        self._alternatives = {
            target: [owned[name] for name in sorted(owned) if not owned[name]["optional"]]
            for target, owned in self._groups.items()}
        self._valid = False

    def alternatives(self, target: str) -> list:
        """Non-optional groups of a target, ordered by group ID. Optional edges never block."""
        return self._alternatives.get(target, [])

    def validate(self) -> None:
        """Reject any cycle through non-optional groups, across all alternatives."""
        if self._valid:
            return

        def children(key):
            return iter(sorted({m for g in self.alternatives(key) for m in g["members"]}))

        finished: set = set()
        for start in sorted(self._alternatives):
            if start in finished:
                continue
            path, on_path, stack = [start], {start}, [children(start)]
            while stack:
                child = next(stack[-1], None)
                if child is None:
                    stack.pop()
                    on_path.discard(path[-1])
                    finished.add(path.pop())
                elif child in on_path:
                    raise CycleError(path[path.index(child):] + [child])
                elif child not in finished:
                    path.append(child)
                    on_path.add(child)
                    stack.append(children(child))
        self._valid = True

    @classmethod
    def from_legacy(cls, capabilities: list, prerequisite_rows: list, groups: list = ()) -> "Graph":
        """Legacy rows are always required.

        All rows of a target form one AND group "legacy". If the target has authored
        non-optional groups, the legacy members are added to each of them instead.
        """
        nodes = [{"id": c, "kind": "capability", "title": c} if isinstance(c, str)
                 else {"id": c["id"], "kind": "capability", "title": c["title"]}
                 for c in capabilities]
        required: dict = {}
        for item in prerequisite_rows:
            required.setdefault(item["target"], {})[item["prereq"]] = item["reason"]
        merged, extended = [], set()
        for item in groups:
            legacy = required.get(item["target"])
            if legacy and not item.get("optional"):
                item = {**item, "members": sorted(set(item["members"]) | set(legacy))}
                extended.add(item["target"])
            merged.append(item)
        for target in sorted(set(required) - extended):
            reasons = required[target]
            merged.append({"target": target, "group": "legacy", "members": sorted(reasons),
                           "optional": False,
                           "source": "\n".join(reasons[p] for p in sorted(reasons))})
        return cls(nodes, merged)
