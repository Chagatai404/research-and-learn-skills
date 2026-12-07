# Privacy and data ownership

- **Local first.** The learner profile, private rubrics, submission snapshots, receipts and backups live under `~/.research-and-learn/` on your computer. They are never stored in a synced vault. There is no telemetry, no account and no hosted service.
- **Your vault.** Generated notes stay inside `Research and Learn/`. Your own notes and FineNotes notebooks are never overwritten. Edits you make outside the generated sections are preserved. Every write records before and after hashes, so `workspace.py rollback` can undo it, and rollback never overwrites changes you made afterwards.
- **Models.** Content reaches a model only through the agent host you chose (Codex or Claude Code), in these cases:
  - You submit work for assessment. The host sees your answer, or the images of the pages you submitted.
  - You start a transcription batch for scanned or handwritten material. The host sees the page images in that batch.
  - You ask about your material. The host sees the passages that the local search returns, and any file you ask it to read.

  Indexing runs on your computer and uploads nothing. Registering a folder or using a vault is not consent to upload all of it.
- **Rubrics** are kept out of learner-facing files, so a worksheet in a synced vault does not reveal its answers.
- **Sync.** Never sync `~/.research-and-learn/`, SQLite profiles or their WAL files. Back up with `python scripts/profile.py backup <path>`.
- **Export and migration.** You own every record. The profile is a standard SQLite file and the notes are plain Markdown, `.base` and `.canvas` files. You can also move profile data through a portable ZIP.

## Portable profile bundles

Run `python scripts/workspace.py export DEST.zip` to create a ZIP outside your vault. Choose a new filename. The bundle contains learner responses, feedback, research decisions and source locators. Treat it as private even when you omit `--include-private`. Add that flag to include private grading rubrics and registered snapshot files, which may contain handwriting and original worksheet material.

Run `python scripts/workspace.py --db PROFILE import-data SRC.zip` for a dry run. The JSON report gives counts by table for new and identical records and lists conflicts by key. Add `--apply` to commit all additions in one transaction. A conflict leaves the destination records as they were. Run the same import again to confirm it adds zero records. Import a private bundle into a fresh profile if you need to resume an exercise whose rubric or snapshot was omitted from an earlier public export.

The `research-and-learn-profile` format uses version `1`. `manifest.json` records the creation time, legacy and workspace schema versions, the scoped-groups schema version, the graph revision, the private-data flag and the SHA-256 of each other member. Named JSON arrays carry the legacy and workspace tables for nodes and capabilities, aliases, requirements, goals, prompts and responses, grade revisions, sessions, events, assessments, proposals and task decisions. `private/rubrics.json` maps attempt IDs to rubric text. Registered snapshot files are under `private/snapshots/<sha256 of session ID>/` and are restored next to the destination profile when their sessions are imported. Vault bindings and delivery cursors are local. The importer verifies all member hashes, allows up to 4,096 members, and limits each member to 32 MiB and the uncompressed bundle to 256 MiB.
