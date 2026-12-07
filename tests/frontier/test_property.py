"""AC-F3: plan_routes against the exhaustive oracle on seeded random AND/OR DAGs."""
import random
import unittest

from .support import done, goal, group, nodes
from runtime.frontier.graph import Graph
from runtime.frontier.planner import oracle_routes, plan_routes

CASES = 300


def random_case(seed):
    rng = random.Random(seed)
    ids = [f"n{i:02d}" for i in range(rng.randint(3, 11))]
    extra = {i: {"est_minutes": rng.randint(1, 30), "friction_minutes": rng.randint(0, 3)} for i in ids}
    groups = []
    for index, target in enumerate(ids[1:], 1):
        for number in range(rng.choice((0, 1, 1, 2, 2, 3))):
            members = rng.sample(ids[:index], rng.randint(1, min(3, index)))
            groups.append(group(target, f"g{number}", *members))
    targets = rng.sample(ids[len(ids) // 2:], rng.randint(1, 2))
    satisfied = [i for i in ids if rng.random() < 0.15]
    return Graph(nodes(*ids, **extra), groups), goal(*targets), done(*satisfied)


class OraclePropertyTest(unittest.TestCase):
    def test_exact_routes_match_oracle(self):
        exact = branching = 0
        for seed in range(CASES):
            graph, target, states = random_case(seed)
            best = plan_routes(graph, target, states)[0]
            reference = oracle_routes(graph, target, states)[0]
            self.assertGreaterEqual(best["cost"], reference["cost"], seed)
            branching += len(best["choices"]) > 0
            if best["exact"]:
                exact += 1
                self.assertEqual(best["cost"], reference["cost"], seed)
        self.assertGreaterEqual(exact, CASES * 9 // 10)
        self.assertGreater(branching, CASES // 2)

    def test_truncated_search_reports_nonnegative_regret(self):
        approximate, regret = 0, []
        for seed in range(CASES):
            graph, target, states = random_case(seed)
            routes = plan_routes(graph, target, states, beam=1, max_expansions=2)
            if routes and not routes[0]["exact"]:
                approximate += 1
                regret.append(routes[0]["cost"] - oracle_routes(graph, target, states)[0]["cost"])
        self.assertGreater(approximate, 0)
        self.assertGreaterEqual(min(regret), 0)
        print(f"\n[frontier] beam=1 max_expansions=2: approximate={approximate}/{CASES} "
              f"mean_regret_min={sum(regret) / len(regret):.2f} max_regret_min={max(regret):.0f}")
