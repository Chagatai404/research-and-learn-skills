---
name: review-scheduler
description: Plan adaptive retrieval, spaced review and independent transfer based on versioned observed learning evidence, recency and learner constraints.
---

# Review Scheduler

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Generate transparent review candidates from actual dates and evidence; distinguish retention from immediate practice and avoid invented psychometric estimates.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Retrieve authorized prior attempts, exact dates, capability IDs, assistance, task type, review state and learner constraints. Missing evidence is unobserved. Do not infer proficiency from attendance, time spent or unsubmitted answers.
2. Identify overdue, stale, weak or blocking capabilities based on a named, versioned scheduling policy. If existing standalone profile due dates are available, reuse them. Otherwise propose explicit heuristic intervals (e.g. next day after a gap, three days after independent routine success, seven after transfer) and label them as policy, not calibrated forgetting. Use the host's actual date/time and timezone; no fabricated last attempt.
3. Prioritize blocking gaps and due reviews by goal relevance, evidence quality and available time. Avoid penalizing inaccessible evidence, and do not imply delayed recall without a meaningful interval. Allow the learner to defer or change scope.
4. Generate fresh retrieval or transfer prompts with no revealed answers, appropriate difficulty and source references. Use assess for grading and preservation of assistance; a same-day retry is not delayed retention. New evidence changes scheduling only after host validation.
5. Return ordered review candidates, due dates or unknown, policy, reasons and next checks. Do not create reminders or mutate calendars/learner state unless explicitly authorized and supported by the host.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `policy`, `review_candidates`, `limitations_note`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: A correct answer after a revealed hint and a genuinely delayed independent recall have different review implications. Unknown dates do not produce invented due dates.
