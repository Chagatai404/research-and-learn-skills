"""Validate portable skill envelopes; no authorization, execution or truth claims."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "references" / "integration"


def load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def validate(request, result):
    try:
        from jsonschema import Draft202012Validator, FormatChecker
    except ImportError as exc:
        raise RuntimeError("Optional validation dependency missing: install jsonschema explicitly.") from exc
    for name, data in (("input.schema.json", request), ("output.schema.json", result)):
        schema = load(name)
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    for key in ("schema_version", "skill_id", "skill_version", "execution_id"):
        if request[key] != result[key]:
            raise ValueError(f"correlation mismatch: {key}")
    manifest = {m["id"]: m for m in load("manifest.json")["skills"]}
    if manifest[request["skill_id"]]["version"] != request["skill_version"]:
        raise ValueError("unsupported skill version")
    records = {r["id"]: r for r in request["authorized_records"]}
    if len(records) != len(request["authorized_records"]):
        raise ValueError("duplicate authorized record ID")
    graph = result["graph_proposals"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    if len(nodes) != len(graph["nodes"]) or set(nodes) & set(records):
        raise ValueError("duplicate or colliding proposal IDs")
    local = {k: v["kind"] for k, v in records.items() if v["scope"] == request["scope"]}
    local.update({k: v["kind"] for k, v in nodes.items()})
    def check_refs(refs):
        if not set(refs) <= records.keys():
            raise ValueError("unknown source/artifact reference")
    check_refs(result["source_refs"])
    check_refs(result["artifact_refs"])
    for node in nodes.values():
        check_refs(node["source_refs"])
    edge_keys = set()
    deps = {}
    for edge in graph["edges"]:
        a, b, relation = edge["from"], edge["to"], edge["relation"]
        check_refs(edge["source_refs"])
        if a == b or a not in local or b not in local:
            raise ValueError("self-loop, dangling endpoint or cross-scope graph proposal")
        key = (a, b, relation)
        if key in edge_keys:
            raise ValueError("duplicate edge")
        edge_keys.add(key)
        if relation == "requires":
            deps.setdefault(a, set()).add(b)
        if relation == "tests" and (local[a], local[b]) != ("experiment", "hypothesis"):
            raise ValueError("tests must point from experiment to hypothesis")
        if relation == "cites" and local[b] != "source":
            raise ValueError("cites must target a source")
        if relation == "decides" and local[a] != "decision":
            raise ValueError("decides must originate at a decision")
    active, done = set(), set()
    def visit(n):
        if n in active:
            raise ValueError("proposed prerequisite cycle")
        if n in done:
            return
        active.add(n)
        for child in deps.get(n, ()):
            visit(child)
        active.remove(n)
        done.add(n)
    for n in deps:
        visit(n)
    if result["evidence_proposals"] and request["scope"]["kind"] != "personal":
        raise ValueError("learning evidence must be personal")
    if request["skill_id"] == "assess":
        p = request["parameters"]
        if p["mode"] != result["payload"]["mode"]:
            raise ValueError("assessment mode mismatch")
        if p["mode"] == "design" and (result["evidence_proposals"] or result["payload"]["criterion_results"]):
            raise ValueError("design cannot grade or propose evidence")
        for e in result["evidence_proposals"]:
            for k in ("capability_id", "activity_ref", "attempt_ref", "rubric_version", "assistance"):
                if e[k] != p[k]:
                    raise ValueError(f"assessment evidence does not match request: {k}")
    for e in result["evidence_proposals"]:
        if local.get(e["capability_id"]) != "capability" or local.get(e["activity_ref"]) != "activity":
            raise ValueError("evidence requires local capability and activity")
        if records.get(e["attempt_ref"], {}).get("kind") != "attempt" or records[e["attempt_ref"]]["scope"] != request["scope"]:
            raise ValueError("evidence requires existing local attempt reference")
    if request["skill_id"] == "experiment" and result["payload"]["run_status"] == "executed":
        p = request["parameters"]
        if not (p["mode"] == "execute" and request["constraints"]["execution_allowed"] and p["approval_ref"] in records and p["plan_revision"] and p["plan_revision"] == result["payload"]["plan_revision"]):
            raise ValueError("executed status lacks matching approved execution request")
        if not result["payload"]["run_refs"] or any(records.get(x, {}).get("kind") != "run" for x in result["payload"]["run_refs"]):
            raise ValueError("executed status requires host-supplied run records")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        validate(json.loads(args.input.read_text(encoding="utf-8")),
                 json.loads(args.output.read_text(encoding="utf-8")))
    except Exception as exc:
        parser.exit(1, f"Invalid or blocked: {exc}\n")
    print("Shape and selected local invariants passed; host authorization and semantic review still required.")


if __name__ == "__main__":
    main()
