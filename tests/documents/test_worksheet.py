import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.documents import worksheet


SPEC = {
    "schema": "rl-worksheet/1", "id": "sample", "title": "Practice sheet",
    "items": [{"id": "q1", "prompt": "Solve $x^2 = 4$.", "points": 2,
               "space": {"kind": "grid", "height_mm": 60}}],
    "rubric": [{"item": "q1", "criteria": [
        {"id": "c1", "description": "Private marking instructions", "points": 2}]}],
}

EXAM_SPECS = [
    {**SPEC, "id": "quantum", "title": "Quantum computing",
     "items": [{**SPEC["items"][0], "prompt":
                r"Is $(|00\rangle+|11\rangle)/\sqrt{2}$ separable? Find the Schmidt rank. "
                r"Express it using $\ket{\psi}$, $\bra{0}$ and $\braket{0}{1}$."}]},
    {**SPEC, "id": "statistics", "title": "Statistics",
     "items": [{**SPEC["items"][0], "prompt":
                r"Find the MLE of $\theta$ for $f(x)=\theta x^{\theta-1}$ on $(0,1)$. "
                r"Find $\mathbb{E}[\hat\theta]$ and simplify $\sum_{i=1}^{n}\operatorname{ln}{x_i}$."}]},
]
MATH_COMMANDS = (
    r"$\Alpha \Omega \omicron \psi \frac{a}{b} \sqrt{2} \hat{\theta} \bar{x} \tilde{x} \vec{x}"
    r" \mathbb{E}\mathbb{a}[\mathrm{MLE}] \left(\operatorname{Var}(X)\right)"
    r" \left\{x \in \mathbb{R}\right\} \left[0,1\right) \langle x|"
    r" \otimes \oplus x^\dagger \cdot \times \pm \le \ge \ne \approx \sim \to \infty"
    r" \sum_{i=1}^{n} \prod_{i=1}^{n} \int \partial \nabla \ldots \cdots$"
)


class WorksheetTests(unittest.TestCase):
    def test_exam_worksheets_render_deterministically(self):
        for spec in EXAM_SPECS:
            for engine in ("latex", "typst"):
                with self.subTest(spec=spec["id"], engine=engine):
                    source = worksheet.render_source(spec, engine)
                    self.assertEqual(source, worksheet.render_source(spec, engine))
                    if engine == "latex":
                        self.assertIn(spec["items"][0]["prompt"].split("$")[1], source)

    def _compile_exams(self, engine):
        with tempfile.TemporaryDirectory() as directory:
            command_items = [{**SPEC["items"][0], "prompt": MATH_COMMANDS}]
            try:
                worksheet.compile({**SPEC, "items": command_items}, directory, engine=engine)
            except worksheet.ToolUnavailable as error:
                self.skipTest(str(error))
            for spec in EXAM_SPECS:
                with self.subTest(spec=spec["id"], engine=engine):
                    result = worksheet.compile(spec, directory, engine=engine)
                    self.assertEqual(result["engine"], engine)
                    self.assertEqual(result["pages"], 1)
                    self.assertTrue(Path(result["pdf"]).read_bytes().startswith(b"%PDF-"))

    def test_exam_worksheets_compile_in_lualatex(self):
        self._compile_exams("latex")

    def test_exam_worksheets_compile_in_typst(self):
        self._compile_exams("typst")

    def test_auto_falls_back_when_typst_cannot_typeset_the_worksheet(self):
        lualatex = shutil.which("lualatex")
        if not lualatex:
            self.skipTest("LuaLaTeX is unavailable")
        typst = SimpleNamespace(compile=Mock(side_effect=RuntimeError("Unsupported Typst version")))
        engines = [("typst", None, typst), ("latex", lualatex, None)]
        with tempfile.TemporaryDirectory() as directory, patch.object(worksheet, "_engines", side_effect=engines):
            result = worksheet.compile(EXAM_SPECS[0], directory, engine="auto")
        self.assertEqual((result["engine"], result["pages"]), ("latex", 1))

    def test_source_is_stable_and_rubric_is_private(self):
        for engine in ("latex", "typst"):
            source = worksheet.render_source(SPEC, engine)
            self.assertEqual(source, worksheet.render_source(SPEC, engine))
            self.assertIn("q1", source)
            self.assertNotIn("Private marking instructions", source)

    def test_prompt_injection_is_rejected(self):
        for engine in ("latex", "typst"):
            for prompt in ("#read(\"file\")", r"\write18{cmd}", r"$\input{a}$",
                           r"$\catcode$", r"$read(a)$", "^^5cinput", r"$\def\x{1}$",
                           r"$\csname input\endcsname$", r"$\operatorname{read(file)}$",
                           r"$\mathbb{AB}$", r"$\frac{x}{#1}$", r"$x%y$", r"$x&y$",
                           r"$\sqrt{x$", r"$x^2^3$", r"$\left(x$", r"$theta$",
                           "$" + "{" * 9 + "x" + "}" * 9 + "$"):
                with self.subTest(engine=engine, prompt=prompt), self.assertRaises(ValueError):
                    worksheet.render_source({**SPEC, "items": [{**SPEC["items"][0],
                                                              "prompt": prompt}]}, engine)

    def test_compile(self):
        with tempfile.TemporaryDirectory() as directory:
            try:
                result = worksheet.compile(SPEC, directory)
            except worksheet.ToolUnavailable as error:
                self.skipTest(str(error))
            self.assertEqual(result["pages"], 1)
            self.assertEqual(result["regions"], [{"item": "q1", "page": 1}])
            self.assertTrue(Path(result["pdf"]).read_bytes().startswith(b"%PDF-"))

    def test_regions_cover_answer_space_on_following_page(self):
        first = SPEC["items"][0]
        second = {**first, "id": "q2", "space": {"kind": "lined", "height_mm": 230},
                  "figure": {"kind": "polyline", "points": [[0, 0], [20, 15], [40, 10]]}}
        spec = {**SPEC, "items": [first, second]}
        with tempfile.TemporaryDirectory() as directory:
            try:
                result = worksheet.compile(spec, directory)
            except worksheet.ToolUnavailable as error:
                self.skipTest(str(error))
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["regions"], [{"item": "q1", "page": 1},
                                             {"item": "q2", "page": 1},
                                             {"item": "q2", "page": 2}])
