---
name: experiment
description: Design, review or execute a bounded, reproducible scientific experiment or interactive learning investigation under explicit authorization.
---

# Experiment

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Use versioned plan, approvals, controlled execution and run provenance; separate scientific results from learner evidence.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Establish question, hypothesis, system/population, outcome, units, comparison and falsifier. Choose smallest discriminating test; distinguish observation, simulation, measurement, worked example and controlled intervention.
2. Design a versioned plan with data and code revisions, split/holdout policy, variables/controls, method, metric, uncertainty, seeds, resource budget, safe tools, stop conditions and expected artifacts. For learning, include learner-owned prediction and a rubric-backed independent task; do not reveal held-out answers.
3. Review assumptions, ethics, safety, confounding, leakage and feasibility using the relevant [method lens](../../references/methods.md). Require explicit authorization for the exact plan revision, data/tool permissions and budget before any external execution. A plan or user request alone does not authorize a changed plan, arbitrary shell/network access or hazardous lab work. If no execution tool or approval is available, deliver the plan only.
4. Use allowlisted isolated tools within the approved scope. Record actual command/tool, environment, data fingerprints, seeds, run IDs, stdout/errors, output artifacts and tolerances; stop on failure or budget limit. Never synthesize results for missing runs. Reproduce decisive values through audit where feasible.
5. Interpret with scoped claims, uncertainties, limitations and alternative explanations. For learning, assess the learner's own interpretation separately via assess. Return run references and proposals, not accepted conclusions. Preserve failed runs and ask for fresh approval before changed methods or additional spending.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `plan_revision`, `run_status`, `run_refs`, `result_notes`, `next_actions`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: A learner selects a confounded comparison, and execution approval is missing. Return a plan and a diagnostic; do not run or invent a causal result.
