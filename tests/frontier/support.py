"""Shared builders. Expected values in the tests are worked by hand, not recomputed."""
from datetime import date
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TODAY = date(2026, 6, 10)


def row(answered, verdict="correct", assistance="none", mode="routine", cap="x", key=None):
    return {"attempt_id": key or f"{cap}-{answered}-{mode}-{verdict}", "capability": cap,
            "answered": answered, "verdict": verdict, "assistance": assistance, "mode": mode}


def nodes(*ids, **extra):
    return [{"id": i, "kind": "capability", "title": i, **extra.get(i, {})} for i in ids]


def group(target, name, *members, optional=False):
    return {"target": target, "group": name, "members": list(members), "optional": optional,
            "source": "test"}


def goal(*targets, level="routine", **extra):
    return {"id": "g", "title": "g", "targets": list(targets), "level": level, **extra}


def done(*ids):
    """Fresh independent success today."""
    return {i: {"state": "demonstrated", "current": "demonstrated", "recognized": True,
                "evidence_count": 1, "failures": 0, "stale": False, "due": False,
                "last_attempt_date": str(TODAY), "last_independent": str(TODAY)} for i in ids}
