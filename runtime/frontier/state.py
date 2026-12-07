"""Ordinal learner state for one capability (ADR-0001 D4). Same rules as profile.status()."""
from __future__ import annotations

from datetime import date, timedelta

from runtime.contracts import REQUIRED_LEVELS, STATE_RANK

# Legacy review intervals in days: miss, developing, independent, transfer, retained.
INTERVALS = (1, 1, 3, 7, 21)


def derive_state(evidence: list, today: date, recency_days: int | None = None) -> dict:
    """Derive one capability's state from its EvidenceSummary rows (latest grade revisions).

    The latest attempt sets the current state; `best` is the maximum ever reached. Rows are
    ordered by `answered`; ties keep input order, so pass them in legacy history order.
    An incorrect latest attempt is "partial" (attempted, not unknown) with recognized=False,
    while scheduling uses the qualifying history for each requested level.
    """
    rows = sorted(evidence, key=lambda item: item["answered"])
    current = best = "unobserved"
    independent = counter = latest = review_due = None
    recognized, failures = False, 0
    levels = {level: {"last_success": None, "last_counter": None, "satisfied": False,
                      "review_due": None, "due": False, "stale": False} for level in REQUIRED_LEVELS}
    for item in rows:
        latest = day = date.fromisoformat(item["answered"][:10])
        verdict, assistance, mode = item["verdict"], item["assistance"], item["mode"]
        recognized = verdict == "correct" and assistance != "revealed"
        failures = 0 if verdict == "correct" else failures + 1
        if verdict != "correct":
            counter = day
            current, score = "partial", 0 if verdict == "incorrect" else 1
        elif assistance != "none" or mode == "recognition":
            current, score = "partial", 1
        else:
            current, score = "demonstrated", 2
            if mode == "transfer":
                current, score = "transfer", 3
            if mode == "delayed" and independent and day > independent:
                current, score = "retained", 4
            independent = day
        review_due = day + timedelta(days=INTERVALS[score])
        successes = set()
        if recognized:
            successes.add("recognition")
        if score >= 2:
            successes.add("routine")
        if current == "transfer":
            successes.add("transfer")
        if current == "retained":
            successes.add("delayed")
        for level in successes:
            levels[level].update(last_success=day.isoformat(), satisfied=True,
                                 review_due=review_due.isoformat(), due=review_due <= today,
                                 stale=is_stale(day, True, today, recency_days))
        if verdict != "correct":
            affected = {"recognition": REQUIRED_LEVELS, "routine": ("routine", "transfer", "delayed"),
                        "transfer": ("transfer",), "delayed": ("delayed",)}[mode]
            for level in affected:
                levels[level].update(last_counter=day.isoformat(), satisfied=False)
        best = max(best, current, key=STATE_RANK.__getitem__)

    def text(value):
        return value.isoformat() if value else None

    return {"levels": levels, "state": current, "current": current, "best": best, "recognized": recognized,
            "failures": failures, "evidence_count": len(rows),
            "last_attempt_date": text(latest), "last_independent": text(independent),
            "last_counterevidence": text(counter), "review_due": text(review_due),
            "stale": is_stale(latest, recognized, today, recency_days),
            "due": review_due is not None and review_due <= today}


def is_stale(latest: date | None, recognized: bool, today: date, recency_days: int | None) -> bool:
    """A success older than the goal's recency window. Failures are never "stale"."""
    return bool(recognized and latest and recency_days is not None
                and (today - latest).days > recency_days)


def satisfaction(status: dict | None, level: str) -> str:
    """"done", "retrieve" (level met but stale or due) or "gap" (level not met)."""
    status = status or {}
    if "levels" in status:
        record = status["levels"][level]
        if not record["satisfied"]:
            return "gap"
        return "retrieve" if record["stale"] or record["due"] else "done"
    rank = STATE_RANK[status.get("current") or status.get("state") or "unobserved"]
    met = rank >= STATE_RANK[REQUIRED_LEVELS[level]]
    if level == "recognition":
        met = met and status.get("recognized", rank >= STATE_RANK["demonstrated"])
    if not met:
        return "gap"
    return "retrieve" if status.get("stale") or status.get("due") else "done"
