---
name: resource-curation
description: Discover and sequence verified educational resources across videos, textbooks, papers, exercises and simulations for course or research learning objectives.
---

# Resource Curation

Once per session, before using the user's local material, run `python scripts/workspace.py sync` from the plugin root and follow [session start](../../references/session-start.md). Search that material with `workspace.py retrieve` instead of reading folders. Skip this inside a host application that supplies the context itself.

Map objective depth to verified resources, minimize repetition, preserve access and licensing uncertainty and propose an auditable mixed-media route.

Read [portable integration contract](../../references/integration/README.md) and relevant existing [teaching contracts](../../references/teaching-contracts.md) or [method lenses](../../references/methods.md). Work normally in chat/notes when no structured request is provided. For a host-supplied portable envelope, return only the requested structured result under the registered input/output schemas; do not infer permissions or mutate canonical records.

## Workflow

1. Resolve learner goal, objective inventory, prerequisite order, language, level, budget and format preferences. Use concept-map for source-grounded objectives; retain syllabus order or explain bridges. Distinguish required, supporting and optional work.
2. Search public institutional and instructor resources, open textbooks, original papers, tutorials, exercises and accessible simulations. Delegate video identity, timestamps and duration checks to [video-playlist](../video-playlist/SKILL.md). Do not imply free access equals redistribution rights.
3. Verify title, author/provider, exact version/section, direct URL, access date and conditions, and what content actually supports the target objective at required depth. Record outline-only vs inspected coverage, gaps, accessibility and license/usage limits. Do not invent links, time, transcripts or outcomes. Offline routes remain provisional.
4. Canonicalize resource identity, deduplicate overlapping content, choose prerequisite-ordered tasks with rationale. Keep unknown watch/reading durations separate from verified time. Add focused readings, exercises or simulations only to fill real gaps; identify unverified resources and alternatives. Preserve progress/stable IDs on revision.
5. Return an ordered checklist, objective coverage audit, resource provenance and one independent check per module. A resource can teach many concepts; completion is exposure, not mastery. Hand off to prepare or assess.

## Handoff and quality gate

Use the current host's actual tools only. Include precise source locators, limitations, pending review and actual tool availability. No autonomous canonical graph mutation, mastery promotion, human approval or fabricated execution. The structured payload fields for this skill are `resources`, `route`, `coverage_gaps`, `time_note`. See the [output schema](../../references/integration/output.schema.json). Use the [validator](../../scripts/validate_skill_result.py) if available; its success is structural, not a scientific/educational verdict.

Acceptance case: One lecture covers three objectives but not the required proof; include it once and provide a located reading gap. A blocked link remains pending.
