# Architecture decisions (ADR-0001)

Status: accepted for v1, 2026-12-05. The code comments refer to these decisions as D1 to D8.
Contract code: `runtime/contracts.py` (`rl-workspace/1`).

## D1. One stdlib-only local runtime package
`runtime/{frontier,knowledge,documents,workspace}/` holds the logic. `scripts/workspace.py` is the
CLI entry point. The existing `scripts/profile.py` and `scripts/note_edit.py` stay as public
wrappers. Optional tools, such as Typst, LaTeX, Pillow and the Obsidian CLI, are detected at run
time and never imported at module load. Python 3.11 or later is supported, and CI uses 3.12.

## D2. Additive profile schema; `user_version` stays 2
A real profile already exists, and 1.3.x hosts refuse any `user_version` other than 1 or 2. New
tables are therefore **added** beside the legacy tables (`capability`, `alias`, `prerequisite`,
`goal`, `prompt`, `grade`). The additive schema's version goes in a `rl_meta(key, value)` row
(`workspace_schema=1`), so an old host keeps reading and writing the same file. Backup and restore
already use SQLite online backup, which copies every table. Before the first additive migration,
the runtime writes a verified snapshot under `~/.research-and-learn/backups/`. Legacy grade
semantics are unchanged:
- one pending prompt per scope
- revision-checked corrections
- immutable responses

## D3. Planning input is pure data
The knowledge store exports `NodeSpec`, `RequirementGroupSpec`, `GoalSpec` and `EvidenceSummary`.
A requirement group's members are AND. A target's groups are OR alternatives. An `optional` group
never blocks. The frontier module is a pure function of these inputs. It uses no SQL, so it can be
tested exhaustively against a small oracle and benchmarked without a database. All legacy
`prerequisite` rows of one target form a single AND group (id `legacy`). Legacy edges are always
required: when a target also has authored groups, the legacy members are added to every authored
non-optional group. Until alternatives are authored, this reproduces the legacy all-ancestors
semantics.

## D4. Ordinal learner state, deterministic policy
States are ordered `unobserved < partial < demonstrated < transfer < retained`. A goal's level maps
to a minimum state (`REQUIRED_LEVELS`). Counter-evidence after the last independent success lowers
*current readiness*, and the history stays visible. A success that has gone stale under the goal's
`recency_days` produces a retrieval action, not re-teaching. Assisted correct work never counts as
independent. v1 uses no mastery probabilities. Policy weights are versioned in
`references/frontier/policy-v1.json`.

## D5. One evidence commit protocol for learning and research
An `AssessmentProposal` is committed together with its event row and outbox rows in one
`BEGIN IMMEDIATE` transaction. The commit checks the expected `graph_revision`.
`idempotency_key(scope, attempt, rubric_revision, snapshot_hash)` makes a retry return `duplicate`.
Reusing a key with a different payload hash is an error. Grade corrections use the legacy revision
path. Projections are applied from the outbox after the commit; they are idempotent and replay
safely after a crash.

## D6. Obsidian is a projection target
Renderers receive a JSON `ProjectionModel` and never read SQLite. Generated notes carry flat `rl_*`
properties (`PROPERTY_TYPES`). Managed regions carry a marker and a checksum. Editing a Base cell
cannot change canonical state. Only the provisioning module changes device-local settings (graph,
workspaces, plugins). It keeps backups outside the vault and checks hashes before any rollback.

## D7. FineNotes is a separately installed GPL dependency
The MIT runtime reads and writes FineNotes notebooks through its own Python adapter, pinned to
release 3.0.0. Its author consulted the tagged source to establish the file format. No upstream
code, fixtures or binaries are included or redistributed. [FineNotes compatibility](finenotes.md)
lists the rules the adapter needs and the limits chosen here, and explains how the part that combines
edits from several devices was written separately from the GPL source.

## D8. The document index is separate from the learner profile
Registered folders are indexed in place into `~/.research-and-learn/kag.sqlite3`. The index can be
deleted and rebuilt; the learner profile cannot. Indexing never writes to a source folder, never
changes evidence, and calls no model. Handwriting is transcribed by the agent host from exported page
images and stays labelled as unverified until someone checks it. A passage can be linked to an
existing concept, but a new concept still goes through the admission rules in D3.
