from datetime import date
import unittest

from .support import TODAY, row
from runtime.frontier.state import derive_state, satisfaction


class DeriveStateTest(unittest.TestCase):
    def test_no_evidence_is_unobserved_not_failure(self):
        got = derive_state([], TODAY)
        self.assertEqual((got["state"], got["best"], got["evidence_count"]), ("unobserved", "unobserved", 0))
        self.assertIsNone(got["last_counterevidence"])
        self.assertFalse(got["stale"] or got["due"] or got["recognized"])

    def test_assisted_or_recognition_never_above_partial(self):
        for assistance, mode in (("hinted", "routine"), ("revealed", "transfer"),
                                 ("unknown", "delayed"), ("none", "recognition")):
            got = derive_state([row("2026-06-10", assistance=assistance, mode=mode)], TODAY)
            self.assertEqual((got["state"], got["best"]), ("partial", "partial"), (assistance, mode))
            self.assertIsNone(got["last_independent"])
            self.assertEqual(satisfaction(got, "routine"), "gap")

    def test_failure_after_success_lowers_current_keeps_best(self):
        got = derive_state([row("2026-06-01", mode="transfer"),
                            row("2026-06-09", verdict="incorrect")], TODAY)
        self.assertEqual((got["current"], got["best"]), ("partial", "transfer"))
        self.assertEqual(got["last_independent"], "2026-06-01")
        self.assertEqual(got["last_counterevidence"], "2026-06-09")
        self.assertEqual(got["failures"], 1)

    def test_incorrect_latest_satisfies_no_level(self):
        got = derive_state([row("2026-06-10", verdict="incorrect")], TODAY)
        for level in ("recognition", "routine", "transfer", "delayed"):
            self.assertEqual(satisfaction(got, level), "gap", level)

    def test_recognition_level_accepts_hinted_but_not_revealed(self):
        hinted = derive_state([row("2026-06-10", assistance="hinted", mode="recognition")], TODAY)
        shown = derive_state([row("2026-06-10", assistance="revealed", mode="recognition")], TODAY)
        self.assertEqual(satisfaction(hinted, "recognition"), "done")
        self.assertEqual(satisfaction(shown, "recognition"), "gap")

    def test_delayed_success_on_a_later_day_is_retained(self):
        first = row("2026-06-01")
        self.assertEqual(derive_state([first, row("2026-06-09", mode="delayed")], TODAY)["state"], "retained")
        self.assertEqual(derive_state([first, row("2026-06-01", mode="delayed", key="b")], TODAY)["state"],
                         "demonstrated")

    def test_order_comes_from_timestamps(self):
        got = derive_state([row("2026-06-09", verdict="incorrect"), row("2026-06-01")], TODAY)
        self.assertEqual(got["state"], "partial")

    def test_due_and_stale(self):
        # Independent routine success: legacy interval 3 days.
        got = derive_state([row("2026-06-07")], TODAY)
        self.assertEqual((got["review_due"], got["due"], got["stale"]), ("2026-06-10", True, False))
        self.assertEqual(satisfaction(got, "routine"), "retrieve")
        fresh = derive_state([row("2026-06-09")], TODAY, recency_days=30)
        self.assertEqual((fresh["due"], fresh["stale"], satisfaction(fresh, "routine")), (False, False, "done"))
        old = derive_state([row("2026-06-08")], date(2026, 6, 10), recency_days=1)
        self.assertEqual((old["due"], old["stale"], satisfaction(old, "routine")), (False, True, "retrieve"))

    def test_weaker_success_preserves_level_specific_evidence(self):
        status = derive_state([row("2026-06-09"), row("2026-06-10", assistance="hinted")], TODAY)
        self.assertEqual(satisfaction(status, "routine"), "done")
        status = derive_state([row("2026-06-01", mode="transfer"), row("2026-06-10")], TODAY)
        self.assertEqual(satisfaction(status, "transfer"), "retrieve")
        self.assertEqual(status["levels"]["transfer"]["last_success"], "2026-06-01")
