"""Order-independent merge of notebook pages edited offline on several devices.

Pure functions over already decoded JSON; every input field is untrusted.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_MAX_NUMBER_DIGITS = 1000
KEPT_INK = "the write was kept"  # ends every warning about an erase that missed a concurrent write


@dataclass(frozen=True)
class MergeResult:
    pages: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    awaiting: set = field(default_factory=set)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _change(name):
    """Parse '<device>.<number>' into (device, number) or None."""
    if not isinstance(name, str) or "." not in name:
        return None
    device, number = name.rsplit(".", 1)
    if not device or not number.isascii() or not number.isdecimal():
        return None
    if len(number) > _MAX_NUMBER_DIGITS:
        return None
    return device, int(number)


def _base36(index):
    index = max(0, min(index, 36**6 - 1))
    digits = []
    for _ in range(6):
        index, rest = divmod(index, 36)
        digits.append(_DIGITS[rest])
    return "".join(reversed(digits)) + "i"


def _clean_vv(vv):
    if not isinstance(vv, dict):
        return {}
    return {k: v for k, v in vv.items() if isinstance(k, str) and _is_int(v) and v >= 0}


def _seen(vv, name):
    parsed = _change(name)
    return parsed is not None and vv.get(parsed[0], -1) >= parsed[1]


class _File:
    def __init__(self, device, record, payload_hash, path):
        self.device = device
        self.record = record
        self.hash = payload_hash
        self.path = path if isinstance(path, str) else str(path)
        self.rev = record["rev"]
        self.vv = _clean_vv(record.get("vv"))
        tomb = record.get("tomb")
        self.tomb = [
            t for t in (tomb if isinstance(tomb, list) else [])
            if isinstance(t, dict) and isinstance(t.get("id"), str)
            and (t.get("l") is None or isinstance(t.get("l"), str))
        ]


def _read_files(page_files):
    out = {}
    if not isinstance(page_files, dict):
        return out
    for page_id, devices in page_files.items():
        if not isinstance(page_id, str) or not isinstance(devices, dict):
            continue
        for device, entry in devices.items():
            if not isinstance(device, str) or not isinstance(entry, (tuple, list)) or len(entry) != 3:
                continue
            record, payload_hash, path = entry
            if not isinstance(record, dict) or not _is_int(record.get("rev")):
                continue
            out.setdefault(page_id, {})[device] = _File(device, record, payload_hash, path)
    return out


def _rank(candidate):
    rank, key, gone, _ = candidate
    return (rank, key, gone)


def _read_registers(original, metas):
    """Return (registers, listed). registers[id] = (rank, key, gone, source page)."""
    registers = {}
    listed = {}
    for index, page in enumerate(original if isinstance(original, list) else []):
        if not isinstance(page, dict) or not isinstance(page.get("id"), str) or not page["id"]:
            continue
        registers.setdefault(page["id"], ((0, ""), _base36(index), False, page))
    if not isinstance(metas, dict):
        return registers, listed
    for device in sorted(k for k in metas if isinstance(k, str)):
        entry = metas[device]
        if not isinstance(entry, (tuple, list)) or not entry or not isinstance(entry[0], dict):
            continue
        record = entry[0]
        pages = record.get("pages")
        for page in pages if isinstance(pages, list) else []:
            if not isinstance(page, dict):
                continue
            page_id, clock, key = page.get("id"), page.get("c"), page.get("key")
            gone = page.get("gone", False)
            if (not isinstance(page_id, str) or not page_id or not _is_int(clock) or clock < 0
                    or not isinstance(key, str) or not isinstance(gone, bool)):
                continue
            candidate = ((clock, device), key, gone, page)
            current = registers.get(page_id)
            if current is None or _rank(candidate) > _rank(current):
                registers[page_id] = candidate
        files = record.get("files")
        if isinstance(files, dict):
            for page_id, info in files.items():
                if (isinstance(page_id, str) and isinstance(info, dict)
                        and _is_int(info.get("rev")) and isinstance(info.get("hash"), str)):
                    listed.setdefault(page_id, {})[device] = info
    return registers, listed


def _supersedes(a, b):
    """Version a supersedes b: a's file saw b's change and b's file did not see a's."""
    return _seen(a["vv"], b["d"]) and not _seen(b["vv"], a["d"])


def _erasures(eid, list_name, files):
    """Erasures (with the erasing file) that target this element."""
    return [(file, erasure) for file in files for erasure in file.tomb
            if erasure["id"] == eid and (erasure.get("l") is None or erasure["l"] == list_name)]


def _observed(version, file, erasure):
    """The erasure removes exactly the versions it names or whose file it had seen."""
    d = version["d"]
    return d is None or _seen(file.vv, d) or (isinstance(erasure.get("d"), str) and erasure["d"] == d)


def _merge_list(list_name, original_elements, files, warnings):
    """files: _File objects sorted by device. Appends warnings for kept concurrent writes."""
    order = []
    known = set()
    versions = {}
    originals = {}

    def note(eid):
        if eid not in known:
            known.add(eid)
            order.append(eid)

    for element in original_elements if isinstance(original_elements, list) else []:
        if isinstance(element, dict) and isinstance(element.get("id"), str) and element["id"] not in originals:
            originals[element["id"]] = element
            note(element["id"])
    for file in files:
        elements = file.record.get(list_name)
        for element in elements if isinstance(elements, list) else []:
            if not isinstance(element, dict) or not isinstance(element.get("id"), str):
                continue
            eid = element["id"]
            note(eid)
            slot = versions.setdefault(eid, {})
            if file.device not in slot:
                d = element.get("d")
                slot[file.device] = {"device": file.device, "element": element, "vv": file.vv,
                                     "d": d if isinstance(d, str) else None}
    merged = []
    for eid in order:
        candidates = [versions[eid][dev] for dev in sorted(versions.get(eid, {}))]
        if not candidates:
            base = originals[eid]
            d = base.get("d")
            candidates = [{"device": "", "element": base, "vv": {}, "d": d if isinstance(d, str) else None}]
        survivors = [v for v in candidates
                     if not any(_supersedes(o, v) for o in candidates if o is not v)]
        if not survivors:
            raise ValueError(f"Inconsistent version vectors for element {eid!r} in list {list_name!r}")
        erasures = _erasures(eid, list_name, files)
        remaining = [v for v in survivors
                     if not any(_observed(v, f, e) for f, e in erasures)]
        if not remaining:
            continue
        creator = _change(eid)
        creator = creator[0] if creator else None
        by_device = {v["device"]: v for v in remaining}
        if creator is not None and creator in by_device:
            chosen = by_device[creator]
        elif creator is not None:
            chosen = min(remaining, key=lambda v: v["device"])
        else:
            chosen = max(remaining, key=lambda v: v["device"])
        if erasures:
            warnings.append(f"Erasure of {eid} in list {list_name} had not observed write "
                            f"{chosen['d'] or chosen['device']!r}; {KEPT_INK}")
        merged.append(copy.deepcopy(chosen["element"]))
    return merged


def merge_pages(original, metas, page_files, *, page_fields, element_lists, max_pages):
    registers, listed = _read_registers(original, metas)
    files = _read_files(page_files)
    original_by_id = {}
    for page in original if isinstance(original, list) else []:
        if isinstance(page, dict) and isinstance(page.get("id"), str) and page["id"] not in original_by_id:
            original_by_id[page["id"]] = page

    registered = [pid for pid, reg in registers.items() if not pid.startswith("~") and not reg[2]]
    registered.sort(key=lambda pid: (registers[pid][1], pid))
    file_only = sorted(pid for pid in files if pid not in registers and not pid.startswith("~"))
    ordered = registered + file_only
    if len(ordered) > max_pages:
        raise ValueError(f"Notebook has {len(ordered)} pages; the limit is {max_pages}")

    warnings = []
    awaiting = set()
    pages = []

    def check(page_id):
        page_file_map = files.get(page_id, {})
        page_awaiting = False
        for device in sorted(page_file_map):
            file = page_file_map[device]
            entry = listed.get(page_id, {}).get(device)
            if entry is None or file.rev > entry["rev"]:
                awaiting.add(file.path)
                page_awaiting = True
            elif file.rev < entry["rev"]:
                warnings.append(f"Page {page_id}: file {file.path} has rev {file.rev}, older than listed {entry['rev']}")
            elif file.hash != entry["hash"]:
                warnings.append(f"Page {page_id}: file {file.path} has rev {file.rev} but a different hash than listed")
        for device in sorted(listed.get(page_id, {})):
            if device not in page_file_map:
                warnings.append(f"Page {page_id}: file listed by device {device} is missing")
        if page_id not in registers and not page_awaiting:
            warnings.append(f"Page {page_id} has files but no register")

    # Deleted pages are skipped from the result but their sidecars are still checked.
    for page_id in sorted(pid for pid, reg in registers.items() if reg[2] and not pid.startswith("~")):
        check(page_id)
    for page_id in ordered:
        check(page_id)
        page_file_map = files.get(page_id, {})
        devices = sorted(page_file_map)
        file_list = [page_file_map[d] for d in devices]
        source = registers[page_id][3] if page_id in registers else {}
        page = {k: copy.deepcopy(v) for k, v in source.items()
                if isinstance(k, str) and k in page_fields}
        page["id"] = page_id
        base = original_by_id.get(page_id, {})
        for list_name in element_lists:
            page[list_name] = _merge_list(list_name, base.get(list_name), file_list, warnings)
        pages.append((page, [f.path for f in file_list]))
    return MergeResult(pages=pages, warnings=sorted(warnings), awaiting=awaiting)
