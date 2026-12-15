# Session start (every agent, every host)

The user may add, edit, rename, move or delete anything in their vault and attached folders. They do not have to tell you. `sync` finds out what changed, with no model and in about a second.

Run every command below from the plugin root. Replace the words in capitals.

## Three kinds of ID

| Placeholder | What it is | Where to find it |
|---|---|---|
| `SOURCE_ID` | A number naming one attached folder, for example `3` | `python scripts/workspace.py kag sources list`, and the text of an item |
| `SCOPE_ID` | The name of a course, project or topic, for example `phys101`. Its folders share it | `python scripts/workspace.py kag sources list` |
| `ITEM_ID` | Eight characters naming one open item, for example `9f2c41ab` | `id` in a `sync` report |

## The routine

1. Once per session, before you use the user's material, run `python scripts/workspace.py sync`. Run it again only after files changed during the session. Do not scan folders yourself.
2. Act on `status`:
   - `clean`: say nothing and continue. `still_open` counts items the user already heard about. Do not raise them again unless they matter for the task.
   - `changed`: the index is already updated. Use what is relevant to the task, for example a new lecture note, and mention it in one sentence.
   - `attention`: do what the user asked first if it does not depend on the item. Then raise the items briefly, together, with your recommendation. Each item's `action` gives the command.
   - `not_set_up`: nothing is attached. Continue without the index, and offer to attach a folder when the user works on a course or project.
3. A report lists five names per item and at most twelve items. Run `python scripts/workspace.py sync --all` to see every open name before acting on the full list.
4. To find something in the user's material, run `python scripts/workspace.py retrieve "QUESTION" --scope-id SCOPE_ID --limit 5`. Add `--also` texts written from the question alone, never copied from results: its key terms in English (the translation, if the question is in another language), the same terms in the material's other language if it has one (for example Turkish), and one sentence a good answer would contain. Open only the pages you need. Follow the checks below before teaching from or citing a `machine, unverified` passage.

## Reading scanned pages

`read_automatically` lists only scopes set to `auto` that still have unread pages, with a count for each. Sync omits the field when there are none. For a scope absent from the list, `python scripts/workspace.py kag transcribe permission SCOPE_ID` shows its mode, and `python scripts/workspace.py kag transcribe plan --scope-id SCOPE_ID` shows what is left.

- With `auto`, answer the user's question first. Then read one batch of up to 10 pending pages for the session's topic without asking. Run `python scripts/workspace.py kag transcribe next --scope-id SCOPE_ID --topic "TOPIC" --limit 10`, then `python scripts/workspace.py kag transcribe submit FILE --engine MODEL`. Afterward, give one line such as “I read 10 new pages of QC101. 35 are left.”
- With `ask`, offer once and give the page count. If the user agrees, use the same batch commands. With `never`, skip the batch.
- If the host cannot see images, skip the batch and say so.

Before teaching from or citing `machine, unverified` text, run `python scripts/workspace.py kag transcribe page LOCATOR` and compare the text with the image. Use the locator from `retrieve`, such as `notes.pdf#page=4`. If the text is right, run `python scripts/workspace.py kag transcribe check PAGE_KEY --engine MODEL --revision REVISION`, where `REVISION` is the `revision` field in `page.json` or in the `page` output. If it needs correction, submit the revised text with `--replace --checked`. Never replace a transcript the user verified. If you cannot see the image, say so and leave that passage out.

## What you may do without asking

The index is yours to keep right. The user's files are theirs.

| Situation | Do |
|---|---|
| Files added, edited, renamed or deleted | `sync` has updated search. It keeps missing files in the index for 60 days so they can return without extraction. |
| `followed_moves` | Nothing: `sync` followed a folder that was renamed or moved on the same drive. If an entry says another folder is now at the old place, ask whether to attach it. |
| `folder_missing` | Ask whether it was moved, disconnected or deleted. The index is kept until then. Moved: `python scripts/workspace.py kag sources relocate SOURCE_ID "NEW_PATH"`. Deleted: `python scripts/workspace.py kag sources remove SOURCE_ID`. |
| `folder_replaced` | A different folder is at the attached path. Follow the original with `python scripts/workspace.py kag sources relocate SOURCE_ID "NEW_PATH"`. To attach the replacement after the user chooses it, use `python scripts/workspace.py kag sources relocate SOURCE_ID "SAME_PATH" --force`. To detach the source, use `python scripts/workspace.py kag sources remove SOURCE_ID`. |
| `many_files_gone` under `changes` | This is information. The missing files are out of search and can be restored from the retained index if they return. |
| `source_failed` | Report the error. Fix the cause if it is yours to fix, then run `python scripts/workspace.py sync`. The other folders were synced. |
| `vault_missing` | Ask where the vault is: `python scripts/workspace.py sync --vault "VAULT_PATH"`. Gone for good: `python scripts/workspace.py sync --forget-vault`. |
| `unfiled_notes` (including `still_open`) | Run `python scripts/workspace.py file auto`, then follow [filing](vault-structure.md#filing) for `undecided`, `waiting`, `ready_notebooks` and `returned`. Tell the user what was filed, where it went, and that `python scripts/workspace.py file undo ID` puts it back. |
| `unfinished_filing` | Run the command it shows: `python scripts/workspace.py file undo ID`. |
| `late_edits` | Tell the user that both copies exist. Change nothing. Once they know: `python scripts/workspace.py sync --accept ITEM_ID`. |
| `broken_links` | These links worked at an earlier sync. Repair a link when exactly one note can be meant. Ask about the rest. |
| `sync_conflicts` | Show the difference. Never choose a version yourself. |
| `pages_to_transcribe` | Follow [Reading scanned pages](#reading-scanned-pages) for the session's scope. The detail gives each scope's page count and mode. Scopes set to `never` are omitted. |
| `transcripts_incomplete` | Report the listed files, the problem and the command the entry gives (`python scripts/workspace.py kag transcripts import`, then `kag transcripts export` when pages are not saved). Do not move, rename or delete anything in the transcripts folder yourself unless the user asks. Files from a newer version need an updated Research and Learn. |
| `unreadable_files` | `python scripts/workspace.py kag status` shows missing tools. A file may also be damaged. |
| `unreadable_folders` | Report which folders could not be checked. Their existing index entries are kept. Broken-link checks resume when the vault can be read. |
| `profile_unreadable` | Report the learner profile error. The document index is still available. |
| `vault_folder_not_attached`, `no_original_folder` | Ask for the folder with the original files and attach it (see below). |
| `no_vault_folder` | Offer to create the folder and main note in the vault (see below). |
| `vault_areas_not_indexed` | Offer `python scripts/workspace.py kag sources add "VAULT_FOLDER" --scope knowledge --id SCOPE_ID`. |
| The user likes it as it is | `python scripts/workspace.py sync --accept ITEM_ID` accepts the names already shown. `accept_remaining` gives the count that had never been shown. Use `--all` to see the full list before accepting it. Urgent items stay open until settled. |

Use filing for the user's inboxes. Moving a note from anywhere else requires the user's explicit request: `python scripts/workspace.py file move "SOURCE" "DEST_FOLDER" --reason "TEXT" --asked`. Never undo a change the user made.

## Courses and projects

Every course and project has one scope ID, at least one attached folder with the original files, and one folder in the vault with a main note. To add one:

1. Ask for the folder if the user did not name it. A course or project cannot be set up without one.
2. `python scripts/workspace.py kag sources add "FOLDER" --scope course --id SCOPE_ID` (for a project: `--scope project`).
3. Create `01 Projects/<name>/` with the main note from the `Course`, `Project` or `Research Project` template, then run `python scripts/workspace.py kag sources add "VAULT_FOLDER" --scope course --id SCOPE_ID` with the same scope and scope ID.
4. `python scripts/workspace.py sync`

The user may attach more folders to the same scope ID at any time, or detach one with `python scripts/workspace.py kag sources remove SOURCE_ID`. Detaching removes it from the index only.
