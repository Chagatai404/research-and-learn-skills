"""Both distributions ship the runtime, run the loop from the installed layout, and keep binary
assets byte-identical while normalising text line endings."""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("build_plugin_pkg", ROOT / "scripts/build_plugin.py")
build_plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_plugin)
BINARY = b"\x89PNG\r\n\x1a\n\x00\r\nbinary\r\n"


class RuntimePackagingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name) / "src"
        for name in ("skills", "references", "local", "docs", "scripts", "runtime", "templates",
                     ".codex-plugin", ".claude-plugin"):
            shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(ROOT / "LICENSE", root / "LICENSE")
        (root / "templates" / "worksheet" / "probe.png").write_bytes(BINARY)
        (root / "runtime" / "crlf_probe.md").write_bytes(b"line\r\n")
        with patch.object(build_plugin, "ROOT", root):
            build_plugin.build()
        cls.dist = root / "dist"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_binary_exact_and_text_normalised(self):
        with zipfile.ZipFile(self.dist / "research-and-learn-plugin.zip") as z:
            self.assertEqual(z.read("plugin/templates/worksheet/probe.png"), BINARY)
            self.assertEqual(z.read("plugin/runtime/crlf_probe.md"), b"line\n")
            names = z.namelist()
        self.assertFalse([n for n in names if "__pycache__" in n or n.endswith((".sqlite3", ".pyc"))])
        for required in ("plugin/scripts/workspace.py", "plugin/runtime/contracts.py",
                         "plugin/runtime/frontier/planner.py", "plugin/runtime/documents/finenotes.py",
                         "plugin/references/frontier/policy-v1.json", "plugin/templates/worksheet/sheet.tex"):
            self.assertIn(required, names)

    def run_installed(self, zip_name, scripts_dir):
        with tempfile.TemporaryDirectory() as install:
            with zipfile.ZipFile(self.dist / zip_name) as z:
                z.extractall(install)
            cli = Path(install) / scripts_dir / "workspace.py"
            db = Path(install) / "profile.sqlite3"

            def call(*args):
                proc = subprocess.run([sys.executable, "-I", str(cli), "--db", str(db), "--today", "2026-12-05",
                                       *args], capture_output=True, text=True, encoding="utf-8", cwd=install)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)

            call("admit", "capability", "bayes", "Apply Bayes' theorem", "--source", "STAT250 wk2",
                 "--purpose", "goal_routing")
            call("goal", "add", "g", "Bayes", "--target", "bayes")
            self.assertEqual(call("next", "g")["status"], "actions")

    def test_plugin_layout_runs_the_loop(self):
        self.run_installed("research-and-learn-plugin.zip", "plugin/scripts")

    def test_standalone_layout_runs_the_loop(self):
        self.run_installed("research-and-learn-skills.zip", "research-and-learn-support/scripts")


if __name__ == "__main__":
    unittest.main()
