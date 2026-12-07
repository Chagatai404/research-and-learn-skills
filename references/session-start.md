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
3. A report lists five names per item and at most twelve items. Before you act on every name, or when `more_attention` is present, run `python scripts/workspace.py sync --all`.
4. To find something in the user's material, run `python scripts/workspace.py retrieve "QUESTION" --scope-id SCOPE_ID --limit 5`. Open only the pages you need. `machine, unverified` text is for finding a page: read the page image before you teach from it or cite it.

## What you may do without asking

The index is yours to keep right. The user's files are theirs.

| Situation | Do |
|---|---|
| Files added, edited, renamed or deleted | Nothing. `sync` has updated the index. |
| `followed_moves` | Nothing: `sync` followed a folder that was renamed or moved on the same drive. If an entry says another folder is now at the old place, ask whether to attach it. |
| `folder_missing` | Ask whether it was moved, disconnected or deleted. The index is kept until then. Moved: `python scripts/workspace.py kag sources relocate SOURCE_ID "NEW_PATH"`. Deleted: `python scripts/workspace.py kag sources remove SOURCE_ID`. |
| `folder_taken` | One attached folder now sits where another was attached. Ask which to keep, then remove the other: `python scripts/workspace.py kag sources remove SOURCE_ID` (the item names both numbers). |
| `many_files_gone` | Show the names and ask whether that was intended. If so: `python scripts/workspace.py sync --confirm-removals SOURCE_ID`. A `SCOPE_ID` also works when only one of its folders has missing files. Never confirm on your own. |
| `source_failed` | Report the error. Fix the cause if it is yours to fix, then run `python scripts/workspace.py sync`. The other folders were synced. |
| `vault_missing` | Ask where the vault is: `python scripts/workspace.py sync --vault "VAULT_PATH"`. Gone for good: `python scripts/workspace.py sync --forget-vault`. |
| `unfiled_notes` | Read the title, folder and first lines. Decide where each note belongs with [the vault structure](vault-structure.md), and propose the moves in one list. Move them when the user agrees. |
| `broken_links` | These links worked at an earlier sync. Repair a link when exactly one note can be meant. Ask about the rest. |
| `sync_conflicts` | Show the difference. Never choose a version yourself. |
| `pages_to_transcribe` | Offer it once, with the number of pages. It uses the model. When the user agrees: `python scripts/workspace.py kag transcribe next --scope-id SCOPE_ID`. |
| `unreadable_files` | `python scripts/workspace.py kag status` shows missing tools. A file may also be damaged. |
| `vault_folder_not_attached`, `no_original_folder` | Ask for the folder with the original files and attach it (see below). |
| `no_vault_folder` | Offer to create the folder and main note in the vault (see below). |
| `vault_areas_not_indexed` | Offer `python scripts/workspace.py kag sources add "VAULT_FOLDER" --scope knowledge --id SCOPE_ID`. |
| The user likes it as it is | `python scripts/workspace.py sync --accept ITEM_ID`. It returns only when something new joins it. Missing or taken folders, missing files, failures, conflicts and a missing vault cannot be accepted: settle them. |

Never undo a change the user made, and never move a note out of a folder where the user put it.

## Courses and projects

Every course and project has one scope ID, at least one attached folder with the original files, and one folder in the vault with a main note. To add one:

1. Ask for the folder if the user did not name it. A course or project cannot be set up without one.
2. `python scripts/workspace.py kag sources add "FOLDER" --scope course --id SCOPE_ID` (for a project: `--scope project`).
3. Create `01 Projects/<name>/` with the main note from the `Course`, `Project` or `Research Project` template, then run `python scripts/workspace.py kag sources add "VAULT_FOLDER" --scope course --id SCOPE_ID` with the same scope and scope ID.
4. `python scripts/workspace.py sync`

The user may attach more folders to the same scope ID at any time, or detach one with `python scripts/workspace.py kag sources remove SOURCE_ID`. Detaching removes it from the index only.
