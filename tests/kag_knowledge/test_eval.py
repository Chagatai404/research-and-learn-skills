"""benchmarks/kag/eval.py on the synthetic demo corpus: expansions file checks and per-question output."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.kag import eval as evaluation  # noqa: E402

EXAMPLE = ROOT / "benchmarks" / "kag" / "questions.example.json"


class EvalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.count = len(json.loads(EXAMPLE.read_text(encoding="utf-8")))

    def run_eval(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            evaluation.main([str(EXAMPLE), "--demo", *args])
        return json.loads(out.getvalue())

    def expansions(self, data):
        path = self.base / "expansions.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_expansions_report_and_per_question(self):
        report = self.run_eval("--per-question", "--expansions",
                               self.expansions({"expansions": {"0": ["Walsh transform rotation"]}}))
        self.assertEqual(report["expansions"], {"questions_with_texts": 1,
                                                "without_texts": list(range(1, self.count))})
        self.assertEqual(len(report["per_question"]), self.count)
        self.assertEqual(set(report["per_question"][0]["rank"]), {"lexical_ask", "retrieve", "retrieve_also"})
        self.assertIn("retrieve_also", report)

    def test_bad_expansions_files_are_refused_with_a_message(self):
        for data, message in (({"0": ["x"]}, "expansions"), ([["x"]], "expansions"),
                              ({"expansions": {str(self.count): ["x"]}}, "question positions"),
                              ({"expansions": {"0": "x"}}, "lists of strings")):
            with self.assertRaises(SystemExit) as raised:
                self.run_eval("--expansions", self.expansions(data))
            self.assertIn(message, str(raised.exception))

    def test_methods_run_in_rotating_order(self):
        calls = []
        original = evaluation.retrieve.retrieve

        def recording(*args, **kwargs):
            calls.append("retrieve_also" if kwargs.get("also") is not None else "retrieve")
            return original(*args, **kwargs)
        evaluation.retrieve.retrieve = recording
        self.addCleanup(setattr, evaluation.retrieve, "retrieve", original)
        self.run_eval("--expansions", self.expansions({"expansions": {}}))
        # Three methods (lexical_ask first): question 2 runs retrieve_also before retrieve.
        self.assertEqual(calls, ["retrieve", "retrieve_also"] * 2 + ["retrieve_also", "retrieve"])


if __name__ == "__main__":
    unittest.main()
