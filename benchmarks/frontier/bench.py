"""Measure the frontier on seeded synthetic graphs. Prints one JSON object.

Both profiles have 10,000 nodes in 10 clusters of 1,000 (so no goal closure exceeds 1,000
nodes) and 100,000 attempts. "adversarial": 50,000 edges, 20% of nodes with two OR groups.
"realistic": 3 prerequisites per node, 2% of nodes with two OR groups.
"""
import argparse
from datetime import date, timedelta
import json
import os
from pathlib import Path
import platform
import random
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.frontier.graph import Graph  # noqa: E402
from runtime.frontier.planner import backward_slice  # noqa: E402
from runtime.frontier.rank import load_policy, next_actions  # noqa: E402
from runtime.frontier.state import derive_state  # noqa: E402

CLUSTERS, SIZE, ATTEMPTS = 10, 1000, 100_000
# name: (prerequisites per node, total edge top-up target, share of nodes with two OR groups)
PROFILES = {"realistic": (3, 0, 0.02), "adversarial": (5, 50_000, 0.2)}
TODAY = date(2026, 6, 10)


def synthetic(seed, profile="adversarial"):
    per_node, edges, or_share = PROFILES[profile]
    rng = random.Random(seed)
    nodes = [{"id": f"c{c}-{i:04d}", "kind": "capability", "title": f"{c}/{i}",
              "est_minutes": rng.randint(5, 30)} for c in range(CLUSTERS) for i in range(SIZE)]
    members = []
    for n in range(len(nodes)):
        index = n % SIZE
        members.append(set(rng.sample(range(n - index, n), min(per_node, index))))
    total = sum(map(len, members))
    while total < edges:  # top up to the exact edge count; edges always point backwards
        n = rng.randrange(len(nodes))
        index = n % SIZE
        if index > 5:
            extra = n - index + rng.randrange(index)
            if extra not in members[n]:
                members[n].add(extra)
                total += 1
    groups = []
    for n, chosen in enumerate(members):
        found = sorted(chosen)
        if not found:
            continue
        rng.shuffle(found)
        split = [found]
        if len(found) > 1 and rng.random() < or_share:
            split = [found[:len(found) // 2], found[len(found) // 2:]]
        groups += [{"target": nodes[n]["id"], "group": f"g{k}", "source": "synthetic",
                    "members": [nodes[m]["id"] for m in part]} for k, part in enumerate(split)]
    evidence = {n["id"]: [] for n in nodes}
    for number in range(ATTEMPTS):
        cap = nodes[rng.randrange(len(nodes))]["id"]
        evidence[cap].append({
            "attempt_id": str(number), "capability": cap,
            "answered": f"{TODAY - timedelta(days=rng.randrange(40))}T00:00:00+00:00",
            "verdict": rng.choice(("correct", "correct", "partial", "incorrect")),
            "assistance": rng.choice(("none", "none", "none", "hinted")),
            "mode": rng.choice(("routine", "routine", "transfer", "recognition"))})
    goals = [{"id": f"goal{k}", "level": "routine",
              "targets": [f"c{k % CLUSTERS}-{rng.randrange(SIZE // 2, SIZE):04d}"]}
             for k in range(200)]
    return nodes, groups, evidence, goals


def summary(samples):
    ordered = sorted(samples)
    p95 = ordered[max(0, -(-95 * len(ordered) // 100) - 1)]  # nearest rank
    return {"n": len(ordered), "p50_ms": round(statistics.median(ordered), 1),
            "p95_ms": round(p95, 1), "max_ms": round(ordered[-1], 1)}


def hardware():
    cpu = platform.processor()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0]
    except (ImportError, OSError):
        pass
    return (f"{cpu.strip()}; {os.cpu_count()} logical CPUs; {platform.system()} "
            f"{platform.release()}; CPython {platform.python_version()}")


def timed(call):
    start = time.perf_counter()
    value = call()
    return value, (time.perf_counter() - start) * 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="fewer samples, same graph size")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    warm_count, cold_count = (30, 5) if args.quick else (200, 30)
    report = {"hardware": hardware(), "seed": args.seed, "quick": args.quick, "definitions": {
        "warm": "next_actions only; graph built and validated, all states already derived",
        "cold": "in-process: build+validate Graph, derive all 10k states, one next_actions; "
                "excludes interpreter start, imports, data generation and any storage I/O"}}
    for profile in PROFILES:
        report[profile] = run(profile, args.seed, warm_count, cold_count)
    print(json.dumps(report, indent=2))


def run(profile, seed, warm_count, cold_count):
    nodes, groups, evidence, goals = synthetic(seed, profile)
    policy = load_policy()

    def load():
        graph = Graph(nodes, groups)
        graph.validate()
        return graph, {cap: derive_state(rows, TODAY) for cap, rows in evidence.items()}

    cold, setup = [], []
    for goal in goals[:cold_count]:
        (graph, states), load_ms = timed(load)
        _, query_ms = timed(lambda: next_actions(graph, goal, states, policy, today=TODAY))
        setup.append(load_ms)
        cold.append(load_ms + query_ms)

    def measure(chosen, known):
        samples, closures, statuses, approximate = [], [], {}, 0
        for goal in chosen:
            result, query_ms = timed(lambda: next_actions(graph, goal, known, policy, today=TODAY))
            samples.append(query_ms)
            closures.append(len(backward_slice(graph, goal, known)["nodes"]))
            statuses[result["status"]] = statuses.get(result["status"], 0) + 1
            approximate += result["approximate"]
        assert max(closures) <= SIZE
        return {**summary(samples), "closure_nodes": {
            "min": min(closures), "median": statistics.median(closures), "max": max(closures)},
            "statuses": statuses, "approximate_routes": f"{approximate}/{len(samples)}"}

    # Worst case: nothing observed and several high targets, so closures approach 1k nodes.
    rng = random.Random(seed + 1)
    large = [{"id": f"large{k}", "level": "routine",
              "targets": [f"c{k % CLUSTERS}-{i:04d}" for i in rng.sample(range(900, SIZE), 5)]}
             for k in range(warm_count)]
    warm_mixed = measure(goals[:warm_count], states)
    warm_large = measure(large, {})
    # Many targets in one cluster, nothing observed: closures close to the 1k bound.
    full = [{"id": f"full{k}", "level": "routine",
             "targets": [f"c{k % CLUSTERS}-{i:04d}" for i in rng.sample(range(500, SIZE), 300)]}
            for k in range(warm_count)]
    warm_full = measure(full, {})

    return {
        "graph": {"nodes": len(nodes), "edges": sum(len(g["members"]) for g in groups),
                  "attempts": sum(map(len, evidence.values())), "groups": len(groups),
                  "nodes_with_alternatives": len(groups) - len({g["target"] for g in groups})},
        "warm_mixed_evidence": warm_mixed, "warm_unobserved_large": warm_large,
        "warm_unobserved_near_1k": warm_full,
        "cold_mixed_evidence": summary(cold), "cold_load_only": summary(setup)}


if __name__ == "__main__":
    main()
