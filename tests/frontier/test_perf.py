"""Bounded search behaviour. No wall-clock assertions; see benchmarks/frontier/bench.py."""
import random
import unittest

from .support import goal, group, nodes
from runtime.frontier.graph import Graph
from runtime.frontier.planner import oracle_routes, plan_routes


def pairs(count):
    """t needs p00..pNN; each p needs a 1 minute helper OR a 3 minute helper."""
    ids, groups, extra = ["t"], [], {}
    mids = [f"p{i:02d}" for i in range(count)]
    for mid in mids:
        cheap, dear = f"{mid}-cheap", f"{mid}-dear"
        ids += [mid, cheap, dear]
        extra[cheap], extra[dear] = {"est_minutes": 1}, {"est_minutes": 3}
        # "a" names the dear option so that name order alone does not find the optimum.
        groups += [group(mid, "a", dear), group(mid, "b", cheap)]
    groups.append(group("t", "all", *mids))
    return Graph(nodes(*ids, **extra), groups), mids


def sparse(seed, size=1000, shuffled=False):
    """Realistic shape: 3 prerequisites per node, about 2% of nodes with alternatives."""
    rng = random.Random(seed)
    ids = [f"n{i:03d}" for i in range(size)]
    extra = {i: {"est_minutes": rng.randint(5, 30)} for i in ids}
    groups = []
    for index in range(1, size):
        members = rng.sample(ids[:index], min(3, index))
        if len(members) == 3 and rng.random() < 0.02:
            groups += [group(ids[index], "g0", members[0]), group(ids[index], "g1", *members[1:])]
        else:
            groups.append(group(ids[index], "g0", *members))
    targets = rng.sample(ids[size // 2:], 150)
    if shuffled:
        random.Random(99).shuffle(groups)
        ids = ids[::-1]
    return Graph(nodes(*ids, **extra), groups), goal(*targets)


def assert_closed(case, graph, targets, route):
    required = set(route["required"])
    case.assertLessEqual(set(targets), required)
    for key in required:
        if graph.alternatives(key):
            (chosen,) = [g for g in graph.alternatives(key) if g["group"] == route["choices"][key]]
            case.assertLessEqual(set(chosen["members"]), required, key)


class BoundedSearchTest(unittest.TestCase):
    def test_many_independent_choices_are_proven_within_default_budget(self):
        graph, mids = pairs(30)
        best = plan_routes(graph, goal("t"), {})[0]
        # t 10 + 30 x (10 + 1)
        self.assertEqual((best["cost"], best["exact"]), (340.0, True))
        self.assertEqual({best["choices"][m] for m in mids}, {"b"})

    def test_sparse_or_graph_is_exact_within_default_budget(self):
        for seed in range(3):
            graph, target = sparse(seed)
            best = plan_routes(graph, target, {})[0]
            self.assertTrue(best["exact"], seed)
            assert_closed(self, graph, target["targets"], best)

    def test_shared_option_is_not_overcounted_by_the_lower_bound(self):
        # y and z each need their own 15 minute node OR the shared 20 minute node.
        # Adding both per-OR minima (30) would wrongly prune the optimum of 50.
        graph = Graph(nodes("t", "y", "z", "own-y", "own-z", "s", s={"est_minutes": 20},
                            **{"own-y": {"est_minutes": 15}, "own-z": {"est_minutes": 15}}),
                      [group("t", "1", "y", "z"), group("y", "a", "own-y"), group("y", "b", "s"),
                       group("z", "a", "own-z"), group("z", "b", "s")])
        best = plan_routes(graph, goal("t"), {})[0]
        self.assertEqual((best["cost"], best["required"], best["exact"]),
                         (50.0, ("s", "t", "y", "z"), True))
        self.assertEqual(oracle_routes(graph, goal("t"), {})[0]["cost"], 50.0)

    def test_zero_budget_still_returns_a_feasible_route(self):
        graph, mids = pairs(30)
        routes = plan_routes(graph, goal("t"), {}, max_expansions=0)
        self.assertFalse(routes[0]["exact"])
        assert_closed(self, graph, ["t"], routes[0])
        graph, target = sparse(1)
        route = plan_routes(graph, target, {}, max_expansions=0)[0]
        assert_closed(self, graph, target["targets"], route)

    def test_incumbent_avoids_a_dead_end_below_the_cheap_option(self):
        graph = Graph(nodes("t", "a", "x", "b", b={"est_minutes": 90}),
                      [group("t", "A", "a"), group("t", "B", "b"), group("a", "1", "x")])
        routes = plan_routes(graph, goal("t"), {}, max_expansions=0, excluded={"x"})
        self.assertEqual(routes[0]["required"], ("b", "t"))
        both = Graph(nodes("t", "a", "x"), [group("t", "A", "a"), group("a", "1", "x")])
        self.assertEqual(plan_routes(both, goal("t"), {}, excluded={"x"}), [])

    def test_truncated_result_is_reproducible_across_input_order(self):
        first = plan_routes(*sparse(2), {}, max_expansions=3)
        second = plan_routes(*sparse(2, shuffled=True), {}, max_expansions=3)
        self.assertEqual(first, second)
