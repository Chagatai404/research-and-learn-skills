"""Document learning loop: worksheet -> FineNotes notebook -> live status -> frozen submission ->
page images for assessment -> validated commit (via runtime.loop.submit) -> Obsidian projection.

The rubric never enters the vault: it is stored in the profile prompt row and in a private file
under the state directory. Handwriting is read from FineNotes' saved native page data; a
submission is an explicit, learner-confirmed, hash-identified snapshot.
"""
from __future__ import annotations

import json
import re
import hashlib
from datetime import date
from pathlib import Path
from typing import Optional

from runtime import contracts as C
from runtime import loop
from runtime.workspace.vault import vault_root, within, state_root, checked
from runtime.documents._limits import CaptureBudget, MAX_ASSETS, MAX_PAGES, MAX_SIDECARS, limit
from runtime.documents._paths import (_remove_if_same, chosen_path, make_dirs, publish, publish_directory,
                                      read_stable, root_dir, staging_dir)
from runtime.documents import finenotes, snapshot, worksheet
from runtime.knowledge import store

SESSIONS = f"{C.GENERATED_ROOT}/Learning/Sessions"


def _vault(vault) -> Path:
    path = vault_root(vault)
    if not path.is_dir():
        raise ValueError("vault must be an existing folder")
    return path


def _session_artifacts(db, attempt: str) -> dict:
    row = db.execute("SELECT id, kind, state, artifacts FROM rl_session WHERE attempt=?", (attempt,)).fetchone()
    if not row:
        raise ValueError(f"unknown attempt {attempt}")
    if row["kind"] != "worksheet":
        raise ValueError("this attempt has no worksheet document")
    data = json.loads(row["artifacts"])
    data["session"] = row["id"]
    data["state"] = row["state"]
    return data


def start_worksheet(db, spec: dict, vault, capability: str, goal: Optional[str], engine: str,
                    state_dir, mode="routine") -> dict:
    """Stage learner files together and publish the private rubric exclusively.

    The caller rolls back its DB transaction on failure. Process loss between filesystem
    publication and database commit can leave files requiring manual reconciliation.
    """
    vault = _vault(vault)
    state_dir = state_root(vault, state_dir)
    private = checked(state_dir / "private" / "rubrics")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", str(spec.get("id", ""))):
        raise ValueError("worksheet id must be a safe identifier")
    rubric_text = C.canonical_json(spec.get("rubric", []))
    title = str(spec.get("title", spec["id"]))
    question = (f"Worksheet '{title}' ({len(spec.get('items', []))} items). "
                "Write your answers in the linked notebook, then submit.")
    session_folder = f"{SESSIONS}/{spec['id']}"
    folder = within(vault, session_folder)
    if folder.exists():
        raise FileExistsError(f"{session_folder} already exists; use a new worksheet id")
    make_dirs(vault, SESSIONS)
    make_dirs(Path(private.anchor), private.relative_to(private.anchor))
    notebook_folder = f"{session_folder}/Notebook"
    with staging_dir(folder.parent) as (stage, identity):
        compiled = worksheet.compile(spec, stage, engine=engine)
        pdf_name = Path(compiled["pdf"]).name
        pdf_rel = f"{session_folder}/{pdf_name}"
        staging_rel = stage.relative_to(vault).as_posix()
        notes = finenotes.create_notebook(vault, f"{staging_rel}/Notebook", f"{staging_rel}/{pdf_name}",
                                          compiled["pages"], title, published_pdf_rel=pdf_rel)
        artifacts = {"vault": str(vault), "worksheet": pdf_rel, "worksheet_sha256": compiled["sha256"],
                     "engine": compiled["engine"], "pages": compiled["pages"], "regions": compiled["regions"],
                     "notebook": notebook_folder, "notebook_note": f"{notebook_folder}/{Path(notes[0]).name}",
                     "session_note": f"{session_folder}/Session.md", "rubric_revision": C.sha256_text(rubric_text)}
        started = loop.practice(db, goal, capability, question, rubric=rubric_text, kind="worksheet",
                                scope=f"worksheet:{goal or capability}", artifacts={"mode": mode})
        store.update_session(db, started["session"], "presented", artifacts)
        rubric = within(private, f"{spec['id']}.rubric.json")
        rubric_identity = publish(rubric, (rubric_text + "\n").encode())
        try:
            publish_directory(stage, identity, folder)
        except Exception:
            _remove_if_same(rubric, rubric_identity, Path.unlink)
            raise
    return {"attempt": started["attempt"], "session": started["session"], **artifacts}


def document_status(db, attempt: str, vault) -> dict:
    """Latest locally observed notebook revision; never claims remote sync completion."""
    vault = _vault(vault)
    art = _session_artifacts(db, attempt)
    if chosen_path(art.get("vault", vault)) != vault:
        raise ValueError("worksheet belongs to another vault")
    state = snapshot.status(vault, art["notebook"])
    notebook = finenotes.read_notebook(vault, art["notebook"])
    pages = [{"id": p["id"], "strokes": len(p["strokes"])} for p in notebook["pages"]]
    return {"attempt": attempt, "state": art["state"], "revision": state["revision"],
            "seconds_since_last_local_change": round(state["newest_mtime_age_s"], 1),
            "pages": pages, "pages_with_ink": sum(1 for p in pages if p["strokes"]),
            "awaiting_metadata": state["awaiting_metadata"], "missing_assets": state["missing_assets"], "conflicts": state["conflict_files"],
            "kept_ink": state["kept_ink"],
            "remote_sync": "unknown: confirm on the tablet that every page shows your final work"}


def _sealed_snapshot(dest, revision, art):
    dest = root_dir(dest)
    manifest = json.loads(read_stable(within(dest, "manifest.json"), max_bytes=8 << 20)[0])
    if not isinstance(manifest, dict):
        raise ValueError("expected a snapshot manifest object")
    expected_hash = C.payload_hash({k: v for k, v in manifest.items() if k not in ("created", "hash")})
    source_revision = C.payload_hash({key: manifest[key] for key in ("notebook", "files", "assets")})
    if (manifest["revision"] != source_revision
            or (revision is not None and source_revision != revision)
            or manifest["hash"] != expected_hash
            or ("snapshot_hash" in art and art["snapshot_hash"] != expected_hash)):
        raise ValueError("snapshot manifest changed or belongs to a different revision")
    for key, maximum in (("pages", MAX_PAGES), ("images", MAX_PAGES), ("assets", MAX_ASSETS),
                         ("files", MAX_SIDECARS + 1)):
        limit(len(manifest[key]), maximum, "Snapshot " + key)
    records = manifest["files"] + manifest["assets"]
    if not any(r["file"] == art["worksheet"] and r["sha256"] == art["worksheet_sha256"] for r in records):
        raise ValueError("snapshot does not contain the original worksheet")
    checks = [("vault/" + r["file"], r["sha256"]) for r in records]
    checks.extend((p["render"], p["render_sha256"]) for p in manifest["pages"])
    checks.extend((im["file"], im["sha256"]) for im in manifest["images"])
    budget = CaptureBudget()
    for relative, digest in checks:
        content, _ = read_stable(within(dest, relative), max_bytes=budget.remaining)
        budget.charge(len(content))
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError("snapshot content changed: " + relative)
    return manifest


def verify_registered_snapshot(artifacts):
    """Recheck registered evidence and the ordered file paths exposed to the assessor."""
    try:
        registered = Path(artifacts["snapshot"])
        dest = root_dir(registered)
        if not artifacts["snapshot_hash"]:
            raise ValueError("missing registered snapshot digest")
        manifest = _sealed_snapshot(dest, None, artifacts)
        images = [within(dest, record["file"]).resolve() for record in manifest["images"]]
        recorded = []
        for value in artifacts["images"]:
            path = Path(value)
            if registered.is_absolute() and path.is_relative_to(registered):
                # Rebase the original chosen root while still validating every child.
                path = within(dest, path.relative_to(registered))
            elif path.is_absolute():
                path = checked(path)
            else:
                raise ValueError("registered snapshot image list changed")
            recorded.append(path.resolve())
        if images != recorded:
            raise ValueError("registered snapshot image list changed")
        return manifest
    except (KeyError, TypeError, OSError, RecursionError) as error:
        raise ValueError(f"invalid registered snapshot: {error}") from error


def freeze_submission(db, attempt: str, vault, state_dir, confirm_complete: bool,
                      accept_kept_ink: bool = False) -> dict:
    """Explicit submission: freeze an immutable, hash-identified snapshot of the notebook."""
    if not confirm_complete:
        raise ValueError("Submission needs the learner's confirmation that every page is written and synced "
                         "(--confirm-complete). Live sync completion cannot be proven from this device.")
    vault = _vault(vault)
    art = _session_artifacts(db, attempt)
    state_dir = state_root(vault, state_dir)
    checked(state_dir / "snapshots")
    if chosen_path(art.get("vault", vault)) != vault:
        raise ValueError("worksheet belongs to another vault")
    if art.get("snapshot_hash"):
        verify_registered_snapshot(art)
        return {"attempt": attempt, "status": "already_submitted", "snapshot": art["snapshot"],
                "snapshot_hash": art["snapshot_hash"], "images": art.get("images", [])}
    current = snapshot.status(vault, art["notebook"])
    dest = Path(state_dir) / "snapshots" / f"{attempt}-{current['revision'][:12]}"
    make_dirs(Path(dest.anchor), dest.parent.relative_to(dest.anchor))
    if checked(dest).exists():
        manifest = _sealed_snapshot(dest, current["revision"], art)
    else:
        manifest = snapshot.take(vault, art["notebook"], dest,
                                 expected={art["worksheet"]: art["worksheet_sha256"]},
                                 accept_kept_ink=accept_kept_ink)
    images = [str(within(dest, record["file"])) for record in manifest["images"]]
    ink = sum(p["strokes"] for p in manifest["pages"])
    store.update_session(db, art["session"], "submitted", {
        "snapshot": str(dest), "snapshot_hash": manifest["hash"], "images": images, "ink_strokes": ink})
    return {"attempt": attempt, "status": "submitted", "snapshot": str(dest), "snapshot_hash": manifest["hash"],
            "pages": manifest["pages"], "ink_strokes": ink, "images": images,
            "image_note": manifest.get("images_unavailable") or ("Assess from these page images. Transcribe faithfully and mark "
                                               "uncertain readings instead of guessing."),
            "empty": ink == 0}


def project(db, vault, state_dir, apply: bool, today: Optional[date] = None, scope: str = "personal") -> dict:
    """Regenerate managed Obsidian projections and acknowledge the outbox on success."""
    try:
        from runtime.workspace import render
    except ImportError as error:
        raise ValueError("runtime.workspace is not installed; cannot render Obsidian projections") from error
    vault_key = "projection:" + str(vault_root(vault))
    binding = db.execute("SELECT value FROM rl_meta WHERE key=?", (vault_key,)).fetchone()
    if binding and binding[0] != scope:
        raise ValueError("this vault already has a different projection scope")
    cursor_key = "delivered:" + str(vault_root(vault))
    cursor = db.execute("SELECT value FROM rl_meta WHERE key=?", (cursor_key,)).fetchone()
    last_seq = int(cursor[0]) if cursor else 0
    pending = store.scope_events(db, scope, after=last_seq)
    model = loop.projection(db, today=today, scope=scope)
    receipt = render.render(model, Path(vault), Path(state_dir), apply=apply)
    if apply and receipt["acknowledge"]:
        db.execute("INSERT OR IGNORE INTO rl_meta VALUES (?,?)", (vault_key, scope))
        seq = pending[-1]["seq"] if pending else last_seq
        db.execute("INSERT OR REPLACE INTO rl_meta VALUES (?,?)", (cursor_key, str(seq)))
        store.mark_outbox(db, (row["id"] for row in pending), "obsidian", ok=True)
    return {"events": len(pending), "applied": apply, "receipt": receipt}
