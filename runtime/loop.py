"""The closed adaptive loop (spec section 5 pseudo-code), built on the store and the frontier.

resume pending -> load goal -> scoped graph + evidence -> completion check -> backward slice ->
bounded AND/OR routes -> eligible actions -> ranked next action -> (submission) -> validated
commit -> refreshed states/routes -> projection via outbox -> next action or goal summary.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from runtime import contracts as C
from runtime.knowledge import store

ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "references" / "frontier" / "policy-v1.json"


def load_policy(path: Optional[Path] = None) -> dict:
    return json.loads(Path(path or POLICY_PATH).read_text(encoding="utf-8"))


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _frontier():
    from runtime.frontier import graph as fgraph, rank as frank, state as fstate
    return fgraph, frank, fstate


def planning_state(db, goal_id: str, today: date) -> dict:
    """Export the goal's scoped graph and derive per-node learner states (batched, no recursion)."""
    fgraph, _, fstate = _frontier()
    goal = store.load_goal(db, goal_id)
    data = store.export_planning_input(db, goal)
    graph = fgraph.Graph(data["nodes"], data["groups"])
    graph.validate()
    states = {node["id"]: fstate.derive_state(data["evidence"].get(node["id"], []), today,
                                              goal.get("recency_days"))
              for node in data["nodes"]}
    decisions = [dict(row) for row in db.execute("SELECT * FROM rl_task_decision WHERE goal=?", (goal_id,))]
    return {"goal": goal, "graph": graph, "states": states, "data": data, "tasks": decisions}


def next_step(db, goal_id: Optional[str] = None, today: Optional[date] = None,
              policy: Optional[dict] = None, limit: int = 3, persist: bool = True) -> dict:
    """Return the best next action (with alternatives) for one goal, or the pending attempt."""
    today = today or today_utc()
    if goal_id is None:
        active = store.goals(db)
        if not active:
            return {"status": "no_goal", "message": "No active goal yet: add one with `workspace.py goal add`."}
        goal_id = active[0]["id"]
    goal = store.load_goal(db, goal_id)
    if goal['state'] == 'complete':
        state_event = store.goal_state_event(db, goal_id)
        if state_event.get('basis') == 'override':
            return {'status': 'complete', 'goal': goal_id, 'closed': True, 'reason': state_event['reason'],
                    'graph_revision': store.graph_revision(db)}
    for attempt in store.pending_attempts(db, goal['scope']):
        if attempt.get("goal") in (None, goal_id):
            return {"status": "resume", "goal": goal_id, "attempt": attempt,
                    "message": "Finish or submit the pending attempt before starting new work."}
    plan = planning_state(db, goal_id, today)
    result = rank_plan(plan, today, policy, limit)
    if plan['tasks']:
        result['task_decisions'] = plan['tasks']
    if result.get("status") == "complete" and plan["goal"].get("state") == "active" and not plan["goal"].get("legacy"):
        if plan["goal"].get("completion"):
            result.update(status="confirmation_required", reason=plan["goal"]["completion"])
        elif persist:
            store.set_goal_state(db, goal_id, "complete", "completion criteria met by committed evidence", actor="runtime")
            result["closed"] = True
    return result


def rank_plan(plan, today, policy, limit):
    _, frank, _ = _frontier()
    policy = dict(policy or load_policy())
    policy["authorized_tasks"] = [row["task"] for row in plan["tasks"]]
    # A closed research question satisfies its route without supplying learner evidence.
    routing_states = dict(plan['states'])
    for decision in plan['tasks']:
        if decision['outcome'] and decision['task'] in routing_states:
            routing_states[decision['task']] = {'levels': {'routine': {'satisfied': True, 'stale': False, 'due': False, 'last_success': None}}}
    result = frank.next_actions(plan["graph"], plan["goal"], routing_states, policy,
                                pending=None, today=today, limit=limit)
    result["graph_revision"] = plan["data"]["graph_revision"]
    return result


def practice(db, goal_id: Optional[str], capability: str, question: str, rubric: str = "",
             scope: Optional[str] = None, kind: str = "typed", artifacts: Optional[dict] = None,
             attempt_id: Optional[str] = None) -> dict:
    scope = scope or (f"goal:{goal_id}" if goal_id else f"cap:{capability}")
    return store.start_attempt(db, scope, capability, question, rubric=rubric, goal=goal_id, kind=kind,
                               artifacts=artifacts, attempt_id=attempt_id)


def submit(db, proposal: dict, expected_revision: Optional[int] = None, today: Optional[date] = None) -> dict:
    """Commit an assessment proposal and return the refreshed next step (replan after evidence)."""
    goal_row = db.execute("SELECT goal,artifacts FROM rl_session WHERE attempt=?", (proposal.get("attempt_id"),)).fetchone()
    expected = expected_revision
    if proposal.get("corrects_grade_revision") and expected is None:
        raise ValueError("correction requires the reviewed --expected-revision")
    if expected is None and goal_row:
        expected = json.loads(goal_row["artifacts"]).get("expected_revision")
    if expected is None:
        raise ValueError("review the current state and supply --expected-revision")
    result = store.commit_assessment(db, proposal, expected, today=today)
    out = {"commit": result}
    if result["status"] in ("committed", "duplicate") and goal_row and goal_row[0]:
        out["next"] = next_step(db, goal_row[0], today=today)
    return out


# ---------------------------------------------------------------------------
# Projection model for Obsidian (ADR-0001 D6)
# ---------------------------------------------------------------------------
def route_layers(groups: list, required: list, goal: dict) -> dict:
    """Layer the selected route left-to-right by longest distance from the goal targets."""
    children: dict = {}
    for group in groups:
        if not group.get("optional"):
            for member in group["members"]:
                children.setdefault(group["target"], set()).add(member)
    roots = set(goal["targets"]) | children.get(goal["id"], set())
    keep = set(required) | roots
    depth = {t: 0 for t in roots}
    for _ in range(len(keep) + 1):      # longest-path relaxation on the acyclic route subgraph
        changed = False
        for parent in sorted(depth):
            for child in sorted(children.get(parent, ())):
                if child in keep and depth.get(child, -1) < depth[parent] + 1:
                    depth[child] = depth[parent] + 1
                    changed = True
        if not changed:
            break
    top = max(depth.values(), default=0)
    layers = [[] for _ in range(top + 1)]
    for node, d in depth.items():
        layers[top - d].append(node)      # prerequisites first (left), goal targets last (right)
    edges = sorted([child, parent, "prerequisite for"] for parent in depth
                   for child in children.get(parent, ()) if child in depth)
    return {"goal": goal["id"], "layers": [sorted(layer) for layer in layers], "edges": edges}


def projection(db, today: Optional[date] = None, policy: Optional[dict] = None,
               sync: Optional[dict] = None, scope: str = "personal") -> dict:
    today = today or today_utc()
    policy = policy or load_policy()
    events = store.scope_events(db, scope)
    stamp = events[-1]["created"] if events else None
    revision = events[-1]["graph_revision"] if events else 0
    model = {"contract": C.CONTRACT_VERSION, "generated_at": stamp, "graph_revision": revision,
             "continue": None, "goals": [], "nodes": [], "sessions": [], "reviews": [], "research": [],
             "routes": [], "sync": sync or {"observed_at": None, "state": "unknown", "detail": "not checked"}}
    nodes: dict = {}
    research: dict = {}
    pending = store.pending_attempts(db, scope)
    if pending:
        first = pending[0]
        model["continue"] = {"title": first["question"][:80], "kind": "resume",
                             "link": first["artifacts"].get("session_note") or first["artifacts"].get("worksheet"),
                             "reason": "A pending attempt is waiting: finish it and submit."}
    for goal in store.goals(db, ("active", "complete", "deferred")):
        if goal["scope"] != scope:
            continue
        entry = {"id": goal["id"], "kind": "goal", "title": goal["title"], "state": goal["state"],
                 "goal": [goal["id"]], "requires": list(goal["targets"]), "graph_visible": True,
                 "frontier": False, "revision": revision, "updated": stamp, "source": [], "summary": goal.get("completion", "")}
        model["goals"].append(entry)
        plan = planning_state(db, goal["id"], today)
        ranked = rank_plan(plan, today, policy, 3)
        route = ranked.get("route") or {}
        choices = route.get("choices", {})
        selected = [g for g in plan["data"]["groups"] if choices.get(g["target"]) == g["group"]]
        entry["requires"] = sorted(set(goal["targets"]).union(
            *(g["members"] for g in selected if g["target"] == goal["id"])))
        decisions = {d['task']: d for d in plan['tasks']}
        for node in plan['data']['nodes']:
            if node['kind'] != 'task':
                continue
            decision = decisions.get(node['id'], {})
            evidence = decision.get('evidence')
            item = research.setdefault(node['id'], {
                'id': node['id'], 'title': node['title'], 'kind': 'research_task', 'goal': [],
                'state': decision.get('outcome') or ('approved' if decision else 'proposed'),
                'source': [], 'summary': '', 'graph_visible': True, 'frontier': False,
                'revision': revision, 'updated': stamp})
            item['goal'].append(goal['id'])
            if evidence and evidence not in item['source']:
                item['source'].append(evidence)
        if goal["state"] != "active":
            continue
        step = ranked
        if any(attempt.get("goal") in (None, goal["id"]) for attempt in pending):
            step = {"status": "resume"}
        elif ranked["status"] == "complete" and goal.get("completion"):
            step = {"status": "confirmation_required", "reason": goal["completion"]}
        actions = step.get("actions") or []
        if step["status"] == "resume":
            entry["summary"] = "Resume the pending attempt"
        elif actions:
            top = actions[0]
            entry["summary"] = str(top.get("explanation") or f"{top['kind']} {top['target']}")[:200]
            if model["continue"] is None:
                title = next((n["title"] for n in store.export_planning_input(db, goal)["nodes"]
                              if n["id"] == top["target"]), top["target"])
                verb = {"diagnose": "Quick check", "teach": "Learn", "practice": "Practise",
                        "transfer": "Apply in a new context", "retrieve": "Retrieval check",
                        "clarify": "Clarify", "research_task": "Research task"}.get(top["kind"], top["kind"].title())
                model["continue"] = {"title": f"{verb}: {title}", "kind": top["kind"], "link": None,
                                     "reason": top.get("explanation", "")}
        else:
            entry["summary"] = str(step.get("reason") or step["status"])
        required = list(route.get("required", []))
        layered = route_layers(selected, required, goal)
        layered["approximate"] = bool(ranked.get("approximate"))
        layered["alternatives"] = [dict(g, selected=g in selected) for g in plan["data"]["groups"] if not g.get("optional")
                                   and sum(1 for h in plan["data"]["groups"]
                                           if h["target"] == g["target"] and not h.get("optional")) > 1]
        model["routes"].append(layered)
        priorities = {a["target"]: a.get("priority") for a in actions}
        for node in plan["data"]["nodes"]:
            if node['kind'] == 'task':
                item = research[node['id']]
                if node['id'] in priorities:
                    item.update(frontier=True, priority=round(float(priorities[node['id']] or 0), 4))
                    item['summary'] = next(a.get('explanation', '') for a in actions if a['target'] == node['id'])
                continue
            st = plan["states"][node["id"]]
            item = nodes.setdefault(node["id"], {
                "id": node["id"], "kind": node["kind"], "title": node["title"], "state": st["current"],
                "goal": [], "requires": [], "source": [], "frontier": False, "graph_visible": True,
                "priority": None, "due": st.get("review_due"), "updated": stamp, "revision": revision,
                "summary": ""})
            item["goal"] = sorted(set(item["goal"]) | {goal["id"]})
            if node["id"] in priorities:
                item["frontier"] = True
                item["priority"] = round(float(priorities[node["id"]] or 0), 4)
                item["summary"] = next(a.get("explanation", "") for a in actions if a["target"] == node["id"])
            if st.get("stale") or st.get("due"):
                model["reviews"].append({"id": f"review-{node['id']}", "kind": "review", "title": node["title"],
                                         "state": "due", "due": st.get("review_due"), "goal": [goal["id"]],
                                         "requires": [node["id"]], "summary": "Retrieval practice is due",
                                         "graph_visible": False, "frontier": False})
        for group in selected:
            item = nodes.get(group['target']) or research.get(group['target'])
            if item and not group.get('optional'):
                item['requires'] = sorted(set(item.get('requires', ())) | set(group['members']))
    model["nodes"] = [nodes[k] for k in sorted(nodes)]
    model['research'] = [research[k] for k in sorted(research)]
    for session in store.sessions(db, owner=scope):
        model["sessions"].append({"id": session["id"], "kind": "session",
                                  "title": (session.get("question") or session["id"])[:80],
                                  "state": session["state"], "goal": [session["goal"]] if session["goal"] else [],
                                  "requires": [session["cap"]] if session.get("cap") else [],
                                  "summary": session["kind"], "updated": session["updated"],
                                  "links": [session["artifacts"][key] for key in ("worksheet", "notebook_note", "session_note")
                                            if key in session["artifacts"]],
                                  "graph_visible": False, "frontier": False})
    return model
