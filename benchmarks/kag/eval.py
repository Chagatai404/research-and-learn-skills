"""Compare lexical `ask` with hybrid `retrieve` on labelled questions.

Usage:
    python benchmarks/kag/eval.py QUESTIONS.json --kag-db kag.sqlite3 [--profile profile.sqlite3]
    python benchmarks/kag/eval.py benchmarks/kag/questions.example.json --demo

QUESTIONS.json is [{"question", "scope_id", "relevant": [locator substrings]}]. A passage is a hit
when its locator contains any listed substring. The report is JSON with measured values only.
Questions may carry "tags" (a list of names); the report then adds "by_tag" with the same measures
for the questions under each tag.
"""

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.kag import knowledge, retrieve, store  # noqa: E402
from runtime.knowledge import store as profile_store  # noqa: E402


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def _first_hit(locators, relevant):
    for rank, locator in enumerate(locators, 1):
        if any(needle in locator for needle in relevant):
            return rank
    return None


def _summarise(ranks, latencies):
    count = len(ranks)
    return {
        "questions": count,
        "hit@1": sum(1 for r in ranks if r == 1) / count,
        "hit@5": sum(1 for r in ranks if r is not None and r <= 5) / count,
        "mrr": sum(1 / r for r in ranks if r) / count,
        "latency_ms_p50": round(statistics.median(latencies) * 1000, 3),
        "latency_ms_p95": round(_percentile(latencies, 0.95) * 1000, 3),
    }


def evaluate(questions, kag_db, profile_db=None, limit=8):
    runs = {"lexical_ask": ([], []), "retrieve": ([], [])}
    tagged = {}
    for item in questions:
        scope, relevant = item.get("scope_id"), item["relevant"]
        started = time.perf_counter()
        lexical = store.ask(kag_db, item["question"], scope, limit)["passages"]
        runs["lexical_ask"][1].append(time.perf_counter() - started)
        runs["lexical_ask"][0].append(_first_hit([p["locator"] for p in lexical], relevant))
        started = time.perf_counter()
        hybrid = retrieve.retrieve(kag_db, item["question"], profile_db, scope, limit=limit)["passages"]
        runs["retrieve"][1].append(time.perf_counter() - started)
        runs["retrieve"][0].append(_first_hit([p["locator"] for p in hybrid], relevant))
        for tag in set(item.get("tags", ())):
            tagged.setdefault(tag, []).append(len(runs["retrieve"][0]) - 1)
    report = {name: _summarise(*values) for name, values in runs.items()}
    if tagged:
        report["by_tag"] = {
            tag: {name: _summarise([ranks[i] for i in rows], [latencies[i] for i in rows])
                  for name, (ranks, latencies) in runs.items()}
            for tag, rows in sorted(tagged.items())}
    return report


def _demo(workdir):
    """Build the synthetic corpus and profile the example questions refer to."""
    root = workdir / "corpus"
    root.mkdir()
    (root / "gates.md").write_text("The Hadamard gate puts a qubit into an equal superposition.")
    (root / "walsh.md").write_text("The Walsh transform on one wire is a rotation of the sphere.")
    (root / "qubit.md").write_text("A qubit is a two level system with a unit state vector.")
    (root / "noise.md").write_text("Gates in a garden fence work loose when the hinge rusts.")
    kag_db, profile = workdir / "kag.sqlite3", workdir / "profile.sqlite3"
    store.add_source(kag_db, root, "course", "DEMO")
    store.ingest(kag_db)
    db = profile_store.open_store(profile, backup_dir=workdir / "backups")
    profile_store.admit_node(db, "concept", "had", "Hadamard gate", "demo", "retrieval", ["Walsh transform"])
    profile_store.admit_node(db, "concept", "qb", "Qubit", "demo", "retrieval")
    profile_store.add_group(db, "had", "needs-qubit", ["qb"], "demo")
    db.commit()
    db.close()
    knowledge.link(kag_db, profile)
    return kag_db, profile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("questions", type=Path)
    parser.add_argument("--kag-db", type=Path, default=store.DEFAULT_DB)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--demo", action="store_true",
                        help="build a synthetic corpus in a temp folder and evaluate against it")
    args = parser.parse_args(argv)
    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    if not questions:
        raise SystemExit("no questions to evaluate")
    if args.demo:
        with tempfile.TemporaryDirectory() as workdir:
            kag_db, profile = _demo(Path(workdir))
            report = evaluate(questions, kag_db, profile, args.limit)
    else:
        report = evaluate(questions, args.kag_db, args.profile, args.limit)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
