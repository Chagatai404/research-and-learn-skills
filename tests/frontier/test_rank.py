import json
import unittest

from .support import ROOT, TODAY, done, goal, group, nodes, row
from runtime.frontier.graph import Graph
from runtime.frontier.rank import load_policy, next_actions
from runtime.frontier.state import derive_state


def act(graph, target, states, policy=None, **extra):
    return next_actions(graph, target, states, policy or load_policy(), today=TODAY, **extra)


def failed(cap, times):
    return {cap: derive_state([row("2026-06-10", verdict="incorrect", key=str(i)) for i in range(times)], TODAY)}


class RankTest(unittest.TestCase):
    def test_goal_can_consist_entirely_of_alternatives(self):
        graph = Graph(nodes("a", "b"), [group("choice", "first", "a"), group("choice", "second", "b")])
        target = {"id": "choice", "targets": [], "level": "routine"}
        result = act(graph, target, {})
        self.assertEqual(result["status"], "actions")
        self.assertEqual(len(result["route"]["required"]), 1)
        self.assertEqual(act(graph, target, {"b": {"current": "demonstrated"}})["status"], "complete")

    def test_policy_file(self):
        policy = json.loads((ROOT / "references/frontier/policy-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(policy["version"], "policy-v1")
        self.assertEqual(policy["weights"], {"goal": 0.40, "unblock": 0.25, "diagnostic": 0.20,
                                             "retention": 0.10, "reuse": 0.05})
        self.assertEqual(policy["diagnostic_cap"], 3)

    def test_priority_matches_hand_computation(self):
        # t needs p; both unseen. Only p is eligible: it serves the one target (goal 1),
        # unblocks 1 of 1 other required nodes (unblock 1), diagnoses an unseen node (1),
        # no retention, reuse 1 other goal -> 1/(1+1)=0.5.
        # numerator .40+.25+.20+0+.05*.5 = 0.875; denominator 5 + 2 + 1 = 8.
        graph = Graph(nodes("t", "p", p={"friction_minutes": 2, "cost_minutes": 1, "reuse": 1}),
                      [group("t", "1", "p")])
        got = act(graph, goal("t"), {})
        (action,) = got["actions"]
        self.assertEqual((got["status"], got["policy_version"], got["approximate"]), ("actions", "policy-v1", False))
        self.assertEqual((action["kind"], action["target"], action["minutes"]), ("diagnose", "p", 5.0))
        self.assertEqual(action["components"], {"goal_gain": 1.0, "unblock_gain": 1.0,
                         "diagnostic_value": 1.0, "retention_value": 0.0, "reuse_value": 0.5})
        self.assertAlmostEqual(action["priority"], 0.875 / 8)
        self.assertTrue(action["explanation"])

    def test_unresolved_hard_dependency_is_excluded_and_frontier_is_full(self):
        graph = Graph(nodes("t", "a", "b"), [group("t", "1", "a", "b")])
        got = act(graph, goal("t"), {}, limit=1)
        self.assertEqual((got["frontier"], len(got["actions"])), (["a", "b"], 1))
        self.assertEqual(got["actions"][0]["target"], "a")

    def test_only_goal_relevant_denominators(self):
        base = [group("t", "1", "p")]
        before = act(Graph(nodes("t", "p"), base), goal("t"), {})
        after = act(Graph(nodes("t", "p", "u", "v"), base + [group("u", "1", "v")]), goal("t"), {})
        self.assertEqual(before, after)

    def test_stale_success_means_retrieve_not_teach_and_no_ancestor_work(self):
        graph = Graph(nodes("t", "p"), [group("t", "1", "p")])
        states = {"t": derive_state([row("2026-06-09")], TODAY)}
        got = act(graph, goal("t", recency_days=0), states)
        self.assertEqual([(a["kind"], a["target"]) for a in got["actions"]], [("retrieve", "t")])
        self.assertEqual(got["status"], "actions")
        self.assertGreater(got["actions"][0]["components"]["retention_value"], 0)

    def test_completion_only_from_independent_success(self):
        graph = Graph(nodes("t"), [])
        self.assertEqual(act(graph, goal("t"), done("t"))["status"], "complete")
        for assistance, mode, kind in (("hinted", "routine", "practice"), ("revealed", "routine", "practice"),
                                       ("none", "recognition", "practice")):
            states = {"t": derive_state([row("2026-06-10", assistance=assistance, mode=mode)], TODAY)}
            got = act(graph, goal("t"), states)
            self.assertEqual((got["status"], got["actions"][0]["kind"]), ("actions", kind))

    def test_diagnostics_are_finite(self):
        graph = Graph(nodes("t"), [])
        self.assertEqual(act(graph, goal("t"), {})["actions"][0]["kind"], "diagnose")
        once = act(graph, goal("t"), failed("t", 1))["actions"][0]
        self.assertEqual(once["kind"], "teach")
        self.assertIn("diagnose", [a["kind"] for a in once["alternatives"]])
        capped = act(graph, goal("t"), failed("t", 3))["actions"][0]
        self.assertEqual(capped["kind"], "clarify")
        self.assertNotIn("diagnose", [a["kind"] for a in capped["alternatives"]])

    def test_expensive_action_over_budget_offers_diagnostic(self):
        graph = Graph(nodes("t"), [])
        got = act(graph, goal("t", budget_minutes=10), failed("t", 1))
        self.assertEqual(got["actions"][0]["kind"], "diagnose")
        none = act(graph, goal("t", budget_minutes=10), failed("t", 3), policy=load_policy())
        self.assertEqual([a["kind"] for a in none["actions"]], ["clarify"])
        blocked = act(graph, goal("t", budget_minutes=1), {})
        self.assertEqual((blocked["status"], blocked["actions"]), ("blocked", []))
        self.assertIn("budget", blocked["reason"])

    def test_no_feasible_route_is_blocked_with_reason(self):
        graph = Graph(nodes("t", "p"), [group("t", "1", "p")])
        policy = {**load_policy(), "unauthorized": ["p"]}
        got = act(graph, goal("t"), {}, policy=policy)
        self.assertEqual((got["status"], got["actions"], got["route"]), ("blocked", [], None))
        self.assertIn("p", got["reason"])
        self.assertIn("unknown", act(graph, goal("zzz"), {})["reason"])
        self.assertEqual(act(graph, goal(), {})["status"], "blocked")

    def test_task_nodes_need_approval(self):
        graph = Graph([{"id": "job", "kind": "task", "title": "job"}], [])
        self.assertEqual(act(graph, goal("job"), {})["actions"][0]["kind"], "approve")
        policy = {**load_policy(), "authorized_tasks": ["job"]}
        self.assertEqual(act(graph, goal("job"), {}, policy=policy)["actions"][0]["kind"], "research_task")

    def test_pending_attempt_is_resumed_first(self):
        graph = Graph(nodes("t", "p"), [group("t", "1", "p")])
        got = act(graph, goal("t"), {}, pending={"id": "a1", "capability": "t"})
        self.assertEqual([(a["kind"], a["target"]) for a in got["actions"]], [("resume", "t")])

    def test_delayed_level_waits_for_a_later_day(self):
        graph = Graph(nodes("t"), [])
        today = {"t": derive_state([row("2026-06-10")], TODAY)}
        earlier = {"t": derive_state([row("2026-06-09")], TODAY)}
        self.assertEqual(act(graph, goal("t", level="delayed"), today)["actions"][0]["kind"], "defer")
        self.assertEqual(act(graph, goal("t", level="delayed"), earlier)["actions"][0]["kind"], "retrieve")
        self.assertEqual(act(graph, goal("t", level="transfer"), earlier)["actions"][0]["kind"], "transfer")

    def test_goal_weight_override_is_logged_and_ties_break_by_id(self):
        graph = Graph(nodes("b", "a"), [])
        policy = {**load_policy(), "goal_overrides": {"g": {"diagnostic": 0.0}}}
        got = act(graph, goal("b", "a"), {}, policy=policy)
        self.assertEqual([a["target"] for a in got["actions"]], ["a", "b"])
        self.assertEqual(got["weight_overrides"], {"diagnostic": 0.0})
        # goal_gain 1/2 x .40, nothing else, over 5 minutes.
        self.assertAlmostEqual(got["actions"][0]["priority"], 0.20 / 5)

    def test_budget_selects_retained_feasible_route(self):
        graph = Graph(nodes("t", "a", "b", a={"est_minutes": 1, "friction_minutes": 4},
                            b={"est_minutes": 20}), [group("t", "1", "a"), group("t", "2", "b")])
        result = act(graph, goal("t", budget_minutes=5), {})
        self.assertEqual(result["status"], "actions")
        self.assertEqual(result["actions"][0]["target"], "b")
        self.assertEqual(result["route"]["alternatives"][0]["cost"], 5 + 10)

    def test_invalid_node_costs_are_rejected(self):
        for field in ("est_minutes", "friction_minutes", "cost_minutes"):
            for value in (-1, float("nan"), float("inf"), -float("inf")):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    Graph(nodes("a", a={field: value}), [])

    def test_routine_retrieval_cannot_refresh_transfer(self):
        graph = Graph(nodes("t", "p"), [group("t", "1", "p")])
        state = derive_state([row("2026-06-08", mode="transfer"), row("2026-06-10")], TODAY)
        result = act(graph, goal("t", level="transfer", recency_days=1), {"t": state})
        self.assertEqual(result["frontier"], ["t"])
        self.assertEqual(result["actions"][0]["kind"], "retrieve")
