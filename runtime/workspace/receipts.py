"""Plan changes and keep an external write-ahead journal per vault."""

import json
import re
import sys
import time
import uuid
from contextlib import nullcontext

from runtime.contracts import GENERATED_ROOT

from . import vault

RECEIPT_ID = re.compile(r"[0-9]{19,}-[0-9a-f]{32}")

# Exact legacy renderer output -> the same table saved by Obsidian 1.15.1.
# Keep both shipped filter revisions for Sessions and Research. Receipts
# from first install have only the after-hash and no backup of that content.
_NATIVE_BASE_HASHES = {
    "Goals": {
        "d2672550d6d4e41dce08b8e0d18f4893740afea5486a56079898eaac9a4a747e":
            "815fe77ff56ce32763a34bdefef8e38c3c8a465ee4aa80cdf287755c1480160d"},
    "Frontier": {
        "7db023a28fc84718d4c81543100b2c9492b1438c1bf6314ed36de1a303e23190":
            "55903934c23268173aece20b82c2c34c6c25237d9d3623d751d6660c48f30a59"},
    "Reviews": {
        "f3c2384e848bc4a6decf06d1400bbe5e692721ca674ee5b24bb6349c7918259c":
            "3b59f0234956f34e5d9b69d6f00eb356586c69d0bf1febe3030b3e966372a464"},
    "Sessions": {
        "05bc7a83db1f3865188f3a55605f98174ecf02f5271cc20379b7ad7582ead0fc":
            "da2a9dee9c9a0f007f3a302e845938c2dda8ee3d5c63d749def98c5e8c81fc3a",
        "2fe1f81345d9d2c5ed3db5f6f4ea1c13bf21c35da07cb15c72bdc9a4e5faf279":
            "33bd70eb69e306cff96ecd143b50d76f117c5dc1684b8ec1043b9bb2db0962d4"},
    "Research": {
        "9ab8640cc05dd3b6bf778cdd6b117f5d0411966aa08be8bab9e60709e53b613e":
            "b7b5ef8346f65ded6a792145043d9126ff23ca1a88aba74900215af43122f32f",
        "7d8b11cb2b231a9d49a274ff8c4ffa4666761ca346498083c9a0ddceae35ecb7":
            "8ce8f7301f004852104bb3c3977e83ecc3940c88484fe84178f47020a8891241"},
    "Knowledge": {
        "c2b149a1e622945d720524af99ebf11494803e89cad944f68566f2a99e422f80":
            "80377ecd5e0358b3203d4aa6ba757b4567b491fc87bd8e8ce01159b9842beb65"},
}


def matches_receipt(path, content, expected):
    actual = vault.digest(content)
    if actual == expected:
        return True
    prefix = f"{GENERATED_ROOT}/Views/"
    if actual is None or not path.startswith(prefix) or not path.endswith(".base"):
        return False
    table = path[len(prefix):-len(".base")]
    return _NATIVE_BASE_HASHES.get(table, {}).get(expected) == actual


class Changes:
    def __init__(self, root, state_dir, operation, apply):
        self.root = root
        self.state = vault.state_root(root, state_dir)
        self.operation = operation
        self.apply = apply
        self.entries = {}
        self.conflicts = []
        self.diagnostics = []
        self.metadata = {}
        self.history = []
        self.hashes = {}
        self.identities = {}

    def __enter__(self):
        if self.apply:
            self.state.mkdir(parents=True, exist_ok=True)
        self.lock = vault.lock(self.state / ".workspace.lock") if self.apply else nullcontext()
        self.lock.__enter__()
        try:
            self.load_history()
        except BaseException:
            self.lock.__exit__(*sys.exc_info())
            raise
        return self

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)

    def load_history(self):
        directory = vault.checked(self.state / "receipts")
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*.json")):
            if not RECEIPT_ID.fullmatch(path.stem):
                continue
            record = json.loads(vault.read(path))
            if record["vault"] != str(self.root):
                continue
            self.history.append(record)
            for entry in record["changes"]:
                # An interrupted batch may have published the file before saving the final receipt.
                if entry.get("written") or ("written" not in entry and entry["after"] is not None
                                            and matches_receipt(entry["path"], self.read(entry["path"]), entry["after"])):
                    self.hashes[entry["path"]] = entry["after"]
            self.identities.update(record.get("identities", {}))

    def read(self, relative):
        return vault.read(vault.within(self.root, relative))

    def stage(self, relative, before, after, *, keys=None, config=False):
        if before != after:
            if not config:
                vault.generated_path(self.root, relative)
            self.entries[relative] = (before, after, keys or {}, config)

    def refuse(self, relative, detail):
        self.conflicts.append({"path": relative, "reason": detail})

    def _backup(self, before):
        hash_value = vault.digest(before)
        path = vault.checked(self.state / "backups" / hash_value)
        existing = vault.read(path)
        if existing is None:
            vault.write(path, before, None)
        elif existing != before:
            raise ValueError(f"Backup verification failed: {path}")

    def finish(self, guard=None):
        records = [
            {"path": path, "before": vault.digest(before), "after": vault.digest(after),
             "keys": keys, "config": config}
            for path, (before, after, keys, config) in self.entries.items()
        ]
        result = {"receipt_id": None, "operation": self.operation, "vault": str(self.root),
                  "applied": self.apply, "changes": records, "conflicts": self.conflicts,
                  "diagnostics": self.diagnostics}
        if self.operation == "project":
            result["acknowledge"] = self.apply and not records and not self.conflicts
        if not self.apply or not records:
            return result

        receipt_id = f"{time.time_ns()}-{uuid.uuid4().hex}"
        result["receipt_id"] = receipt_id
        journal = self.state / "receipts" / f"{receipt_id}.json"
        for before, _, _, _ in self.entries.values():
            if before is not None:
                self._backup(before)
        payload = vault.json_bytes(result | self.metadata)
        vault.write(journal, payload, None)

        for record in records:
            relative = record["path"]
            _, after, _, config = self.entries[relative]
            try:
                vault.write(vault.within(self.root, relative), after, record["before"],
                            guard=guard if config else None)
            except (OSError, ValueError) as error:
                self.refuse(relative, str(error))
                record["written"] = False
            else:
                record["written"] = True
        if self.operation == "project":
            result["acknowledge"] = not self.conflicts and all(record["written"] for record in records)
        vault.write(journal, vault.json_bytes(result | self.metadata), vault.digest(payload))
        return result
