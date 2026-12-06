# Frontier planner performance

## How the search stays cheap
- Closures are integer bitsets. Nodes forced by single-group requirements, or common to every
  alternative, are added at once and never spend budget.
- Feasibility is decided bottom-up before searching, so there is no dead-end backtracking.
- A greedy incumbent comes first, so a route is returned even with `max_expansions=0`. Up to 32
  single-choice changes around it give alternatives and improvements.
- Branch-and-bound decides only required OR nodes. An option whose members are already required
  is taken without branching.
- Lower bound: forced cost plus per-OR minima, added only where options share no new node
  (otherwise only the largest counts). It looks at 32 undecided OR nodes. Pruning is strict, so
  ties still follow `(cost, size, IDs)`.
- Effective budget: `min(max_expansions, max(200, 400000 // closure nodes))`. `rank.next_actions`
  passes 20000, so the size rule applies to large closures. There is no wall-clock limit.

`exact=True` means the first route has minimum cost. Later routes are alternatives that were
found; they are not guaranteed to be the next cheapest.

## Measured
AMD Ryzen 7 7735HS, 16 logical CPUs, Windows 11, CPython 3.14.4, seed 1. 10k nodes and 100k
attempts; realistic: 29,940 edges, 200 nodes with alternatives; adversarial: 50,000 edges, 1,920.
Warm `next_actions` p50 / p95 in ms, then approximate routes. "Before" is the previous planner
on the same benchmark (`--quick`, n=30); "after" is the full run (n=200).

| Profile, case (largest closure) | Before | After |
|---|---|---|
| realistic, mixed evidence (147) | 1.8 / 5.5, 0/30 | 2.2 / 5.3, 0/200 |
| realistic, unobserved large (379) | 29 / 291, 3/30 | 13 / 21, 0/200 |
| realistic, unobserved near 1k (881) | 582 / 943, 30/30 | 85 / 117, 0/200 |
| adversarial, mixed evidence (366) | 326 / 1290, 19/30 | 11 / 31, 0/200 |
| adversarial, unobserved large (587) | 602 / 1598, 30/30 | 81 / 116, 0/200 |
| adversarial, unobserved near 1k (937) | 3217 / 9132, 30/30 | **159 / 193**, 0/200 |

The 150 ms p95 target is met for the realistic profile. It is **missed** for adversarial closures
near 1k nodes, where about 96% of the time is in the planner.

0 approximate routes is a property of these random graphs, not a guarantee: route choice is
NP-hard and a different structure can exhaust the budget. Cold start (build, validate and derive
all 10k states) is about 0.6 s p50 and is unchanged by this work.
