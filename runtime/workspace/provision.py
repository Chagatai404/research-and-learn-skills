"""Set up, inspect, repair and roll back an Obsidian workspace."""

import re

from runtime.contracts import CONTRACT_VERSION, GENERATED_ROOT

from . import config, render
from .receipts import Changes, RECEIPT_ID, matches_receipt
from .vault import CONFIG_FILES, config_folder, digest, generated_path, read, vault_root


def _blank_projection():
    return {"contract": CONTRACT_VERSION, "graph_revision": 0}


def _last_projection(changes):
    restored = {record["reverts"] for record in changes.history
                if "reverts" in record and record.get("changes")
                and all(item.get("written") for item in record["changes"])
                and not record.get("conflicts")}
    for record in reversed(changes.history):
        if "projection" in record and record["receipt_id"] not in restored:
            return record["projection"]
    return None


def setup(vault, state_dir, apply=False, *, graph_filter=False):
    root = vault_root(vault)
    with Changes(root, state_dir, "setup", apply) as changes:
        model = _last_projection(changes)
        if model is None:
            render.stage(changes, _blank_projection())
        elif not generated_path(root, render.HOME).is_file():
            render.stage(changes, model, derived_only=True)
        config.stage(changes, config_folder(root), graph_filter=graph_filter)
        return changes.finish(config.require_closed)


def configure_obsidian(vault, state_dir, apply=False, *, graph_filter=False):
    root = vault_root(vault)
    with Changes(root, state_dir, "configure-obsidian", apply) as changes:
        config.stage(changes, config_folder(root), graph_filter=graph_filter)
        return changes.finish(config.require_closed)


def doctor(vault):
    return config.inspect(vault_root(vault))


def repair(vault, state_dir, apply=False):
    with Changes(vault_root(vault), state_dir, "repair", apply) as changes:
        model = _last_projection(changes) or _blank_projection()
        render.stage(changes, model, derived_only=True)
        return changes.finish()


def rollback(receipt_id, vault, state_dir, apply=False):
    if not RECEIPT_ID.fullmatch(receipt_id):
        raise ValueError("Invalid receipt ID")
    root = vault_root(vault)
    with Changes(root, state_dir, "rollback", apply) as changes:
        receipt = next((item for item in changes.history if item["receipt_id"] == receipt_id), None)
        if receipt is None:
            raise ValueError("No matching receipt for this vault")
        changes.metadata["reverts"] = receipt_id
        folder = config_folder(root) if any(item.get("config") for item in receipt["changes"]) else None
        for item in reversed(receipt["changes"]):
            relative = item["path"]
            is_config = item.get("config", False)
            if item.get("written") is False:
                continue
            if is_config:
                if folder is None or relative not in {f"{folder.name}/{name}" for name in CONFIG_FILES}:
                    changes.refuse(relative, "Obsidian configuration folder changed")
                    continue
                try:
                    config.require_closed()
                except ValueError as error:
                    if apply:
                        changes.refuse(relative, str(error))
                        continue
                    if str(error) not in changes.diagnostics:
                        changes.diagnostics.append(str(error))
            else:
                generated_path(root, relative)
            current = changes.read(relative)
            exact = matches_receipt(relative, current, item["after"])
            if not exact and not is_config:
                changes.refuse(relative, "Current hash differs from the receipt's after-hash")
                continue
            before_hash = item["before"]
            restored = None
            if before_hash is not None:
                if not re.fullmatch(r"[a-f0-9]{64}", before_hash):
                    changes.refuse(relative, "Invalid backup hash")
                    continue
                restored = read(changes.state / "backups" / before_hash)
                if digest(restored) != before_hash:
                    changes.refuse(relative, "Backup missing or checksum mismatch")
                    continue
            if not exact:
                try:
                    restored = config.undo_keys(relative.rsplit("/", 1)[1], current, restored, item.get("keys"))
                except ValueError as error:
                    changes.refuse(relative, str(error))
                    continue
            keys = {key: {"before": hashes["after"], "after": hashes["before"]}
                    for key, hashes in item.get("keys", {}).items()}
            changes.stage(relative, current, restored, keys=keys, config=is_config)
        return changes.finish(config.require_closed)


def status(vault, state_dir):
    root = vault_root(vault)
    with Changes(root, state_dir, "status", False) as changes:
        model = _last_projection(changes) or {}
        receipts = [{"receipt_id": record["receipt_id"], "operation": record["operation"],
                     "changes": sum(item.get("written") is True for item in record["changes"]),
                     "incomplete": any("written" not in item for item in record["changes"]),
                     "conflicts": record["conflicts"]} for record in changes.history]
        return {"vault": str(root), "generated_root": str(root / GENERATED_ROOT),
                "home_exists": read(generated_path(root, render.HOME)) is not None,
                "last_projection": model.get("generated_at"), "graph_revision": model.get("graph_revision"),
                "receipts": receipts}
