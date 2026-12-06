import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.documents import _paths
from runtime.kag import store
from runtime.workspace import vault
from scripts.workspace import _read_json


class RootPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.real = self.base / "Real workspace parent"
        self.root = self.real / "vault"
        self.root.mkdir(parents=True)

    def link(self, path, target):
        try:
            path.symlink_to(target, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                                    capture_output=True, timeout=10)
            if result.returncode:
                self.skipTest("Cannot create a directory symlink or junction on this Windows volume")

    def test_linked_parent_is_canonicalized_for_chosen_roots(self):
        parent = self.base / "aliased-parent"
        self.link(parent, self.real)
        selected = parent / self.root.name
        self.assertEqual(_paths.root_dir(selected), self.root)
        self.assertEqual(vault.vault_root(selected), self.root)
        self.assertEqual(vault.state_root(selected, parent / "state"), self.real / "state")
        (self.root / "note.md").write_text("portable source", encoding="utf-8")
        db = self.base / "kag.sqlite3"
        self.assertEqual(store.add_source(db, selected, "project", "fixture")["root"], str(self.root))
        self.assertEqual(store.ingest(db)["new"], 1)

    def test_linked_root_is_refused(self):
        link = self.base / "aliased-root"
        self.link(link, self.root)
        for action in (_paths.root_dir, vault.vault_root,
                       lambda path: vault.state_root(self.root, path),
                       lambda path: store.add_source(self.base / "kag.sqlite3", path, "project", "fixture")):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Linked path"):
                action(link)

    def test_link_below_root_is_refused(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "note.md").write_text("outside source", encoding="utf-8")
        self.link(self.root / "escape", outside)
        for within in (_paths.within, vault.within):
            with self.subTest(within=within), self.assertRaisesRegex(ValueError, "Linked path"):
                within(self.root, "escape/note.md")
        db = self.base / "kag.sqlite3"
        store.add_source(db, self.root, "project", "fixture")
        self.assertEqual(store.ingest(db)["new"], 0)

    def test_containment_through_linked_parent(self):
        parent = self.base / "aliased-parent"
        self.link(parent, self.real)
        selected = parent / self.root.name
        with self.assertRaisesRegex(ValueError, "outside the vault"):
            vault.state_root(self.root, selected / "private")
        with self.assertRaisesRegex(ValueError, "outside registered source roots"):
            store.add_source(selected / "private" / "kag.sqlite3", self.root, "project", "fixture")
        self.assertFalse((self.root / "private").exists())

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 names require a Windows filesystem")
    def test_windows_short_name_and_case_containment(self):
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        count = ctypes.windll.kernel32.GetShortPathNameW(str(self.real), buffer, len(buffer))
        if not count or Path(buffer.value) == self.real:
            self.skipTest("Windows temporary volume did not provide an 8.3 alias")
        alias = Path(buffer.value)
        short_vault = alias / self.root.name.upper()
        self.assertEqual(_paths.root_dir(short_vault), self.root)
        self.assertEqual(vault.vault_root(short_vault), self.root)
        self.assertEqual(_paths.within(short_vault, "note.md"), self.root / "note.md")
        with self.assertRaisesRegex(ValueError, "outside the vault"):
            vault.state_root(short_vault, self.root / "private")
        with self.assertRaisesRegex(ValueError, "outside the vault"):
            vault.state_root(self.root, short_vault / "private")

    def test_inline_json_parses_without_filename_probe(self):
        statement = {"response": "λ" * 512}
        with patch.object(Path, "is_file", side_effect=AssertionError("Unexpected filesystem probe")):
            self.assertEqual(_read_json(json.dumps(statement, ensure_ascii=False)), statement)
        filename = self.base / "[worksheet].json"
        filename.write_text(json.dumps(statement), encoding="utf-8")
        self.assertEqual(_read_json(str(filename)), statement)
