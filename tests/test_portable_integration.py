"""Portable registry, archive and envelope regression tests."""
import copy
import importlib.util
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
REF = ROOT / "references/integration"

def load(path):
    return json.loads(path.read_text(encoding="utf-8"))

def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

build = module("build_plugin")
validator = module("validate_skill_result")
HAS_JSONSCHEMA = importlib.util.find_spec("jsonschema") is not None


class IntegrationTests(unittest.TestCase):
    def test_inventory_registry_and_archives(self):
        manifest = load(REF / "manifest.json")
        skills = {s["id"] for s in manifest["skills"]}
        self.assertEqual(skills, build.SKILLS)
        self.assertEqual(len(skills), 17)
        self.assertEqual(len(manifest["skills"]), len(skills))
        for skill in manifest["skills"]:
            text = (ROOT / skill["entrypoint"]).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\nname: " + skill["id"] + "\n"))
            self.assertLessEqual(set(skill["handoffs"]), skills)
            for schema, kind in (("input.schema.json", "input"), ("output.schema.json", "output")):
                self.assertIn(kind + "_" + skill["id"], load(REF / schema)["$defs"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("skills", "references", "local", "docs", "scripts", "runtime", "templates", ".codex-plugin", ".claude-plugin"):
                shutil.copytree(ROOT / name, root / name)
            shutil.copy2(ROOT / "LICENSE", root / "LICENSE")
            with patch.object(build, "ROOT", root):
                build.build()
            with zipfile.ZipFile(root / "dist/research-and-learn-plugin.zip") as z:
                for name in skills:
                    self.assertIn(f"plugin/skills/{name}/SKILL.md", z.namelist())
                self.assertIn("plugin/references/integration/manifest.json", z.namelist())
                self.assertIn("plugin/scripts/validate_skill_result.py", z.namelist())
            with zipfile.ZipFile(root / "dist/research-and-learn-skills.zip") as z:
                for name in skills:
                    self.assertIn(f"research-and-learn-{name}/SKILL.md", z.namelist())
                self.assertIn("research-and-learn-support/references/integration/output.schema.json", z.namelist())

    @unittest.skipUnless(HAS_JSONSCHEMA, "optional jsonschema not installed")
    def test_fixture_and_rejections(self):
        from jsonschema import ValidationError
        req = load(REF / "fixtures/concept-map.input.json")
        out = load(REF / "fixtures/concept-map.output.json")
        self.assertTrue(validator.validate(req, out))
        bad = copy.deepcopy(out)
        bad["execution_id"] = "different"
        with self.assertRaises(ValueError):
            validator.validate(req, bad)
        bad = copy.deepcopy(out)
        bad["graph_proposals"]["edges"].append(
            dict(bad["graph_proposals"]["edges"][0], **{"from": "tensor", "to": "composite"}))
        with self.assertRaises(ValueError):
            validator.validate(req, bad)
        bad = copy.deepcopy(out)
        bad["graph_proposals"]["nodes"][0]["human_approved"] = True
        with self.assertRaises(ValidationError):
            validator.validate(req, bad)
        bad = copy.deepcopy(out)
        bad["graph_proposals"]["edges"][0]["to"] = "missing"
        with self.assertRaises(ValueError):
            validator.validate(req, bad)


if __name__ == "__main__":
    unittest.main()
