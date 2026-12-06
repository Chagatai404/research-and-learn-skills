"""Capture immutable, locally coherent worksheet submissions."""
import hashlib
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from runtime.contracts import canonical_json, payload_hash

from . import finenotes
from .device_merge import KEPT_INK
from ._limits import BudgetExceeded, CaptureBudget, MAX_ASSETS, MAX_PAGES, limit
from ._paths import _same_path, make_dirs, publish, publish_directory, read_stable, root_dir, staging_dir, within

_RENDER_WIDTH = 1024
_PDF_RASTER_EDGE = 1536


def _sha(content):
    return hashlib.sha256(content).hexdigest()


def _asset_paths(page):
    backdrop = page["backdrop"]
    if backdrop.get("kind") == "pdf":
        yield backdrop.get("path")
    for image in page["images"]:
        if "path" in image:
            yield image["path"]


def _gather(vault, folder_rel, budget, *, render=False):
    notebook, raw, mtimes = finenotes._capture(vault, folder_rel, budget)
    paths = set()
    for page in notebook["pages"]:
        for path in _asset_paths(page):
            paths.add(path if isinstance(path, str) else "<invalid asset path>")
            limit(len(paths), MAX_ASSETS, "FineNotes asset paths")
    missing = []
    assets = {}
    for relative in sorted(paths):
        try:
            path = within(vault, relative)
            canonical = path.relative_to(vault).as_posix()
            if canonical in raw or canonical in assets:
                continue
            content, mtime = read_stable(path, max_bytes=budget.remaining, budget_label="Notebook capture bytes remaining")
        except BudgetExceeded:
            raise
        except (OSError, ValueError):
            missing.append(relative)
            continue
        budget.charge(len(content))
        assets[canonical] = content
        mtimes[canonical] = mtime
    renders = {}
    pages = []
    for index, page in enumerate(notebook["pages"], 1):
        finenotes._render_geometry(page, _RENDER_WIDTH)
        record = {"id": page["id"], "file": page["file"], "sha256": page["sha256"],
                  "strokes": len(page["strokes"])}
        if render:
            path = f"renders/page-{index:04d}.svg"
            content = finenotes.render_page_svg(page, _RENDER_WIDTH).encode("utf-8")
            budget.charge(len(content))
            renders[path] = content
            record.update(render=path, render_sha256=_sha(content))
        pages.append(record)
    manifest = {
        "notebook": notebook["notebook"], "pages": pages,
        "files": [{"file": path, "sha256": _sha(content)} for path, content in sorted(raw.items())],
        "assets": [{"file": path, "sha256": _sha(content)} for path, content in sorted(assets.items())],
    }
    files = {f"vault/{path}": content for path, content in (raw | assets).items()}
    conflicts = [warning for warning in notebook["warnings"]
                 if "outside the worksheet page view" not in warning and not warning.endswith(KEPT_INK)]
    kept = [warning for warning in notebook["warnings"] if warning.endswith(KEPT_INK)]
    state = {
        "revision": payload_hash({key: manifest[key] for key in ("notebook", "files", "assets")}),
        "newest_mtime_age_s": max(0, (time.time_ns() - max(mtimes.values(), default=0)) / 1e9),
        "missing_assets": missing, "conflict_files": conflicts, "kept_ink": kept, "awaiting_metadata": notebook["awaiting_metadata"],
    }
    return state, manifest, files | renders, notebook["pages"]


def status(vault_root, folder_rel):
    """Report the latest locally observed revision and any gaps."""
    return _gather(root_dir(vault_root), folder_rel, CaptureBudget())[0]


def _assert_coherent(state, accept_kept_ink=False):
    if state["missing_assets"] or state["conflict_files"]:
        problems = state["missing_assets"] + state["conflict_files"]
        raise ValueError("Incomplete local notebook: " + ", ".join(problems))
    if state["awaiting_metadata"]:
        raise ValueError("Device page metadata is pending; wait for sync: " + ", ".join(state["awaiting_metadata"]))
    if state["kept_ink"] and not accept_kept_ink:
        raise ValueError(
            "Ink was erased on one device while another device was changing it, so the submission still contains it. "
            "This is not a sync delay. If that ink belongs in the answer, or does no harm, submit again with "
            "--accept-kept-ink. Otherwise erase it again on the tablet, let it sync, and submit. Details: "
            + ", ".join(state["kept_ink"]))


def _verify_expected(vault, manifest, expected):
    captured = {record["file"]: record["sha256"] for record in manifest["files"] + manifest["assets"]}
    for relative, sha in (expected or {}).items():
        canonical = within(vault, relative).relative_to(vault).as_posix()
        if canonical not in captured or captured[canonical] != sha:
            raise ValueError(f"File did not match the expected sha256: {canonical}")


def _pdf_page_count(pdfinfo, source):
    result = subprocess.run([pdfinfo, str(source)], text=True, errors="replace",
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    match = re.search(r"^Pages:\s*(\d+)\s*$", result.stdout, re.M)
    if result.returncode or not match:
        raise ValueError(f"Could not read PDF page count: {source.name}")
    count = int(match[1])
    limit(count, MAX_PAGES, "PDF backdrop pages")
    return count


def _pdf_references(stage, pages, hashes, pdfinfo):
    references = {}
    counts = {}
    vault = root_dir(stage / "vault")
    for index, page in enumerate(pages, 1):
        backdrop = page["backdrop"]
        if backdrop.get("kind") != "pdf":
            continue
        source = within(vault, backdrop["path"])
        canonical = source.relative_to(vault).as_posix()
        checksum = hashes[canonical]
        number = backdrop.get("page")
        if type(number) is not int or not 0 <= number < MAX_PAGES:
            raise ValueError(f"Invalid PDF backdrop page: {canonical}, index {number!r}")
        if pdfinfo and checksum not in counts:
            counts[checksum] = _pdf_page_count(pdfinfo, source)
        if number >= counts.get(checksum, MAX_PAGES):
            raise ValueError(f"PDF backdrop page is absent: {canonical}, index {number}")
        references[index] = (source, checksum, number)
    return references


def _rasterize(binary, source, number, target):
    subprocess.run([binary, "-f", str(number + 1), "-l", str(number + 1), "-singlefile",
                    "-scale-to", str(_PDF_RASTER_EDGE), "-png", str(source), str(target.with_suffix(""))],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    if not target.is_file():
        raise ValueError(f"PDF backdrop page is absent: {source.name}, index {number}")


def _compose(stage, pages, manifest, budget):
    try:
        from PIL import Image
    except ImportError:
        manifest["images_unavailable"] = "Pillow is not installed"
        return
    has_pdf = any(page["backdrop"].get("kind") == "pdf" for page in pages)
    binary = shutil.which("pdftoppm") if has_pdf else None
    if has_pdf and not binary:
        manifest["images_unavailable"] = "pdftoppm (Poppler) is not installed"
        return
    hashes = {record["file"]: record["sha256"] for record in manifest["files"] + manifest["assets"]}
    references = _pdf_references(stage, pages, hashes, shutil.which("pdfinfo") if has_pdf else None)
    make_dirs(stage, "images")
    with staging_dir(stage) as (rasters, _):
        for index, page in enumerate(pages, 1):
            reference = references.get(index)
            if reference is None:
                content = finenotes.render_page_png(page, _RENDER_WIDTH)
            else:
                source, sha, number = reference
                raster = within(rasters, f"{sha}-{number:04d}.png")
                if not raster.exists():
                    _rasterize(binary, source, number, raster)
                    budget.charge(raster.stat().st_size)
                with Image.open(raster) as background:
                    content = finenotes.render_page_png(page, _RENDER_WIDTH, background=background)
            budget.charge(len(content))
            relative = f"images/page-{index:04d}.png"
            publish(within(stage, relative), content)
            manifest["images"].append({"page": index, "file": relative, "sha256": _sha(content)})
    if rasters.exists():
        raise ValueError("Could not remove temporary PDF rasters")


def take(vault_root, folder_rel, dest_dir, *, expected=None, images=True, accept_kept_ink=False):
    """Seal a coherent notebook and its assessment images in a new directory."""
    target = Path(dest_dir).absolute()
    parent = root_dir(target.parent)
    dest = within(parent, target.name)
    if dest.exists():
        raise FileExistsError(dest)
    vault = root_dir(vault_root)
    budget = CaptureBudget()
    state, manifest, files, pages = _gather(vault, folder_rel, budget, render=True)
    _verify_expected(vault, manifest, expected)
    _assert_coherent(state, accept_kept_ink)
    with staging_dir(parent) as (stage, identity):
        for relative in sorted(files):
            _same_path(stage, identity)
            path = within(stage, relative)
            make_dirs(stage, path.parent.relative_to(stage))
            publish(path, files.pop(relative))
        manifest["images"] = []
        if images:
            try:
                _compose(stage, pages, manifest, budget)
            except subprocess.SubprocessError as error:
                raise ValueError(f"Could not rasterize worksheet PDF: {error}") from error
        del pages
        fresh, evidence, _, _pages = _gather(vault, folder_rel, CaptureBudget())
        _verify_expected(vault, evidence, expected)
        _assert_coherent(fresh, accept_kept_ink)
        if fresh["revision"] != state["revision"]:
            raise ValueError("Notebook changed during snapshot capture")
        manifest["revision"] = state["revision"]
        manifest["hash"] = payload_hash(manifest)
        manifest["created"] = datetime.now(timezone.utc).isoformat()
        publish(within(stage, "manifest.json"), (canonical_json(manifest) + "\n").encode("utf-8"))
        publish_directory(stage, identity, dest)
    return manifest
