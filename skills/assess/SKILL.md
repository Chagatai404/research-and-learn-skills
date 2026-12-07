---
name: assess
description: Design or grade independent learning assessments, diagnostic probes, derivations, implementation and transfer tasks; preserve assistance and provisional evidence.
---

# Assess

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Separate item design, submission and grading; bind evidence to exact prompt/rubric/response revisions. Never award mastery from model confidence.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Choose one capability and performance dimension, assumptions, intended difficulty and evidence sought. Identify prior assistance and distinguish diagnostic, routine, transfer and delayed retrieval. For a new item, prepare a versioned rubric, accepted equivalent reasoning and failure modes privately before displaying the prompt.
2. Separate design from grading. Design output intended for the learner contains only the prompt and allowed aids; send rubrics/solutions through a host-controlled private channel, never in the learner-facing payload. A standalone session without protected state must avoid claiming a secure independent assessment.
3. On submission bind exact prompt, rubric revision, response, time and assistance. Preserve the learner's words. If they ask for a hint or answer, record it before giving help. Do not grade a draft, leaked answer or absent response as independent.
4. Use deterministic checks or reproducible calculations where possible; open-ended model judgments remain provisional until reviewed by an authorized evaluator. Give criterion-level rationale and evidence, not an invented confidence or grade. Distinguish not assessed, incorrect, partial and correct.
5. Offer focused feedback and a genuinely fresh task after help; do not reveal unreleased solutions. Record the evidence proposal and its limits; the host validates the event and decides the derived state. Route retention to review-scheduler and targeted teaching to learn.

For handwritten worksheets and typed exercises in the goal workspace, follow the submission and proposal steps in the [workspace loop](../../references/workspace-loop.md). Assess only an explicitly submitted snapshot. Transcribe the page images faithfully and mark uncertain readings; the runtime validates and commits the proposal.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `mode`, `assessment_id`, `learner_prompt`, `criterion_results`, `evidence_note`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: The learner previously saw a solution, then gives the right answer. Do not classify as independent; use a fresh variant. An unverified free response is provisional.
