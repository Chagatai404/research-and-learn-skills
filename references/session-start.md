# Session start (every agent, every host)

The user may add, edit, rename, move or delete anything in their vault and attached folders. They do not have to tell you. `sync` finds out what changed, with no model and in about a second.

## The routine

1. Once per session, before you use the user's material, run `python scripts/workspace.py sync` from the plugin root. Run it again only after files changed during the session. Do not scan folders yourself.
2. Act on `status`:
   - `clean`: say nothing and continue. `still_open` counts items the user already heard about. Do not raise them again unless they matter for the task (`sync --all` describes them).
   - `changed`: the index is already updated. Use what is relevant to the task, for example a new lecture note, and mention it in one sentence.
   - `attention`: do what the user asked first if it does not depend on the item. Then raise the items briefly, together, with your recommendation.
   - `not_set_up`: nothing is attached. Continue without the index, and offer to attach a folder when the user works on a course or project.
3. To find something in the user's material, run `python scripts/workspace.py retrieve "QUESTION" --scope-id ID --limit 5`. Open only the pages you need. `machine, unverified` text is for finding a page: read the page image before you teach from it or cite it.

## What you may do without asking

The index is yours to keep right. The user's files are theirs.

| Situation | Do |
|---|---|
| Files added, edited, renamed or deleted | Nothing. `sync` has updated the index. |
| An attached folder was renamed or moved on the same drive | Nothing. `sync` follows it and reports `followed_moves`. |
| `folder_missing` | Ask whether it was moved, disconnected or deleted. The index is kept until then. |
| `many_files_gone` | Ask whether that was intended, then `sync --confirm-removals ID`. |
| `unfiled_notes` (including `still_open`) | Run `python scripts/workspace.py file auto`. For `undecided`, use the excerpt or read one page, then run `file move SOURCE DEST_FOLDER --reason TEXT` when the place is clear. Ask once with the candidates for any remaining notes. Tell the user in one sentence what was filed, where it went and that `file undo ID` can undo it. |
| `late_edits` | Run `file reunite ID` for the filing receipt shown. Bring any copies it leaves to the user. |
| `broken_links` | Repair a link when exactly one note can be meant. Ask about the rest. |
| `sync_conflicts` | Show the difference. Never choose a version yourself. |
| `pages_to_transcribe` | Offer it once, with the number of pages. It uses the model. |
| The user likes it as it is | `sync --accept ID`. It returns only when something new joins it. |

Use filing for the user's inboxes. Moving a note from anywhere else requires the user's explicit request and `file move --asked`. Never undo a change the user made.

## Courses and projects

Every course and project has one ID, at least one attached folder with the original files, and one folder in the vault with a main note. To add one:

1. Ask for the folder if the user did not name it. A course or project cannot be set up without one.
2. `kag sources add FOLDER --scope course|project --id ID`
3. Create `01 Projects/<name>/` with the main note from the `Course`, `Project` or `Research Project` template, then `kag sources add VAULT_FOLDER` with the same scope and ID.
4. Run `sync`.

The user may attach more folders to the same ID at any time, or detach one with `kag sources remove ID_OR_PATH`. Detaching removes it from the index only.
