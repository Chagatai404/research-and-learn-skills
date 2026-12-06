# Setup

You can do this yourself with the commands below, or ask your agent to "set up Research & Learn in my vault". Run the commands from the plugin or repository folder.

## 1. Set up the vault

1. Open your vault in Obsidian once, then **close Obsidian**. Settings cannot be changed safely while it is open.
2. Preview the changes, then apply them. The state folder keeps backups and must be outside the vault.

   ```shell
   python scripts/workspace.py setup --vault "PATH_TO_VAULT" --state-dir "PATH_TO_STATE" --dry-run
   python scripts/workspace.py setup --vault "PATH_TO_VAULT" --state-dir "PATH_TO_STATE" --apply
   ```

3. Reopen Obsidian and open the **Research & Learn** bookmark.

Setup creates the `Research and Learn/` folder, turns on the built-in Obsidian features it uses, and adds graph colours and one bookmark. Your notes, theme and other plugins are not changed. Add `--graph-filter` if you want the global graph to show only Research & Learn notes.

`python scripts/workspace.py doctor --vault "PATH_TO_VAULT"` reports anything that is missing.

## 2. Add handwriting

1. In Obsidian, go to **Settings → Community plugins** and install **FineNotes**. Version 3.0.0 is the tested one.
2. Install it on the tablet as well. Obsidian asks you to trust community plugins on each device.

## 3. Pair an Android tablet

Any sync service that copies every file type can work. Use only one per vault. These steps use [Syncthing](https://syncthing.net), which is free and is what has been tested.

1. **PC:** install Syncthing and set it to start when you sign in. Add the vault as a folder. In its ignore patterns, add `/.obsidian`, `/.trash` and `*.sqlite3*`.
2. **Tablet:** install **Syncthing-Fork**. On the **Devices** tab, add the PC's device ID. Let the app run on Wi-Fi, and set its battery use to unrestricted.
3. **PC:** add the tablet's device ID, and share the vault folder with it.
4. **Tablet:** accept the folder into a new, empty folder such as `Documents/Obsidian/MyVault`.
5. When both devices say **Up to Date**, open that folder as a vault in Obsidian on the tablet.

If the devices do not find each other, edit the PC on the tablet and set its address to `tcp://PC_IP_ADDRESS:22000, dynamic`.

**Check it once.** Ask for a short test worksheet, write on it, erase something, and ask the agent to read it back. Nothing can prove from the PC that the last stroke has arrived, so wait for **Up to Date** before you submit.

iPad has not been tested. Syncthing has no official iPad app, so you would need another sync service.

## 4. Undo or repair

| To | Run |
|---|---|
| See past changes | `python scripts/workspace.py status --vault VAULT --state-dir STATE` |
| Undo a change | `python scripts/workspace.py rollback --receipt-id ID --vault VAULT --state-dir STATE --apply` |
| Regenerate damaged views | `python scripts/workspace.py repair --vault VAULT --state-dir STATE --apply` |

Replace `--apply` with `--dry-run` to preview. Undo never overwrites something you edited afterwards. If you edit inside a generated section, your version is kept and the new one is saved beside it as `.rl-conflict.md`.
