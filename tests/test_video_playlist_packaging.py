"""Regression check for plugin and standalone video-playlist packaging."""
import importlib.util
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_plugin", ROOT / "scripts/build_plugin.py")
build_plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_plugin)


class VideoPlaylistPackagingTests(unittest.TestCase):
    def test_inventory_and_both_archives(self):
        self.assertIn("video-playlist", build_plugin.SKILLS)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("skills", "references", "local", "docs", "scripts", "runtime", "templates",
                         ".codex-plugin", ".claude-plugin"):
                shutil.copytree(ROOT / name, root / name)
            shutil.copy2(ROOT / "LICENSE", root / "LICENSE")
            with patch.object(build_plugin, "ROOT", root):
                build_plugin.build()
            with zipfile.ZipFile(root / "dist/research-and-learn-plugin.zip") as z:
                self.assertIn("plugin/skills/video-playlist/SKILL.md", z.namelist())
                self.assertIn("plugin/references/video-playlist.md", z.namelist())
                schema = json.loads(z.read("plugin/references/video-playlist.schema.json"))
                self.assertEqual(schema["properties"]["schema_version"]["const"], "1.0")
            with zipfile.ZipFile(root / "dist/research-and-learn-skills.zip") as z:
                entry = z.read("research-and-learn-video-playlist/SKILL.md").decode()
                self.assertIn("name: research-and-learn-video-playlist", entry)
                guide = z.read("research-and-learn-support/skills/video-playlist/GUIDE.md").decode()
                self.assertIn("../../references/video-playlist.md", guide)
                self.assertIn("../learn/GUIDE.md", guide)
                self.assertIn("research-and-learn-support/references/video-playlist.schema.json", z.namelist())


if __name__ == "__main__":
    unittest.main()
