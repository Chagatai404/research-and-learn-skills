"""Eligible actions and the explainable priority heuristic (spec section 5).

priority = sum(weight_i * component_i) / max(1, minutes + friction + cost minutes).
It is an ordering heuristic, never a mastery estimate.
"""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path

from runtime.frontier.planner import plan_routes
from runtime.frontier.state import is_stale, satisfaction

POLICY_PATH = Path(__file__).resolve().parents[2] / "references" / "frontier" / "policy-v1.json"
COMPONENTS = {"goal": "goal_gain", "unblock": "unblock_gain", "diagnostic": "diagnostic_value",
              "retention": "retention_value", "reuse": "reuse_value"}
# Ordinal: how much the outcome could change the next action. Other kinds are 0.
DIAGNOSTIC = {"diagnose": 1.0, "research_task": 1.0, "practice": 0.5, "transfer": 0.5,
              "retrieve": 0.5}
NODE_TIMED = ("teach", "practice", "transfer", "research_task")
WHY = {
    "resume": "a pending attempt precedes any new work",
    "diagnose": "no evidence yet; unknown is not incorrect, so check before teaching",
    "teach": "the latest evidence is unsuccessful",
    "practice": "correct but assisted or recognition-only; independent work is still needed",
    "transfer": "routine work is demonstrated; the goal needs a new context",
    "retrieve": "an earlier success needs an independent retrieval check, not re-teaching",
    "clarify": "repeated failures reached the cap; change representation or clarify the blocker",
    "research_task": "authorized task on the selected route",
    "approve": "this task needs explicit approval before it can run",
    "defer": "the delayed check only counts on a later day",
}


def load_policy(path: Path = POLICY_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _kind(node, status, need, level, policy, today):
    if need == "retrieve":
        return "retrieve"
    if node.get("kind") == "task":
        return "research_task" if node["id"] in policy.get("authorized_tasks", ()) else "approve"
    cap, failures = policy["diagnostic_cap"], status.get("failures", 0)
    if failures:
        return "clarify" if failures >= cap else "teach"
    if not status.get("evidence_count"):
        return "diagnose" if cap else "teach"
    if satisfaction(status, "routine") != "gap":
        if level == "delayed":
            last = status.get("last_independent") or status.get("last_attempt_date") or ""
            return "retrieve" if last < today.isoformat() else "defer"
        if level == "transfer":
            return "transfer"
    return "practice"


def _timing(node, kind, policy):
    minutes = policy["default_minutes"][kind]
    if kind in NODE_TIMED:
        minutes = node.get("est_minutes", minutes)
    return float(minutes), float(minutes + node.get("friction_minutes", 0) + node.get("cost_minutes", 0))


def _action(node, kind, shared, status, policy, weights, today, note=""):
    minutes, total = _timing(node, kind, policy)
    components = dict.fromkeys(COMPONENTS.values(), 0.0)
    if kind not in ("defer", "resume"):
        components.update(shared)
        components["diagnostic_value"] = DIAGNOSTIC.get(kind, 0.0)
        last = status.get("last_attempt_date")
        if kind == "retrieve" and last:
            age = (today - date.fromisoformat(last)).days
            components["retention_value"] = max(0.0, min(1.0, age / policy["stale_days_default"]))
        reuse = node.get("reuse", 0)
        components["reuse_value"] = reuse / (reuse + 1)
    gain = sum(weights[short] * components[long] for short, long in COMPONENTS.items())
    text = f"{kind} {node.get('title') or node['id']}: {WHY[kind]}{note}"
    return {"kind": kind, "target": node["id"], "priority": gain / max(1.0, total),
            "components": components, "minutes": minutes, "total_minutes": total,
            "estimated": True, "explanation": text, "alternatives": []}


def _option(node, kind, policy):
    minutes, total = _timing(node, kind, policy)
    return {"kind": kind, "target": node["id"], "minutes": minutes, "total_minutes": total}


def _with_recency(status, today, recency):
    if "levels" in status:
        levels = {}
        for level, record in status["levels"].items():
            last = record["last_success"]
            stale = bool(last and (today - date.fromisoformat(last)).days > recency)
            levels[level] = {**record, "stale": stale}
        return {**status, "levels": levels}
    last = status.get("last_attempt_date")
    if last:
        return {**status, "stale": is_stale(date.fromisoformat(last), status.get("recognized", False),
                                            today, recency)}
    return status


def next_actions(graph, goal: dict, states: dict, policy: dict, pending: dict | None = None, *,
                 today: date, limit: int = 3) -> dict:
    """Rank the eligible actions of the best route.

    `frontier` lists every eligible node; `actions` is the top `limit`. Optional policy keys:
    goal_overrides {goal ID: {weight: value}}, unauthorized [node IDs] (hard gate),
    authorized_tasks [node IDs], beam, max_expansions.
    """
    overrides = policy.get("goal_overrides", {}).get(goal.get("id"), {})
    weights = {**policy["weights"], **overrides}
    result = {"goal": goal.get("id"), "status": "blocked", "actions": [], "frontier": [],
              "route": None, "approximate": False, "policy_version": policy["version"],
              "weight_overrides": dict(overrides), "reason": None}
    if pending:
        target = pending.get("capability") or pending.get("cap")
        node = graph.nodes.get(target) or {"id": target}
        action = _action(node, "resume", {}, {}, policy, weights, today,
                         f" (attempt {pending.get('attempt_id') or pending.get('id')})")
        return {**result, "status": "actions", "actions": [action]}
    if not goal.get("targets") and not graph.alternatives(goal.get("id")):
        return {**result, "reason": "goal has no targets; clarify the goal"}

    recency = goal.get("recency_days")
    if recency is not None:  # the goal's recency window decides staleness
        states = {key: _with_recency(status, today, recency) for key, status in states.items()}

    excluded = frozenset(policy.get("unauthorized", ()))
    routes = plan_routes(graph, goal, states, beam=policy.get("beam", 8),
                         max_expansions=policy.get("max_expansions", 20000), excluded=excluded)
    if not routes:
        unknown = sorted(t for t in goal["targets"] if t not in graph.nodes)
        if unknown:
            reason = f"unknown target(s): {', '.join(unknown)}"
        else:
            reason = "no feasible route found"
            if excluded:
                reason += f"; unauthorized node(s) excluded: {', '.join(sorted(excluded))}"
        return {**result, "reason": reason}
    blocked = None
    for index, candidate in enumerate(routes):
        route = {**candidate, "alternatives": routes[:index] + routes[index + 1:]}
        ranked = {**result, "route": route, "approximate": not route["exact"]}
        if not route["required"]:
            return {**ranked, "status": "complete"}
        ranked = _rank_route(graph, goal, states, policy, today, weights, limit, ranked)
        if ranked["status"] == "actions":
            return ranked
        if blocked is None:
            blocked = ranked
    return blocked


def _rank_route(graph, goal, states, policy, today, weights, limit, result):
    route = result["route"]
    required = set(route["required"])
    # Edges of the selected route only, so unrelated graph content cannot affect scores.
    chosen = {key: next(g["members"] for g in graph.alternatives(key) if g["group"] == name)
              for key, name in route["choices"].items()}
    dependants: dict = {}
    for key in required:
        for member in chosen.get(key, ()):
            if member in required:
                dependants.setdefault(member, []).append(key)
    targets = (set(goal["targets"]) | set(chosen.get(goal.get("id"), ()))) & required
    frontier = sorted(k for k in required if not required.intersection(chosen.get(k, ())))

    level = goal.get("level", "routine")
    budget = goal.get("budget_minutes")
    actions = []
    for key in frontier:
        node, status = graph.nodes[key], states.get(key) or {}
        below, queue = set(), [key]
        while queue:
            for parent in dependants.get(queue.pop(), ()):
                if parent not in below:
                    below.add(parent)
                    queue.append(parent)
        shared = {"goal_gain": len(targets & (below | {key})) / len(targets) if targets else 0.0,
                  "unblock_gain": len(below) / (len(required) - 1) if len(required) > 1 else 0.0}
        need = satisfaction(status, "routine" if node.get("kind") == "task" else level)
        kind = _kind(node, status, need, level, policy, today)
        action = _action(node, kind, shared, status, policy, weights, today)
        if kind == "retrieve" and level in ("transfer", "delayed") and node.get("kind") != "task":
            action["explanation"] += f"; use independent {level}-mode evidence"
        if kind in ("teach", "practice", "transfer") and status.get("failures", 0) < policy["diagnostic_cap"]:
            action["alternatives"] = [_option(node, "diagnose", policy)]
        elif kind == "diagnose":
            action["alternatives"] = [_option(node, "teach", policy)]
        if budget is not None and action["total_minutes"] > budget:
            smaller = [a for a in action["alternatives"]
                       if a["kind"] == "diagnose" and a["total_minutes"] <= budget]
            if not smaller:
                continue
            full = _option(node, kind, policy)
            action = _action(node, "diagnose", shared, status, policy, weights, today,
                             f"; smaller check because {kind} exceeds the time budget")
            action["alternatives"] = [full]
        actions.append(action)
    result["frontier"] = frontier
    if not actions:
        return {**result, "reason": f"every eligible action exceeds budget_minutes={budget}"}
    actions.sort(key=lambda a: (-a["priority"], a["target"]))
    return {**result, "status": "actions", "actions": actions[:limit]}
