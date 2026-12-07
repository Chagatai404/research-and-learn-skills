---
name: knowledge-transfer
description: Plan Relay-style evidence-based handoffs, task dependency coverage and counterfactual knowledge continuity; assess recipients without exposing private learning records.
---

# Knowledge Transfer

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Use consented competency coverage and actual task dependencies; simulate hypothetical unavailability as a coverage indicator, not a personnel risk score.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Resolve project critical tasks, deliverables, artifact revisions, prerequisite capability sets, authorized team coverage and explicit sharing consent. Keep private attempts and personal histories separate. Never infer hidden expertise or evaluate employment suitability.
2. For each capability/task, distinguish known independent, assisted, self-declared, stale and unknown evidence. Define coverage threshold and time window with the user or clearly label a proposed policy; use AND/OR dependencies as documented. Do not treat missing evidence as incompetence.
3. Run a deterministic what-if analysis on provided consented records: remove the explicitly named availability scenario, calculate remaining verified coverage for required capabilities and propagate blockers through the task DAG. Report unknown/uncertain coverage separately; avoid probabilities or critical-path durations without data. For a privacy-restricted group, use approved aggregates or withhold the inference. Do not rank individuals.
4. Prioritize uncovered critical tasks; propose handoff modules with exact artifact/version, required capability, sender/recipient role (only explicit consent), practice, acceptance criterion, independent reproduction or transfer check, review and rollback/backup route. Use prepare/resource-curation for learning material; use defend/assess for validation.
5. Human approves handoff plan and assignments. Completion of documentation or watching is exposure only. Recompute coverage after validated, shared evidence and retain original scenario. Return coverage assumptions, uncovered/uncertain tasks and versioned transfer proposals; no automatic personnel decisions.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `scenario`, `coverage`, `handoff_tasks`, `uncertainties`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: Three consented fictional roles cover calibration; removal of the sole independent operator leaves a gap. Assisted exposure cannot close it; private records must not be inferred.
