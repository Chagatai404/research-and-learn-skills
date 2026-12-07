---
name: research-map
description: Extract, reconcile and audit typed research graph proposals from papers, code, notebooks, runs, hypotheses, claims, tasks and decisions.
---

# Research Map

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Map artifact lineage and scientific reasoning with stable locators and scope; preserve alternatives, uncertainty and historical revisions.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Identify project question, permitted sources and exact revisions. Inventory raw records, methods, datasets, observables, outputs, author statements, decisions and open questions. Do not treat file names or comments as proof that a run occurred.
2. Extract atomic claims with population/system, conditions, units, method, inference and limitations. Separate quotation, user statement, extracted fact, AI interpretation and proposed claim. Trace each quantity to its source row, equation, code location or run manifest if accessible.
3. Resolve existing IDs and version links; return uncertain matches for review. Propose typed edges (experiment tests hypothesis, evidence supports or contradicts claim, claim cites source, artifact derived_from inputs, decision decides question, task requires capability). Use relation directions in the shared contract; do not turn co-occurrence into causation or support.
4. Compare claim scopes before flagging contradiction; preserve null findings, alternate explanations and decisions superseded by explicit revisions. Never silently replace an accepted decision or assert novelty from absence of search hits.
5. Audit dangling links, forbidden scopes and missing provenance. Return a proposed subgraph, source map, unresolved entities and candidate review tasks. Use literature-review or audit for validation, not automatic promotion.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `records`, `unresolved`, `scope_notes`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: Two papers have opposite findings in different regimes and a script lacks a run manifest. Do not mark a true contradiction or executed result; preserve both limitations.
