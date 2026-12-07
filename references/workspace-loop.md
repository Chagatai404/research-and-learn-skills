# Goal-directed workspace loop (agent guide)

Use this guide when the learner has a goal, says "continue", asks for a worksheet or tablet
exercise, or works in the Obsidian `Research and Learn/` workspace. Run commands from the
installed plugin root as `python scripts/workspace.py ...`. Every command prints JSON. The profile
is the same one `scripts/profile.py` uses, and the legacy commands keep working on it.

## Continue (one sentence from the learner is enough)
1. Run `python scripts/workspace.py next [GOAL]`.
   - `status: resume`: a pending attempt exists. Show its question and wait for the answer, or for
     the worksheet submission.
   - `status: actions`: present `actions[0]` with its `explanation`. Offer the next one or two as
     alternatives. The learner may override the order, but that never marks anything as learned.
   - `status: confirmation_required`: ask the learner to verify the stated conditions, then record their decision with `goal confirm ID REASON`.
   - `status: complete`: summarise the evidence that closed the goal.
   - `status: blocked`: explain the `reason` and propose the smallest clarifying step.
   - `status: no_goal`: help phrase one goal (outcome, completion criteria, level).
2. Teach only for `teach`. For `diagnose`, ask one discriminating question, and stop after a few
   (the frontier enforces a cap). For `retrieve`, a stale success needs a quick retrieval check,
   not a new lesson.

## Building the minimal graph
- `admit KIND ID TITLE --source LOCATOR --purpose PURPOSE` admits a node only if it changes routing,
  assessment, research or retrieval. A `proposed` result means a possible duplicate: show the
  matches and ask the learner. Never force-admit to make the graph larger.
- `requires TARGET GROUP MEMBER... --source LOCATOR` adds one AND group. Several groups on the
  same target are alternative routes (for example, Schmidt rank OR factorisation). Use
  `--optional` for background reading that must never block.
- `goal add ID TITLE --target CAP [--level recognition|routine|transfer|delayed] [--recency-days N]`.

A goal may contain only alternatives. For example, `goal add methods "Choose a method" --alternative alpha beta --alternative gamma` accepts either both alpha and beta or gamma alone. Any repeated `--target` values remain mandatory. Add project-specific requirements with `requires ... --scope NAME`. Legacy prerequisite records belong to the personal scope. Capability identities are shared. Reuse counts other active goals in the same scope that can reach the capability through mandatory targets or hard prerequisite groups.

Use `--scope NAME` on goal creation and `project` for a project-specific evidence view. A projected vault is bound to its scope.

## Research goals

1. Admit each task with `admit task ID TITLE --source PROTOCOL_LOCATOR --purpose research`. Create a goal with one `--target TASK` per required task. Use `requires` to record task dependencies.
2. Follow `next GOAL`. For an `approve` action, record the researcher's explicit authorization with `task approve GOAL TASK AUTHORIZATION`. Run the approved scope when the route offers `research_task`.
3. After reviewing the result with the researcher, run `task decide GOAL TASK supported|rejected|inconclusive|deferred EVIDENCE_LOCATOR`. A deferred task needs a locator for the recorded decision to defer it. When the required route has decisions, `next GOAL` can close the goal even when the result is null. These decisions satisfy research tasks and record no learner grades or competence.

## Typed exercise
1. `practice CAP "QUESTION" --goal GOAL --rubric "PRIVATE CRITERIA"`. Use `--mode` to declare recognition, routine, transfer or delayed at opening. Never show the rubric.
2. After the learner's explicit submission, write a proposal and run `submit PROPOSAL.json`. The
   proposal fields are `attempt_id`, `scope`, `response` (exact words), `verdict`, `assistance`,
   `mode`, `rationale`, `criteria[{id, verdict, note}]`, `transcription_confidence` and `assessor`.
   A free-text rubric uses one criterion with ID `c1`. For a structured JSON rubric, include its criterion IDs exactly once each.
   Copy `rubric_revision` from the practice response. On revision conflict, inspect the changed state before passing an updated `--expected-revision`. The command commits the evidence and returns the replanned `next`. Retrying it is safe and
   returns `duplicate`.

### Reviewing earlier attempts and corrections

Run `bind-attempt ATTEMPT --mode MODE` after checking the original task when a pending prompt predates mode and rubric binding. Use the returned revision and rubric digest for submission. If the original mode cannot be established, withhold the grade. Corrections use the preserved answer and reviewed mode. Workspace proposals also need `corrects_grade_revision` and a reviewed `--expected-revision`. To fix a mislabelled legacy grade after checking the original task, run `relabel-mode ATTEMPT --mode MODE --reason REASON`. This appends a grade revision and a decision event, preserves the original grade, and rechecks affected goals. Legacy-only grades advance the workspace revision, and grades from a legacy host are reconciled the next time the workspace opens.

Every new assessment or correction rechecks affected evidence-based and explicitly confirmed goals against current evidence and alternative routes. If evidence is insufficient, the goal reopens and any free-text condition needs fresh confirmation. A manual `goal state ID complete REASON` records an override and preserves the user's decision during reconciliation. Historical user completions whose provenance is ambiguous are rechecked.

## Worksheet with tablet handwriting (FineNotes)
1. `worksheet SPEC.json --vault VAULT --capability CAP --goal GOAL` compiles an exam-style PDF.
   It places the PDF and a FineNotes notebook under `Research and Learn/Learning/Sessions/<id>/`,
   and keeps the rubric outside the vault. The spec format is in
   `references/documents/worksheet.schema.json`, and math must stay within
   `references/documents/math-subset.md`.
2. The learner writes on the tablet. `document-status ATTEMPT --vault VAULT` reports the locally
   observed revision and pages with ink. It cannot prove that remote sync is complete.
3. When the learner says they are done and every page shows on the tablet, run
   `snapshot ATTEMPT --vault VAULT --confirm-complete`. This freezes an immutable copy and returns
   page images when Pillow and Poppler are available. Otherwise request a typed answer if the source PDF and ink previews cannot be assessed together.
   If it reports ink that was erased on one device while another was changing it, ask the learner whether that ink belongs in the answer.
   Add `--accept-kept-ink` only when they accept it. Otherwise they erase it again and let it sync.
   `abandon ATTEMPT --reason TEXT` closes an attempt that will not be finished. It records no evidence and cannot be reopened.
4. Read the page images. Transcribe faithfully. If any reading is uncertain, set
   `transcription_confidence: uncertain` and ask the learner. The runtime refuses to grade
   uncertain transcriptions. If the host cannot view images, say so and request typed answers
   instead of guessing.
5. Submit the proposal with `rubric_revision` from step 1 and `snapshot_hash` from step 3. Proposals that do not reference the
   submitted snapshot are rejected. To correct the same immutable response, supply the full bound proposal, `corrects_grade_revision`, and the reviewed `--expected-revision`.

## Showing progress in Obsidian
`project --vault VAULT --apply` regenerates Home, goals, Bases views and the goal Canvas from
committed state. Run it after commits, or rely on it being replayed later; it is idempotent. Users
navigate from `Research and Learn/Home.md` without command names.

## Curated notes

Notes outside `Research and Learn/` (courses, lectures, concepts, sources and decisions) follow [the vault structure](vault-structure.md) and its templates. When a goal's capability matches an existing `02 Knowledge/` concept note, link that note rather than creating another.

## Never
- Never credit assisted, revealed or recognition-only work as independent.
- Never mark a goal complete from exposure.
- Never edit learner notebooks.
- Never write SQL directly.
- Never upload vault content without scoped consent.
