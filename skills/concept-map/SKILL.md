---
name: concept-map
description: Extract and reconcile source-grounded concepts, measurable capabilities and prerequisite dependencies; build or audit a learning graph without granting mastery.
---

# Concept Map

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Extract concepts and capabilities with evidence locators; distinguish required dependencies from related ideas. Resolve aliases against supplied IDs. Return proposals and unresolved ambiguities, not a committed graph.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Identify the requested scope and source versions; use [context assembly](../context-assembly/SKILL.md) for authorized material. Inspect relevant page images, equations and definitions when text is inadequate.
2. Extract concept definitions separately from measurable capabilities (verb + object + conditions). Include original locator and depth. Keep mere headings, incidental mentions and resources out of the concept graph unless useful. Label source-extracted statements versus interpretations.
3. Compare candidates against existing scoped nodes and aliases. Record exact matches, uncertain matches and possible duplicates; never merge similar terms automatically. Propose only meaningful additions. Explain why each prerequisite changes the ability to perform the target capability; distinguish hard prerequisite, useful background and related topic.
4. Use the common target-requires-prerequisite direction. Check proposed hard dependencies with existing graph edges for cycles, self loops, missing endpoints and unsupported scope. If a cycle reflects mutual teaching order, report it and propose decomposition or mark related instead. Preserve source order as a separate curriculum attribute.
5. Return an inventory with source locators, dependency rationales, scope and unresolved decisions. Give a topological study route when feasible; an incomplete graph is not proof the learner knows or lacks anything. Hand off to prepare or resource-curation. Host validates and commits proposals only after reconciliation.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `objectives`, `dependency_notes`, `unresolved`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: A syllabus contains entanglement after tensor products, two aliases and a circular proposed edge. Resolve aliases with evidence, keep a true prerequisite, and reject the cycle.
