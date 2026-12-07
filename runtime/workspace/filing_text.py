"""Properties and links in note text. Filing changes only exact vault-path wiki links and its own properties."""

import json
import posixpath
import re
import unicodedata
from urllib.parse import unquote

FRONT = re.compile(r"\A---[ \t]*\r?\n(?P<rows>.*?)^(?P<close>---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.M | re.S)
ROW = re.compile(r'''^(?P<indent> *)(?P<key>[^\s:'"#][^:\r\n]*|"[^"\r\n]+"|'[^'\r\n]+'):[ \t]*(?P<value>[^\r\n]*)''', re.M)
SCALAR = re.compile(r'''("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\r\n]*?)(?:[ \t]+#.*)?\s*$''')
YAML_COMMENT = re.compile(r'''(?<!\S)(\#[^\r\n]*)|"(?:[^"\\]|\\.)*"|'(?:[^']|'')*\'''')
LIST_MARK = re.compile(r"(?:[-*+]|\d+[.)])[ \t]+")
FENCE = re.compile(r"(`{3,}|~{3,})([^\r\n]*)")
SPANS = re.compile(  # inline code, comments and math, found from left to right
    r"\\[\\`$%]"  # an escaped marker opens nothing
    r"|(?<!`)(?P<tick>`+)(?!`)(?:(?!\n[ \t]*\r?\n)[\s\S])*?(?<!`)(?P=tick)(?!`)"
    r"|%%[\s\S]*?%%|<!--[\s\S]*?-->|\$\$[\s\S]*?\$\$"
    r"|\$(?![\s$])(?:\\.|[^$\\\r\n])*?(?<!\s)\$(?!\d)")
WIKI = re.compile(r"(?<!\\)\[\[([^\[\]\r\n]+)\]\]")
TARGET = re.compile(r"(?:(?!\\\||[|#^]).)*")
MARKDOWN = re.compile(
    r"(?<!\\)\[(?:\\.|[^\[\]\r\n]|\[[^\[\]\r\n]*\])*\]\([ \t]*"
    r"(?:<([^<>\r\n]*)>|((?:\\.|[^\s()\\]|\([^()\r\n]*\))+))(?=[\s)])"
    r"|^(?: {0,3}> ?)* {0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*(?:<([^<>\r\n]*)>|([^\s<>]+))", re.M)
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[{}\[\]:,]')


def _suffix(relative):
    return posixpath.splitext(relative)[1].casefold()


def _text(content):
    return content.decode("utf-8-sig")


def _encode(text, before):
    return (b"\xef\xbb\xbf" if before.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")


def _scalar(written):
    match = SCALAR.fullmatch(written)
    value = match[1].strip() if match else ""
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _properties(text):
    front = FRONT.match(text)
    result = {}
    rows = list(ROW.finditer(front["rows"])) if front else []
    indent = min((row["indent"] for row in rows), default="")
    for row in rows:
        if row["indent"] != indent:
            continue
        key = row["key"].strip().strip("'\"")
        result[key] = _scalar(row["value"]) if key not in result else ""
    return front, result


def _add_properties(text, additions):
    """Add the missing properties, and say which lines were added so that undo can take them out."""
    front, existing = _properties(text)
    additions = [(key, value) for key, value in additions if key not in existing]
    if not additions:
        return text, None
    if not front and re.match(r"\A---[ \t]*\r?\n", text):
        raise ValueError("Unclosed frontmatter")
    if front and re.search(r"^(?!\s*#)\s*[\[{]", front["rows"], re.M):
        raise ValueError("Filing needs block-style YAML properties to add missing properties")
    newline = "\r\n" if "\r\n" in text else "\n"
    indent = min((row["indent"] for row in ROW.finditer(front["rows"])), default="") if front else ""
    rows = [f"{indent}{key}: {value}{newline}" for key, value in additions]
    added = {"rows": rows, "block": not front}
    if front:
        end = front.start("close")
        return text[:end] + "".join(rows) + text[end:], added
    return f"---{newline}{''.join(rows)}---{newline}{text}", added


def _drop_properties(text, added):
    """Take out the added property lines that the user did not change."""
    front = FRONT.match(text)
    if not front or not added:
        return text
    rows = front["rows"].splitlines(keepends=True)
    for row in added["rows"]:
        if row in rows:
            rows.remove(row)
    if added["block"] and not rows:
        return text[front.end():]
    return text[:front.start("rows")] + "".join(rows) + text[front.end("rows"):]


def _blank(text):
    return re.sub(r"[^\r\n]", " ", text)


def _mask(text):
    """Hide code, math and comments without changing any offsets."""
    front = FRONT.match(text)
    head = front.end() if front else 0
    lines, fence, quoted, paragraph, listed = [], None, False, False, False
    for line in text[head:].splitlines(keepends=True):
        payload = re.sub(r"^(?: {0,3}> ?)+", "", line)
        stripped = payload.lstrip(" \t")
        indented = payload.startswith(("    ", "\t"))
        marked = LIST_MARK.match(stripped)
        mark = FENCE.match(stripped[marked.end() if marked else 0:]) if listed or marked or not indented else None
        if fence and quoted and payload == line:
            fence = None  # the quote that held the code block ended
        if fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
            lines.append(_blank(line))
            continue
        if marked:
            listed = True
        elif stripped.strip() and payload[:1] not in (" ", "\t"):
            listed = False
        if mark:
            fence, quoted, paragraph = mark[1], payload != line, False
            lines.append(_blank(line))
        elif indented and not paragraph and not listed:
            lines.append(_blank(line))
        else:
            lines.append(line)
            paragraph = bool(payload.strip())
    body = SPANS.sub(lambda span: span[0] if span[0].startswith("\\") else _blank(span[0]), "".join(lines))
    return YAML_COMMENT.sub(lambda token: _blank(token[0]) if token[1] else token[0], text[:head]) + body


def _canvas_files(text):
    """The `"file"` string tokens of a canvas, with their decoded values."""
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return
    tokens = list(JSON_TOKEN.finditer(text))
    for key, colon, value in zip(tokens, tokens[1:], tokens[2:]):
        if key[0] == '"file"' and colon[0] == ":" and value[0].startswith('"'):
            yield value, json.loads(value[0])


def _rewrite(text, moves, canvas=False):
    """Point exact vault-path links at the new places. Nothing else changes."""
    if canvas:
        forms = moves
        spans = [(token.start(), token.end(), value) for token, value in _canvas_files(text)]
    else:
        forms = moves | {old[:-3]: new[:-3] for old, new in moves.items() if _suffix(old) == ".md"}
        spans = [(match.start(1), match.start(1) + len(TARGET.match(match[1])[0]), None)
                 for match in WIKI.finditer(_mask(text))]
    forms = {unicodedata.normalize("NFC", old): new for old, new in forms.items()}
    pieces, offset = [], 0
    for start, end, value in spans:
        written = value if canvas else text[start:end]
        new = forms.get(unicodedata.normalize("NFC", written))
        if new is None:
            continue
        if unicodedata.is_normalized("NFC", written):
            new = unicodedata.normalize("NFC", new)
        pieces.extend((text[offset:start], json.dumps(new, ensure_ascii=False) if canvas else new))
        offset = end
    return "".join([*pieces, text[offset:]])


def _targets(text, canvas=False):
    """Every local link target, wiki links first, each kind in order of appearance."""
    if canvas:
        return ["/" + value for _, value in _canvas_files(text)]
    masked = _mask(text)
    found = [TARGET.match(match[1])[0] for match in WIKI.finditer(masked)]
    for match in MARKDOWN.finditer(masked):
        written = text[match.start(match.lastindex):match.end(match.lastindex)]
        plain = re.sub(r"\\([\\ ()<>])", r"\1", written).split("#")[0]
        found.append("" if SCHEME.match(plain) else unquote(plain))
    return found
