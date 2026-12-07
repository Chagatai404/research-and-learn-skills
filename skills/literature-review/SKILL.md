---
name: literature-review
description: Perform transparent scoped literature discovery, evidence extraction, critical synthesis, contradiction and research-gap candidate mapping.
---

# Literature Review

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Bound the search protocol and access depth; compare only compatible claims and report uncertain novelty.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Frame review question, system/population, methods, outcomes, dates, inclusion/exclusion and search scope. Distinguish rapid scoping/narrative review from a systematic review; do not claim systematic coverage without protocol and actual screening trail.
2. Search primary papers, review articles and neutral, competing, null-result terms across available public databases. Keep exact queries, dates, search locations, identifiers/versions, deduplicated candidates and reasons for exclusion. Do not disclose private research details in queries. If offline, provide a proposed search protocol with pending results.
3. Record access depth: full text, abstract, metadata or inaccessible. Extract atomic finding, method, comparator, regime, uncertainty and limitations at an exact locator. Do not infer full-text claims from snippets. Identify preprints, corrections and retractions when relevant and verified.
4. Compare compatible claims; document disagreements in method/scope versus outcome. Independently verify key evidence against primary sources and include strongest alternative explanation. Separate direct findings, transferred assumptions, proposed gaps and unresolved verification. Never imply no prior art solely because a bounded search found none.
5. Synthesize evidence by question, not a list of paper summaries. Provide candidate gaps and falsifying tests, limitations and next searches; use research-map for graph proposals and audit for critical checks. Keep researcher approval distinct.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `protocol`, `search_log`, `studies`, `synthesis`, `gap_candidates`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: A search returns only abstract-level access and a null result; keep access depth, report the null, and do not claim systematic completeness or novelty.
