import unittest

from .support import done, goal, group, nodes
from runtime.frontier.graph import CycleError, Graph
from runtime.frontier.planner import backward_slice, oracle_routes, plan_routes


class GraphTest(unittest.TestCase):
    def test_cycle_rejected_with_path(self):
        graph = Graph(nodes("a", "b", "c"), [group("a", "1", "b"), group("b", "1", "c"),
                                             group("c", "1", "a")])
        with self.assertRaises(CycleError) as caught:
            graph.validate()
        self.assertEqual(caught.exception.path, ["a", "b", "c", "a"])

    def test_cycle_across_or_alternatives_rejected_optional_cycle_allowed(self):
        with self.assertRaises(CycleError):
            Graph(nodes("a", "b", "c"), [group("a", "1", "c"), group("a", "2", "b"),
                                         group("b", "1", "a")]).validate()
        Graph(nodes("a", "b"), [group("a", "1", "b"), group("b", "o", "a", optional=True)]).validate()

    def test_unknown_member_and_duplicate_group_rejected(self):
        with self.assertRaises(ValueError):
            Graph(nodes("a"), [group("a", "1", "missing")])
        with self.assertRaises(ValueError):
            Graph(nodes("a", "b"), [group("a", "1", "b"), group("a", "1", "b")])

    def test_legacy_rows_of_a_target_form_one_and_group(self):
        rows = [{"target": "t", "prereq": p, "reason": "r"} for p in ("q", "p")]
        graph = Graph.from_legacy([{"id": i, "title": i} for i in ("t", "p", "q")], rows)
        (only,) = graph.alternatives("t")
        self.assertEqual((only["group"], only["members"]), ("legacy", ["p", "q"]))
        self.assertEqual(plan_routes(graph, goal("t"), {})[0]["required"], ("p", "q", "t"))

    def test_legacy_rows_join_every_authored_group(self):
        graph = Graph.from_legacy(
            [{"id": i, "title": i} for i in ("t", "p", "a", "b", "o")],
            [{"target": "t", "prereq": "p", "reason": "r"}],
            groups=[group("t", "A", "a"), group("t", "B", "b"), group("t", "O", "o", optional=True)])
        self.assertEqual([(g["group"], g["members"]) for g in graph.alternatives("t")],
                         [("A", ["a", "p"]), ("B", ["b", "p"])])


class PlannerTest(unittest.TestCase):
    def test_or_alternative_is_not_credited_as_both(self):
        # t needs rank (10 min) OR factorization (30 min).
        graph = Graph(nodes("t", "rank", "factor", factor={"est_minutes": 30}),
                      [group("t", "via-rank", "rank"), group("t", "via-factor", "factor")])
        routes = plan_routes(graph, goal("t"), {})
        self.assertEqual([(r["required"], r["cost"]) for r in routes],
                         [(("rank", "t"), 20.0), (("factor", "t"), 40.0)])
        self.assertEqual(routes[0]["choices"], {"t": "via-rank"})
        self.assertTrue(routes[0]["exact"])

    def test_shared_prerequisite_counted_once(self):
        # Hand count: t, a, b, s = 4 x 10 min.
        graph = Graph(nodes("t", "a", "b", "s"), [group("t", "1", "a", "b"), group("a", "1", "s"),
                                                  group("b", "1", "s")])
        self.assertEqual(plan_routes(graph, goal("t"), {})[0]["cost"], 40.0)

    def test_sharing_beats_locally_cheapest_choice(self):
        # x is forced through s. y may use own (15) or s (20, but already paid).
        graph = Graph(nodes("x", "y", "s", "own", s={"est_minutes": 20}, own={"est_minutes": 15}),
                      [group("x", "1", "s"), group("y", "own", "own"), group("y", "shared", "s")])
        best = plan_routes(graph, goal("x", "y"), {})[0]
        self.assertEqual((best["required"], best["cost"]), (("s", "x", "y"), 40.0))
        self.assertEqual(oracle_routes(graph, goal("x", "y"), {})[0]["cost"], 40.0)

    def test_directly_demonstrated_target_needs_no_ancestor_work(self):
        graph = Graph(nodes("t", "p", "q"), [group("t", "1", "p"), group("p", "1", "q")])
        got = backward_slice(graph, goal("t"), done("t"))
        self.assertEqual((got["nodes"], got["satisfied"], got["unresolved"]), (["t"], ["t"], []))
        self.assertEqual(plan_routes(graph, goal("t"), done("t"))[0]["required"], ())

    def test_slice_stops_at_satisfied_and_ignores_optional(self):
        graph = Graph(nodes("t", "p", "q", "o"), [group("t", "1", "p"), group("p", "1", "q"),
                                                  group("t", "bg", "o", optional=True)])
        got = backward_slice(graph, goal("t"), done("p"))
        self.assertEqual((got["nodes"], got["satisfied"], got["unresolved"]), (["p", "t"], ["p"], ["t"]))

    def test_tie_break_is_reproducible_regardless_of_input_order(self):
        groups = [group("t", "z", "b"), group("t", "a", "c")]
        first = plan_routes(Graph(nodes("t", "b", "c"), groups), goal("t"), {})
        second = plan_routes(Graph(nodes("c", "b", "t"), groups[::-1]), goal("t"), {})
        self.assertEqual(first, second)
        self.assertEqual(first[0]["required"], ("b", "t"))

    def test_unrelated_mutation_does_not_change_route(self):
        base = [group("t", "1", "a"), group("t", "2", "b")]
        before = plan_routes(Graph(nodes("t", "a", "b"), base), goal("t"), {})
        after = plan_routes(Graph(nodes("t", "a", "b", "u", "v"), base + [group("u", "1", "v")]),
                            goal("t"), {})
        self.assertEqual(before, after)

    def test_truncated_search_is_flagged_approximate(self):
        graph = Graph(nodes("t", "a", "b"), [group("t", "1", "a"), group("t", "2", "b")])
        routes = plan_routes(graph, goal("t"), {}, max_expansions=1)
        self.assertTrue(routes)
        self.assertFalse(routes[0]["exact"])

    def test_excluded_and_unknown_nodes_make_routes_infeasible(self):
        graph = Graph(nodes("t", "a"), [group("t", "1", "a")])
        self.assertEqual(plan_routes(graph, goal("t"), {}, excluded={"a"}), [])
        self.assertEqual(plan_routes(graph, goal("nope"), {}), [])

    def test_oracle_refuses_large_graphs(self):
        ids = [f"n{i}" for i in range(14)]
        groups = [group(f"n{i}", g, "leaf") for i in range(13) for g in ("1", "2")]
        graph = Graph(nodes(*ids, "leaf"), groups)
        with self.assertRaises(ValueError):
            oracle_routes(graph, goal(*ids[:13]), {})

    def test_groups_on_the_goal_id_are_alternatives_for_the_goal(self):
        graph = Graph(nodes("t", "a", "b", b={"est_minutes": 4}),
                      [group("g", "1", "a"), group("g", "2", "b")])
        best = plan_routes(graph, goal("t"), {})[0]
        self.assertEqual((best["required"], best["cost"], best["choices"]),
                         (("b", "t"), 14.0, {"g": "2"}))
