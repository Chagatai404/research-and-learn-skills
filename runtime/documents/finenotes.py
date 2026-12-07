"""Read FineNotes 3.0.0 and create PDF-backed worksheets."""
import base64
import json
import re
import uuid
import zlib
from collections import defaultdict
from datetime import datetime, timezone
from html import escape

from runtime.contracts import canonical_json, payload_hash

from ._limits import (
    BudgetExceeded, CaptureBudget, MAX_DEVICES_PER_PAGE, MAX_INFLATED_BYTES,
    MAX_NOTE_FILE_BYTES, MAX_PAGES, MAX_PIXELS_PER_PAGE, MAX_POINTS_PER_PAGE,
    MAX_SIDECARS, MAX_STROKES_PER_PAGE, limit,
)
from .device_merge import merge_pages
from ._paths import _create_dirs, publish, read_stable, remove_created_dirs, root_dir, within

_SUFFIX = ".notebook.md"
_DEVICE = r"[a-z0-9-]{1,32}"
_DEVICE_FILE = re.compile(rf"(.+)\.({_DEVICE})\.md")
_FEATURES = {"sticky", "connectors", "tilt", "tape", "side-space", "shape-content",
             "text-turn", "boards", "pdf-tabs", "device-pages"}
_PAGE_FIELDS = {"kind", "geometry", "backdrop", "board", "epoch", "bookmarked",
                "tab", "title", "titleLevel", "markId"}
_ELEMENT_LISTS = frozenset({
    "chapters", "comments", "connectors", "equations", "graphs", "images", "links",
    "regions", "sections", "strokes", "tables", "tasks", "textBoxes",
})
_COLOR = re.compile(r"#[0-9a-f]{3,4}|#[0-9a-f]{6}|#[0-9a-f]{8}", re.I)
_A4 = {"width": 1024, "height": 1448}


def _block(text, label):
    match = re.search(rf"^[ \t]*%%{label}[ \t]*\r?\n(.*?)\r?\n[ \t]*%%[ \t]*\r?$",
                      text, re.M | re.S)
    if match is None:
        raise ValueError(f"Missing {label} payload")
    return match[1].strip()


def _encode(document, label):
    compressor = zlib.compressobj(wbits=-15)
    encoded = compressor.compress(canonical_json(document).encode()) + compressor.flush()
    return label + ":" + base64.b64encode(encoded).decode("ascii")


def _decode(payload, budget):
    label, separator, encoded = payload.partition(":")
    version, *features = label.split("+")
    if version != "v2" or not separator:
        raise ValueError(f"Unsupported FineNotes payload version: {version}")
    notebook_id = None
    for feature in features:
        name, equals, value = feature.partition("=")
        if name not in _FEATURES or (equals and name != "device-pages"):
            raise ValueError(f"Unsupported FineNotes feature: {name}")
        if name == "device-pages":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                raise ValueError("Invalid FineNotes device-pages ID")
            notebook_id = notebook_id or value
    data = base64.b64decode(re.sub(r"\s+", "", encoded), validate=True)
    decoder = zlib.decompressobj(wbits=-15)
    maximum = min(MAX_INFLATED_BYTES, budget.remaining)
    decoded = decoder.decompress(data, maximum + 1)
    if maximum == budget.remaining:
        budget.charge(len(decoded))
    else:
        limit(len(decoded), MAX_INFLATED_BYTES, "Inflated bytes per FineNotes payload")
        budget.charge(len(decoded))
    if not decoder.eof or decoder.unused_data:
        raise ValueError("Incomplete FineNotes payload")
    budget.charge_json(decoded)
    try:
        document = json.loads(decoded)
    except RecursionError as error:
        raise BudgetExceeded("FineNotes JSON nesting is too deep") from error
    if not isinstance(document, dict):
        raise ValueError("FineNotes payload must contain an object")
    return document, notebook_id


def create_notebook(vault_root, folder_rel, pdf_rel, page_count, title, *, published_pdf_rel=None):
    """Create the native notebook for an A4 worksheet in an exclusive new folder."""
    vault = root_dir(vault_root)
    folder = within(vault, folder_rel)
    pdf = within(vault, pdf_rel)
    if pdf.suffix.lower() != ".pdf" or not pdf.is_file():
        raise ValueError("The worksheet PDF must exist inside the vault")
    if read_stable(pdf, prefix=5)[0] != b"%PDF-":
        raise ValueError("Invalid worksheet PDF")
    if type(page_count) is not int or page_count < 1:
        raise ValueError("Expected a positive page count")
    limit(page_count, MAX_PAGES, "Pages per notebook")
    if not isinstance(title, str) or not title.strip() or any(ord(c) < 32 for c in title):
        raise ValueError("Expected a single-line notebook title")
    if "%%" in title:
        raise ValueError("Notebook title cannot contain Markdown comment markers")
    if not folder.parent.is_dir():
        raise FileNotFoundError(folder.parent)
    note = within(vault, folder.relative_to(vault) / (folder.name + _SUFFIX))
    backdrop = within(vault, published_pdf_rel) if published_pdf_rel else pdf
    notebook_id = uuid.uuid4().hex[:16]
    document = {
        "version": 2, "requires": ["device-pages"], "view": {"width": 1024, "scrollY": 0, "scale": 1},
        "pages": [{"id": f"p{i+1}", "kind": "ink", "geometry": _A4,
                   "backdrop": {"kind": "pdf", "path": backdrop.relative_to(vault).as_posix(), "page": i},
                   "images": [], "textBoxes": [], "strokes": []} for i in range(page_count)],
    }
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    payload = _encode(document, f"v2+device-pages={notebook_id}")
    body = (f"---\ngoodobsidian: true\ngoodobsidian-version: 2\ncreated: {stamp}\n"
            f"modified: {stamp}\n---\n\n# {title.strip()}\n\n%%goodobsidian\n{payload}\n%%\n")
    created = _create_dirs(vault, folder.relative_to(vault))
    if not created or created[-1][0] != folder:
        raise FileExistsError(folder)
    try:
        publish(note, body.encode())
    except (OSError, ValueError):
        remove_created_dirs(created)
        raise
    return [note.relative_to(vault).as_posix()]


def _object(value):
    return value if isinstance(value, dict) else {}


def _records(value):
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _count(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _fnv(text):
    result = 0xcbf29ce484222325
    for byte in text.encode("utf-8"):
        result = (result ^ byte) * 0x100000001b3 % (1 << 64)
    return f"{result:016x}"


def _number(value, fallback=0):
    if type(value) in (float, int) and abs(value) < 1e12:
        return value
    return fallback


def _ink_budget(strokes):
    if not isinstance(strokes, list):
        return
    limit(len(strokes), MAX_STROKES_PER_PAGE, "Strokes per FineNotes page")
    samples = sum(len(stroke["pts"]) for stroke in strokes
                  if isinstance(stroke, dict) and isinstance(stroke.get("pts"), list))
    limit((samples + 2) // 3, MAX_POINTS_PER_PAGE, "Points per FineNotes page")


def _page(stored, files, mtimes):
    _ink_budget(stored.get("strokes"))
    page = {**stored, "file": files[0], "files": files, "sha256": payload_hash(stored),
            "mtime": max(mtimes[file] for file in files) / 1e9}
    page["geometry"] = {dim: max(1, _number(_object(stored.get("geometry")).get(dim), default))
                        for dim, default in _A4.items()}
    page["backdrop"] = _object(stored.get("backdrop")) or {"kind": "blank"}
    page["images"] = _records(stored.get("images"))
    page["strokes"] = []
    for stroke in _records(stored.get("strokes")):
        points = stroke.get("pts", [])
        if not isinstance(points, list):
            points = []
        values = [_number(value) / (255 if offset % 3 == 2 else 100)
                  for offset, value in enumerate(points[:len(points) // 3 * 3])]
        page["strokes"].append({**stroke, "pts": values, "color": stroke.get("color", "#1a1a1a"),
                                "size": _number(stroke.get("size"), 3), "tool": stroke.get("tool", "pen")})
    return page


def _capture(vault_root, folder_rel, budget=None):
    budget = CaptureBudget() if budget is None else budget
    vault = root_dir(vault_root)
    folder = within(vault, folder_rel)
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    candidates = []
    for path in folder.iterdir():
        if path.name.endswith(_SUFFIX):
            candidates.append(path)
            if len(candidates) > 1:
                break
    if len(candidates) != 1:
        raise ValueError(f"Expected exactly one {_SUFFIX} in {folder}")
    data, mtimes = {}, {}

    def read(path):
        relative = path.relative_to(vault).as_posix()
        maximum = min(MAX_NOTE_FILE_BYTES, budget.remaining)
        label = "Notebook capture bytes remaining" if maximum == budget.remaining else "FineNotes file bytes"
        content, mtime = read_stable(within(vault, relative), max_bytes=maximum, budget_label=label)
        budget.charge(len(content))
        data[relative], mtimes[relative] = content, mtime
        return relative, content.decode("utf-8-sig")

    note, text = read(candidates[0])
    title_match = re.search(r"^# (.+?)\r?$", text, re.M)
    title = title_match[1] if title_match else candidates[0].name[:-len(_SUFFIX)]
    stored, device_id = _decode(_block(text, "goodobsidian"), budget)
    warnings = []
    awaiting = set()
    metas, sidecars = {}, defaultdict(dict)
    if isinstance(stored.get("pages"), list):
        limit(len(stored["pages"]), MAX_PAGES, "Pages per notebook")
    legacy = _records(stored.get("pages"))
    for page in legacy:
        _ink_budget(page.get("strokes"))
    if stored.get("beside"):
        warnings.append("PDF tabs beside the notebook are outside the worksheet page view")
    if device_id:
        home = within(vault, folder.relative_to(vault) / "Pages" / device_id)
        if home.exists():
            listing = []
            for path in home.iterdir():
                if path.name.lower().endswith(".md"):
                    listing.append(path)
                    limit(len(listing), MAX_SIDECARS, "FineNotes sidecar files")
            for path in sorted(listing):
                match = _DEVICE_FILE.fullmatch(path.name)
                try:
                    relative, body = read(path)
                    if match is None:
                        raise ValueError("Invalid device sidecar name")
                    stem, device = match.groups()
                    meta = stem == "_meta"
                    payload = _block(body, "finenotes-meta" if meta else "finenotes-page")
                    record, _ = _decode(payload, budget)
                    if record.get("dev") != device:
                        raise ValueError("Device ID differs from filename")
                    if meta:
                        if isinstance(record.get("pages"), list):
                            limit(len(record["pages"]), MAX_PAGES, "Page registers per device")
                        metas[device] = record, relative
                    elif not isinstance(record.get("page"), str) or not _count(record.get("rev")):
                        raise ValueError("Invalid page record")
                    elif device in sidecars[record["page"]]:
                        raise ValueError("Duplicate page record")
                    else:
                        _ink_budget(record.get("strokes"))
                        sidecars[record["page"]][device] = record, _fnv(payload), relative
                        limit(len(sidecars[record["page"]]), MAX_DEVICES_PER_PAGE, "Device files per FineNotes page")
                except BudgetExceeded:
                    raise
                except (ValueError, OSError, zlib.error) as error:
                    warnings.append(f"Unreadable device file {path.name}: {error}")
        if any(ident.startswith("~") for ident in sidecars):
            warnings.append("Notebook-wide sidecars are outside the worksheet page view")
        merged = merge_pages(legacy, metas, sidecars, page_fields=_PAGE_FIELDS,
                             element_lists=_ELEMENT_LISTS, max_pages=MAX_PAGES)
        pages = merged.pages
        warnings.extend(merged.warnings)
        awaiting.update(merged.awaiting)
    else:
        pages = ((page, []) for page in legacy)
    normalized = [_page(page, [*files, note, *(file for _, file in metas.values())], mtimes)
                  for page, files in pages]
    if not normalized:
        warnings.append("Notebook has no readable pages")
    return {"title": title, "notebook": note, "pages": normalized, "warnings": sorted(set(warnings)),
            "awaiting_metadata": sorted(awaiting)}, data, mtimes


def read_notebook(vault_root, folder_rel):
    """Return ordered worksheet pages and any local coherence warnings."""
    return _capture(vault_root, folder_rel)[0]


def _render_geometry(page, width_px):
    if type(width_px) is not int or not 1 <= width_px <= 8192:
        raise ValueError("Expected width_px from 1 to 8192")
    geometry = _object(page.get("geometry"))
    width, height = (max(1, _number(geometry.get(key), value)) for key, value in _A4.items())
    pixels_high = max(1, round(height / width * width_px))
    limit(width_px * pixels_high, MAX_PIXELS_PER_PAGE, "Rendered page pixels")
    if pixels_high > 16384:
        raise ValueError("Page is too tall to render at this resolution")
    return width, height, pixels_high


def _drawing(page, width_px):
    width, height, pixels_high = _render_geometry(page, width_px)
    _ink_budget(page.get("strokes"))
    strokes = []
    for stroke in _records(page.get("strokes")):
        points = stroke.get("pts", [])
        if not isinstance(points, list):
            continue
        coords = [(_number(points[i]), _number(points[i+1])) for i in range(0, len(points)-2, 3)]
        color = stroke.get("color")
        color = color if isinstance(color, str) and _COLOR.fullmatch(color) else "#1a1a1a"
        size = max(0.1, min(500, _number(stroke.get("size"), 3)))
        if coords:
            strokes.append((coords, color, size, stroke.get("tool") == "highlighter"))
    return width, height, pixels_high, strokes


def render_page_svg(page, width_px):
    """Render ink in page coordinates and attach a non-executable backdrop reference."""
    width, height, pixels_high, strokes = _drawing(page, width_px)
    backdrop = escape(canonical_json(page.get("backdrop", {})), quote=False)
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" '
           f'height="{pixels_high}" viewBox="0 0 {width} {height}">',
           f"<metadata>{backdrop}</metadata>", '<rect width="100%" height="100%" fill="white"/>']
    for coords, color, size, highlighter in strokes:
        opacity = ' opacity="0.4"' if highlighter else ""
        if len(coords) == 1:
            x, y = coords[0]
            svg.append(f'<circle cx="{x}" cy="{y}" r="{size / 2}" fill="{color}"{opacity}/>')
        else:
            points = " ".join(f"{x},{y}" for x, y in coords)
            svg.append(f'<polyline points="{points}" fill="none" stroke="{color}"{opacity} '
                       f'stroke-width="{size}" stroke-linecap="round" stroke-linejoin="round"/>')
    return "\n".join([*svg, "</svg>"]) + "\n"


def render_page_png(page, width_px, *, background=None):
    """Return standalone ink-overlay PNG bytes when Pillow is installed."""
    from io import BytesIO

    from .worksheet import ToolUnavailable

    try:
        from PIL import Image, ImageColor, ImageDraw, PngImagePlugin
    except ImportError as error:
        raise ToolUnavailable("Pillow is required for PNG ink rendering") from error
    width, _, pixels_high, strokes = _drawing(page, width_px)
    scale = width_px / width
    if background is None:
        canvas = Image.new("RGB", (width_px, pixels_high), "white")
    else:
        limit(background.width * background.height, MAX_PIXELS_PER_PAGE, "PDF raster pixels")
        canvas = background.convert("RGB").resize((width_px, pixels_high), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(canvas, "RGBA")
    for coords, color, size, highlighter in strokes:
        pixel = [(x * scale, y * scale) for x, y in coords]
        radius = max(0.5, size * scale / 2)
        fill = ImageColor.getcolor(color, "RGBA")
        if highlighter:
            fill = (*fill[:3], round(fill[3] * 0.4))
        if len(pixel) == 1:
            x, y = pixel[0]
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=fill)
        else:
            draw.line(pixel, width=max(1, round(size * scale)), fill=fill, joint="curve")
    info = PngImagePlugin.PngInfo()
    info.add_text("Backdrop", canonical_json(page.get("backdrop", {})))
    result = BytesIO()
    canvas.save(result, format="PNG", pnginfo=info)
    return result.getvalue()
