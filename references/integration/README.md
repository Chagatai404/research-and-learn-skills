# Portable intelligence integration contract (v1.0)

This is a provider-neutral exchange boundary for agent workflows, not an implementation of IlimniLab or a permission system. Standalone Claude Code, Codex and local-model usage remains unchanged. The host owns identity, permissions, retrieval, execution, authoritative event persistence and review. Do not share personal notes, learner records or institutional data in this public repository.

## Registry and invocation

The [manifest](manifest.json) covers all 17 skills. Handoffs are optional workflow calls (may be cyclic across distinct turns), not a dependency DAG. Context names are descriptive requirements, not permission grants. The [input](input.schema.json) and [output](output.schema.json) schemas use a versioned envelope and skill-specific payloads. Existing eight skills use adapter mode: their ordinary Markdown workflows remain primary; a structured caller maps them to the envelope only when requested. New skills support the envelope directly as an instruction contract. No provider runner or application adapter is implemented here. Video-playlist retains its richer [playlist schema](../video-playlist.schema.json); its portable envelope references that separately.

Host constructs input with execution ID, skill version, scope, permitted versioned records and constraints. A model receives only allowed context, returns a proposal; the host validates shape, semantics, source fidelity, permissions, actor authority, job/approval state and idempotency before writing. Never trust a model-generated scope, capability status, tool result, approval, or source reference. Only the runtime can establish what actually ran. User-specific IDs and evidence remain private.

A local validator checks schemas, request/result correlation and selected graph invariants. It cannot establish permissions, truth, scientific validity, link availability, real execution, or competency. For full schema validation install jsonschema explicitly in your own environment (no network/installation in the skill). Use:

```sh
python scripts/validate_skill_result.py INPUT.json OUTPUT.json
```

## Scope and proposal semantics

Input authorized_records are host-resolved references with kind, scope, version and locator. Include only permitted records; an absence does not reveal existence. Personal scope is keyed by user and workspace; project scope by project and workspace. An input can carry permitted other-scope source references for read-only context, but graph edges and evidence proposals must remain within the invocation scope. Evidence proposals are personal-only, provisional and require an exact authorized attempt and activity; a host records validated evidence independently after review. Design-mode assessments never propose evidence; no learner-facing rubric or answer key in the output. Never promote a claim or grant mastery by model assertion. No human approval is encoded in model output; approval_requests are requests.

Output references refer to input records or new graph proposal IDs where the contract allows. Artifact refs refer to input references; register newly produced artifacts through the host, then supply their actual IDs in a follow-up request or authorized snapshot. Do not pretend an unregistered artifact exists. Actual runs need host-issued evidence. A blocked/partial result is valid when limitations and unresolved work are explicit. An output status is workflow status, not evidence status.

## Graph ontology and migration

Use target -> prerequisite for requires; evidence -> claim for supports/contradicts; experiment -> hypothesis for tests; derived artifact -> input for derived_from; citing record -> source for cites. Preserve exact relation direction and type. Hard requires edges are acyclic; other relations may form cycles. Resolve aliases against current IDs rather than title equality. For demo TypeScript graph migration, prerequisite_of (prerequisite -> target) reverses to requires; supported_by (claim -> passage) reverses to supports only after a reviewed mapping that preserves the passage locator; from_source needs an explicit provenance mapping; result tests hypothesis is not automatically the same as experiment tests hypothesis. matches, demonstrates and attempt_of require native typed evidence mappings, not generic related_to. No automatic graph migration is shipped.

Proposed node vocabulary extends the current Rust subset. Record unsupported kinds as unresolved until canonical ontology and persistence are implemented; do not coerce. Canonical graph persistence and event records remain in the app, not the local SQLite profile. Local profile remains a standalone reference implementation; port through authorized migration and preserve original attempt revisions.

## Product mapping

Learning engine: concept-map, learn, prepare, assess, review-scheduler, resource-curation, video-playlist, manimgx. Research graph: research-map, research, literature-review, experiment, audit, notes-to-latex. Relay / Research Academy: knowledge-transfer + defend + assess + resource-curation + experiment. Context-assembly applies to all. Relay's coverage-loss calculation should be deterministic and independently tested; the skill provides a reviewable workflow, not a calibrated risk model. Atlas and Mission can consume consented coverage/task proposals; Living Curriculum can consume source-change and lesson proposals. Institutional features remain gated on consent and validation.

## Evaluation

See [behavioral cases](eval-cases.json). These are task specifications with expected invariants, not executed benchmark results. Evaluate with independent adjudication or deterministic checks, fixed inputs and model/version/budget records. Report both success and failure; assess quality, cost, latency, unsafe mutations, evidence inflation, and provider differences. Packaging and JSON validation are separate from behavioral evaluations.

## Integration order

1. Reconcile graph vocabulary/directions, typed persistence, event history and authorization in the application.
2. Implement host adapters, versioned input/output validation and independent checks; keep CLI compatibility.
3. Complete one source -> concept -> curated route -> independent attempt -> evidence -> updated roadmap vertical slice.
4. Extend research artifact -> claim -> audit -> human decision -> teach-back.
5. Connect approved project task requirements and consented competency summaries to Relay's deterministic coverage analysis; test actual transfer on fresh tasks.
6. Add renderer/execution workers, Mission, Atlas and Living Curriculum only behind existing product gates. No public/private repository coupling.

The skill outputs are proposals and are not production validated; the main application remains authoritative.
