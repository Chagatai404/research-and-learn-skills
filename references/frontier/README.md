# Frontier (`runtime/frontier`)

Pure functions over `runtime/contracts.py`: no SQL, no mastery probabilities. Priority is an
ordering heuristic. Weights and default minutes are in `policy-v1.json`.

## State and satisfaction
- The latest attempt sets `state`/`current` (as `profile.status()` does); `best` keeps the maximum.
  Pass rows in legacy history order: equal `answered` values keep input order.
- Readiness uses each level's last qualifying success, review interval and counterevidence.
  Correct unrevealed work qualifies for recognition. Independent routine, transfer and delayed
  work qualify for routine. Transfer needs independent transfer-mode evidence. Retention needs
  independent delayed-mode evidence on a later day than the previous independent success.
  Simpler or assisted successes preserve stronger evidence and its original review date.
- An incorrect or partial verdict counters the attempted level. A recognition failure also
  counters all higher levels, and a routine failure counters transfer and delayed readiness.
  A later qualifying success restores the affected level. Equal timestamps follow input order.
- Each node is `done`, `retrieve` (level met, but due or stale) or `gap`. A `retrieve` node is not
  complete, blocks its dependants and does not expand its ancestors.
- `goal.level` applies to every node of the closure; task nodes only need routine.
- `goal.recency_days` decides staleness. `stale_days_default` only scales `retention_value`.

## Priority
`sum(weight * component) / max(1, minutes + friction + cost)`, components in [0, 1]:
- `goal_gain`: share of unsatisfied targets that are, or depend on, the node.
- `unblock_gain`: share of the other required route nodes that depend on it (equal criticality).
- `diagnostic_value`: 1 for diagnose or research task; 0.5 for practice, transfer, retrieve; else 0.
- `retention_value`: for retrieve, `min(1, days since last attempt / stale_days_default)`.
- `reuse_value`: `reuse / (reuse + 1)`.
`resume` and `defer` have all components 0. Diagnose and retrieve use policy default minutes;
teach, practice, transfer and research tasks use the node's `est_minutes` when present.

Diagnostics are finite: `diagnose` is offered first only with no evidence; after
`diagnostic_cap` consecutive unsuccessful attempts the action is `clarify`.

## Search
A greedy incumbent is followed by bounded branch-and-bound (see `performance.md`). When the
budget runs out, the best route found so far is returned with `exact=False` (`approximate=True`),
meaning optimality was not proven. Only the first route can be `exact`; alternatives are feasible
routes kept for the learner, and their ordering is not proven. `oracle_routes` allows at most 12 OR points.
Route estimates sum the required nodes' work estimates (default 10 minutes), friction and
normalized costs. Retrieval caps the work estimate at 5 minutes. The budget applies to the
immediate action, whose duration depends on its kind. Both models charge the same friction
and normalized costs. Ranking tries retained routes in cost order until an action fits. Groups whose target is the goal ID are OR alternatives
required in addition to the goal's targets.

## Intentional divergences from `profile.route()`
Frontiers are equal when no review is due and readiness is ancestor-closed (every ready
capability has only ready ancestors). Otherwise legacy still walks ancestors behind a ready
capability; this planner stops there, because a direct demonstration needs no ancestor retest and
says nothing about untested ancestors.

| Graph | Ready | Legacy frontier | This frontier |
|---|---|---|---|
| t requires p | t | p | empty (goal complete) |
| t requires a, a requires b | a | b | t |

Due or stale items become `retrieve` actions.

## Legacy mapping
`Graph.from_legacy` puts all legacy prerequisites of a target into one AND group `legacy`; with
authored groups (`groups=`), they are added to every non-optional group of that target.
