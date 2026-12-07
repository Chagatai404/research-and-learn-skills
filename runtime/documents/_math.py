"""Validate a small LaTeX math language and translate it to Typst."""
import re

_LEXER = re.compile(r"\\(?:[A-Za-z]+|[{}])|[A-Za-z]+|[0-9]+(?:\.[0-9]+)?|[{}()[\]|=+*/^_<>,.\-]|[ \t]+")
_GREEK = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega".split()
_SYMBOLS = {
    **dict(zip(_GREEK, "αβγδεζηθικλμνξοπρστυφχψω", strict=True)),
    **dict(zip((name.capitalize() for name in _GREEK), "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ", strict=True)),
    "varepsilon": "ε", "vartheta": "ϑ", "varpi": "ϖ", "varrho": "ϱ",
    "varsigma": "ς", "varphi": "φ", "langle": r"\⟨", "rangle": r"\⟩",
    "otimes": "⊗", "oplus": "⊕", "dagger": "†", "cdot": "⋅", "times": "×",
    "pm": "±", "le": "≤", "ge": "≥", "ne": "≠", "leq": "≤", "geq": "≥", "neq": "≠",
    "approx": "≈", "sim": "∼", "in": "∈", "to": "→", "infty": "∞",
    "sum": "∑", "prod": "∏", "int": "∫", "partial": "∂", "nabla": "∇",
    "ldots": "…", "cdots": "⋯",
}
# Use the conventional TeX epsilon/phi forms.
_SYMBOLS.update(epsilon="ϵ", phi="ϕ")
_ACCENTS = {"hat", "bar", "tilde", "vec"}
_WORD_COMMANDS = {"mathbb": "bb", "mathrm": "upright", "operatorname": "op"}
_OPEN = {"(", "[", r"\{", "|", r"\langle"}
_CLOSE = {")", "]", r"\}", "|", r"\rangle"}
_ESCAPED = {ch: "\\" + ch for ch in "()[],./|"}
_END = {None, "}", r"\right"}


def _literal(token):
    if token.startswith("\\"):
        return _SYMBOLS.get(token[1:], token)
    return _ESCAPED.get(token, token)


def _embedded(body):
    # The nested math expression isolates its punctuation from Typst function arguments.
    return "#[$" + body + "$]" if body else "#[]"


class _Parser:
    def __init__(self, text):
        tokens = _LEXER.findall(text)
        if not text.strip() or "".join(tokens) != text:
            raise ValueError("Unsupported inline math syntax")
        self.tokens = iter(token for token in tokens if not token.isspace())
        self.current = next(self.tokens, None)

    def take(self):
        token = self.current
        self.current = next(self.tokens, None)
        return token

    def expect(self, expected):
        if self.current != expected:
            raise ValueError(f"Expected {expected!r} in inline math")
        self.take()

    def sequence(self, depth=0, end=frozenset({None})):
        if depth > 8:
            raise ValueError("Inline math nesting exceeds 8 levels")
        parts = []
        scripts = set()
        while self.current not in end:
            token = self.take()
            if token in _END or token in {")", "]"}:
                raise ValueError("Unmatched delimiter in inline math")
            if token in {"^", "_"}:
                if not parts or token in scripts:
                    raise ValueError(f"Missing base or repeated {token} script in inline math")
                scripts.add(token)
                parts.append(token + _embedded(self.argument(depth)))
            else:
                scripts.clear()
                parts.append(self.atom(token, depth))
        return " ".join(parts)

    def group(self, depth):
        self.expect("{")
        body = self.sequence(depth + 1, frozenset({"}"}))
        self.expect("}")
        return body

    def argument(self, depth):
        if self.current == "{":
            return self.group(depth)
        token = self.take()
        if token and ((token.startswith("\\") and token[1:] in _SYMBOLS) or
                      (len(token) == 1 and token.isalnum())):
            return _literal(token)
        raise ValueError("Use braces around this inline math argument")

    def atom(self, token, depth):
        if token in {"(", "["}:
            # Mixed closing brackets are valid interval notation.
            body = self.sequence(depth + 1, frozenset({")", "]"}))
            return f"{_literal(token)} {body} {_literal(self.take())}"
        if token == "{":
            body = self.sequence(depth + 1, frozenset({"}"}))
            self.expect("}")
            return _embedded(body)
        if token.startswith("\\"):
            return self.command(token, depth)
        if token.isalpha() and len(token) > 1:
            raise ValueError(f"Use \\mathrm or \\operatorname for math identifier {token!r}")
        return _literal(token)

    def command(self, token, depth):
        name = token[1:]
        if name in _SYMBOLS or token in {r"\{", r"\}"}:
            return _literal(token)
        if name == "left":
            left = self.take()
            if left not in _OPEN:
                raise ValueError(r"Expected an opening delimiter after \left")
            body = self.sequence(depth + 1, frozenset({r"\right"}))
            self.expect(r"\right")
            right = self.take()
            if right not in _CLOSE:
                raise ValueError(r"Expected a closing delimiter after \right")
            return f"lr({_literal(left)} {_embedded(body)} {_literal(right)})"
        if name == "frac":
            return f"frac({_embedded(self.group(depth))}, {_embedded(self.group(depth))})"
        if name == "sqrt":
            return f"sqrt({_embedded(self.group(depth))})"
        if name in _ACCENTS:
            accent = "overline" if name == "bar" else name
            return f"{accent}({_embedded(self.argument(depth))})"
        if name in _WORD_COMMANDS:
            if depth == 8:
                raise ValueError("Inline math nesting exceeds 8 levels")
            self.expect("{")
            word = self.take()
            if not word or not re.fullmatch(r"[A-Za-z]+", word) or (name == "mathbb" and len(word) != 1):
                raise ValueError(f"Invalid letter argument for {token}")
            self.expect("}")
            value = word if name == "mathbb" else f'"{word}"'
            return f"{_WORD_COMMANDS[name]}({value})"
        if name in {"ket", "bra", "braket"}:
            arg = _embedded(self.group(depth))
            if name == "ket":
                return rf"lr(\| {arg} \⟩)"
            if name == "bra":
                return rf"lr(\⟨ {arg} \|)"
            return rf"lr(\⟨ {arg} \| {_embedded(self.group(depth))} \⟩)"
        raise ValueError(f"Unsupported inline math command: {token}")


def render_math(text, engine):
    """Validate the formula and return a typeset inline math expression."""
    translated = _Parser(text).sequence()
    return "$" + (text if engine == "latex" else translated.strip()) + "$"
