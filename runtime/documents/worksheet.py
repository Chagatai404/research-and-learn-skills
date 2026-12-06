"""Deterministic learner-facing source and optional PDF compilation."""
import hashlib
import importlib
import json
import re
import shutil
import subprocess
from pathlib import Path

from runtime.contracts import canonical_json, require_known

from ._math import render_math
from ._paths import _remove_if_same, publish, root_dir, staging_dir, within

FOOTER = "Research & Learn — an open-source project by Ilimni"
_TEMPLATES = Path(__file__).resolve().parents[2] / "templates" / "worksheet"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TEXT = re.compile(r"[\x00-\x09\x0b-\x1f#\\]|\^\^")
_TEX_ESCAPE = dict(zip("&%_$~{}", (r"\&", r"\%", r"\_", r"\$", r"\textasciitilde{}", r"\{", r"\}")))


class ToolUnavailable(RuntimeError):
    """No requested worksheet compiler is available."""


class _TypstCompileError(RuntimeError):
    """The available Typst compiler could not typeset validated source."""


def _text(value):
    if not isinstance(value, str) or _TEXT.search(value):
        raise ValueError("Use plain text with inline $math$ where supported")
    return value


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"Invalid worksheet ID: {value!r}")
    return value


def _number(value, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        raise ValueError(f"Expected a number from {minimum} to {maximum}")
    return f"{value:.8f}".rstrip("0").rstrip(".")


def _plain(text, engine):
    if engine == "typst":
        return f"#text({json.dumps(text, ensure_ascii=False)})"
    return "".join(_TEX_ESCAPE.get(char, char) for char in text)


def _prompt(value, engine):
    if not isinstance(value, str) or "^^" in value or not value.strip():
        raise ValueError("Expected a non-empty prompt")
    pieces = value.split("$")
    if len(pieces) % 2 == 0:
        raise ValueError("Unclosed inline math")
    return "".join(render_math(piece, engine) if i % 2 else _plain(_text(piece), engine)
                   for i, piece in enumerate(pieces) if piece or i % 2)


def _figure(figure, engine):
    """Draw an allowlisted polyline on a 100 x 45 mm canvas."""
    if not isinstance(figure, dict) or figure.get("kind") != "polyline":
        raise ValueError("Only polyline figures are supported")
    points = figure.get("points")
    if not isinstance(points, list) or not 2 <= len(points) <= 100:
        raise ValueError("A figure needs 2–100 points")
    coords = [(_number(x, 0, 100), _number(y, 0, 45)) for x, y in points]
    if engine == "typst":
        lines = (f"place(top + left, dx: {x}mm, dy: {y}mm, "
                 f"line(end: ({float(u)-float(x):.8f}mm, {float(v)-float(y):.8f}mm)))"
                 for (x, y), (u, v) in zip(coords, coords[1:]))
        return "#block(width: 100mm, height: 45mm)[\n" + "\n".join("#" + line for line in lines) + "\n]"
    lines = []
    for (x, y), (u, v) in zip(coords, coords[1:]):
        x, y, u, v = float(x), 45 - float(y), float(u), 45 - float(v)
        lines.append(rf"\qbezier({x:.8f},{y:.8f})({(x+u)/2:.8f},{(y+v)/2:.8f})({u:.8f},{v:.8f})")
    return "\n".join((r"\par\setlength{\unitlength}{1mm}\begin{picture}(100,45)",
                      *lines, r"\end{picture}\par"))


def render_source(spec, engine="typst"):
    """Render structured questions. Rubric fields are never read by the renderer."""
    require_known(engine, ("typst", "latex"), "engine")
    if spec.get("schema") != "rl-worksheet/1":
        raise ValueError("Expected rl-worksheet/1")
    _identifier(spec.get("id"))
    title = _plain(_text(spec.get("title")), engine)
    subject = _plain(_text(spec.get("subject", "")), engine)
    footer = FOOTER
    if spec.get("footer"):
        footer = _text(spec["footer"]) + " · " + FOOTER
    footer = _plain(footer, engine)
    items = spec.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("A worksheet needs at least one item")
    if engine == "typst":
        template = (_TEMPLATES / "sheet.typ").read_text(encoding="utf-8")
        parts = [f"#let footer_text = [{footer}]\n{template}", f"= {title}", subject, ""]
    else:
        template = (_TEMPLATES / "sheet.tex").read_text(encoding="utf-8")
        parts = [template, rf"\newcommand{{\WorksheetFooter}}{{{footer}}}",
                 r"\begin{document}", rf"{{\LARGE\bfseries {title}}}\par", subject, ""]
    used = set()
    for item in items:
        ident = _identifier(item.get("id"))
        if ident in used:
            raise ValueError(f"Duplicate item ID: {ident}")
        used.add(ident)
        space = item["space"]
        kind = require_known(space.get("kind"), ("blank", "lined", "grid"), "answer space")
        height = _number(space.get("height_mm"), 1, 230)
        label = ident
        if "points" in item:
            label += " (" + _number(item["points"], 0, 10000) + " points)"
        prompt = _prompt(item.get("prompt"), engine)
        figure = _figure(item["figure"], engine) if "figure" in item else ""
        if engine == "typst":
            parts.extend((f'#context mark("{ident}:start") *{_plain(label, engine)}*  {prompt}',
                          figure, f'#answer("{kind}", {height}mm)', f'#context mark("{ident}:end")', ""))
        else:
            stride = {"grid": 5, "lined": 8, "blank": 0}[kind]
            rows = int(float(height) / stride) + 1 if stride else 0
            parts.extend((rf"\noindent\label{{{ident}:start}}\textbf{{{_plain(label, engine)}}}\quad {prompt}\par",
                          figure, rf"\Answer{{{height}}}{{{stride}}}{{{rows}}}",
                          rf"\label{{{ident}:end}}\par", ""))
    if engine == "typst":
        parts.append('#context mark("worksheet:end")')
    else:
        parts.extend((r"\label{worksheet:end}", r"\end{document}"))
    return "\n".join(parts) + "\n"


def _run(argv, cwd):
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} failed:\n{result.stdout[-4000:]}\n{result.stderr[-4000:]}")
    return result.stdout


def _engines(engine):
    require_known(engine, ("auto", "typst", "latex"), "engine")
    if engine in ("auto", "typst"):
        binary = shutil.which("typst")
        if binary:
            return "typst", binary, None
        try:
            return "typst", None, importlib.import_module("typst")
        except ImportError:
            pass
    if engine in ("auto", "latex") and (binary := shutil.which("lualatex")):
        return "latex", binary, None
    raise ToolUnavailable(f"No {engine} worksheet compiler is available")


def _compile_pdf(source, stage, engine, binary, module):
    pdf = stage / "worksheet.pdf"
    if engine == "latex":
        tex = stage / "worksheet.tex"
        tex.write_text(source, encoding="utf-8")
        _run([binary, "--disable-installer", "--no-shell-escape", "--interaction=nonstopmode",
              "--halt-on-error", tex.name] if "miktex" in binary.lower() else
             [binary, "--no-shell-escape", "--interaction=nonstopmode", "--halt-on-error", tex.name], stage)
        aux = tex.with_suffix(".aux").read_text(encoding="utf-8")
        positions = dict(re.findall(r"\\newlabel\{([^}]+)\}\{\{[^}]*\}\{(\d+)\}", aux))
    else:
        typ = stage / "worksheet.typ"
        typ.write_text(source, encoding="utf-8")
        try:
            if binary:
                _run([binary, "compile", typ.name, pdf.name], stage)
                result = _run([binary, "query", typ.name, "<worksheet-position>", "--field", "value"], stage)
            else:
                module.compile(str(typ), output=str(pdf))
                result = module.query(str(typ), "<worksheet-position>", field="value")
        except RuntimeError as error:
            raise _TypstCompileError(f"Typst could not typeset this worksheet. Use engine=latex.\n{error}") from error
        positions = dict(json.loads(result))
    return pdf.read_bytes(), positions


def compile(spec, out_dir, engine="auto", *, private_dir=None):
    """Compile into existing caller-owned directories, with exclusive publication."""
    automatic = engine == "auto"
    engine, binary, module = _engines(engine)
    source = render_source(spec, engine)
    out = root_dir(out_dir)
    ident = spec["id"]
    pdf = within(out, f"{ident}.pdf")
    rubric_file = None
    if private_dir is not None:
        private = root_dir(private_dir)
        if private.is_relative_to(out):
            raise ValueError("The private rubric must be outside the learner output folder")
        rubric_file = within(private, f"{ident}.rubric.json")
    for target in (pdf, rubric_file):
        if target is not None and target.exists():
            raise FileExistsError(target)
    with staging_dir(out) as (stage, _):
        try:
            content, positions = _compile_pdf(source, stage, engine, binary, module)
        except _TypstCompileError as error:
            if not automatic:
                raise
            try:
                engine, binary, module = _engines("latex")
            except ToolUnavailable:
                raise error from None
            content, positions = _compile_pdf(render_source(spec, engine), stage, engine, binary, module)
    pages = int(positions["worksheet:end"])
    regions = [{"item": item["id"], "page": page}
               for item in spec["items"]
               for page in range(int(positions[item["id"] + ":start"]),
                                 int(positions[item["id"] + ":end"]) + 1)]
    rubric_identity = None
    if rubric_file is not None:
        rubric_identity = publish(rubric_file, (canonical_json(spec.get("rubric", [])) + "\n").encode("utf-8"))
    try:
        publish(pdf, content)
    except (OSError, ValueError):
        if rubric_file is not None:
            _remove_if_same(rubric_file, rubric_identity, Path.unlink)
        raise
    return {"pdf": str(pdf), "pages": pages, "sha256": hashlib.sha256(content).hexdigest(),
            "engine": engine, "regions": regions}
