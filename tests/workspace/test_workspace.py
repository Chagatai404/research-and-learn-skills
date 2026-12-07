import argparse
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.contracts import CONTRACT_VERSION, GENERATED_ROOT
from runtime.workspace import cli, commands, config, provision, render, vault

try:
    import yaml
except ImportError:
    yaml = None


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.vault = base / "vault"
        self.config = self.vault / ".custom"
        self.config.mkdir(parents=True)
        self.state = base / "desktop-state"
        self.generated = self.vault / GENERATED_ROOT
        self.home = self.generated / "Home.md"
        self.user_note = self.vault / "My prerequisite.md"
        self.user_note.write_bytes(b"# My prerequisite\n")
        self.config_files = {
            "app.json": b'{ "theme": "system" }\n',
            "core-plugins.json": b'{"random-note":true,"publish":false,"sync":true}\n',
            "community-plugins.json": b'["unrelated-plugin","remotely-save"]\n',
            "graph.json": b'{"colorGroups":[{"query":"tag:#personal","color":{"a":1,"rgb":11}}],'
                          b'"search":"original","collapse-filter":true}\n',
            "types.json": b'{"types":{"custom":"number","rl_priority":"text"},"other":1}\n',
            "bookmarks.json": b'{"items":[{"type":"file","path":"My prerequisite.md","ctime":100}],"other":2}\n',
            "workspace.json": b'{"a":"personal workspace"}\n',
        }
        for name, content in self.config_files.items():
            (self.config / name).write_bytes(content)
        plugin = self.config / "plugins" / "unrelated-plugin"
        plugin.mkdir(parents=True)
        (plugin / "data.json").write_bytes(b'{"custom":"untouched"}\r\n')
        self.detector = self.enterContext(patch("runtime.workspace.config.app_running", return_value=False))

    def read_json(self, path):
        return json.loads(path.read_bytes())

    def setup_workspace(self, **options):
        return provision.setup(self.vault, self.state, apply=True, **options)

    def model(self):
        return {"contract": CONTRACT_VERSION, "graph_revision": 2, "generated_at": "2026-12-05T18:30:00Z",
                "goals": [{"id": "goal", "kind": "goal", "title": "Test goal", "state": "active",
                           "requires": ["cap"], "graph_visible": True}],
                "nodes": [
                    {"id": "cap", "kind": "capability", "title": "New capability", "frontier": True,
                     "graph_visible": True, "priority": 0.5, "requires": ["existing"], "goal": ["goal"]},
                    {"id": "existing", "kind": "concept", "title": "My prerequisite",
                     "path": self.user_note.name},
                    {"id": "hidden", "kind": "concept", "title": "Unnavigable"},
                ],
                "sessions": [{"id": "first", "kind": "session", "title": "First session",
                              "state": "presented", "goal": ["goal"], "links": ["missing.pdf"]}],
                "reviews": [{"id": "retrieval", "kind": "review", "title": "Try retrieval",
                             "state": "due", "due": "2026-12-05", "requires": ["cap"]}],
                "routes": [{"goal": "goal", "layers": [["existing"], ["cap"]],
                            "edges": [["existing", "cap", "prerequisite for"]],
                            "alternatives": [{"group": "direct", "selected": True, "members": ["existing"]}]}],
                "continue": {"title": "Resume session", "link": "first", "reason": "Pending answer"}}

    def project(self, model=None):
        return render.render(model or self.model(), vault=self.vault, state_dir=self.state, apply=True)

    def install_legacy_bases(self, *, interrupted=False):
        install = self.setup_workspace()
        journal = self.state / "receipts" / (install["receipt_id"] + ".json")
        legacy = self.read_json(journal)
        old_hashes = {
            "Goals": "d2672550d6d4e41dce08b8e0d18f4893740afea5486a56079898eaac9a4a747e",
            "Sessions": "05bc7a83db1f3865188f3a55605f98174ecf02f5271cc20379b7ad7582ead0fc",
            "Research": "9ab8640cc05dd3b6bf778cdd6b117f5d0411966aa08be8bab9e60709e53b613e",
        }
        for entry in legacy["changes"]:
            path = self.vault / entry["path"]
            if path.suffix == ".base" and path.stem in old_hashes:
                self.assertIsNone(entry["before"])
                entry["after"] = old_hashes[path.stem]
                if interrupted:
                    del entry["written"]
                fixture = Path(__file__).parent / "fixtures" / path.name
                path.write_bytes(fixture.read_text(encoding="utf-8").encode())
        journal.write_bytes(vault.json_bytes(legacy))
        return install["receipt_id"]

    def test_repair_updates_native_legacy_filters_then_project_is_stable(self):
        self.install_legacy_bases(interrupted=True)
        repaired = provision.repair(self.vault, self.state, apply=True)
        self.assertEqual([], repaired["conflicts"])
        self.assertEqual({"Sessions.base", "Research.base"},
                         {Path(entry["path"]).name for entry in repaired["changes"]})
        for entry in repaired["changes"]:
            self.assertIn(b'"historical"', (self.vault / entry["path"]).read_bytes())
        project = self.project()
        self.assertEqual([], project["conflicts"])
        self.assertFalse(any(entry["path"].endswith(".base") for entry in project["changes"]))

    def test_native_install_rollback_preserves_edited_base(self):
        receipt = self.install_legacy_bases()
        views = self.generated / "Views"
        edited = views / "Research.base"
        custom = edited.read_bytes().replace(b"name: Outcomes", b"name: My outcomes")
        edited.write_bytes(custom)
        preview = provision.repair(self.vault, self.state)
        self.assertEqual([edited.name], [Path(c["path"]).name for c in preview["conflicts"]])
        result = provision.rollback(receipt, self.vault, self.state, apply=True)
        self.assertEqual([edited.name], [Path(c["path"]).name for c in result["conflicts"]])
        self.assertEqual(custom, edited.read_bytes())
        self.assertFalse((views / "Goals.base").exists())
        self.assertFalse((views / "Sessions.base").exists())

    def test_setup_twice_preserves_other_settings(self):
        receipt = self.setup_workspace()
        self.assertTrue(receipt["changes"])
        self.assertEqual([], self.setup_workspace()["changes"])
        self.assertEqual(1, len(list((self.state / "receipts").glob("*.json"))))
        self.assertEqual(b"# My prerequisite\n", self.user_note.read_bytes())
        for name in ("app.json", "community-plugins.json", "workspace.json"):
            self.assertEqual(self.config_files[name], (self.config / name).read_bytes())
        self.assertEqual(b'{"custom":"untouched"}\r\n',
                         (self.config / "plugins/unrelated-plugin/data.json").read_bytes())
        core = self.read_json(self.config / "core-plugins.json")
        self.assertTrue(core["random-note"])
        self.assertFalse(core["publish"])
        self.assertTrue(all(core[plugin] for plugin in config.REQUIRED_PLUGINS))
        props = self.read_json(self.config / "types.json")
        self.assertEqual("text", props["types"]["rl_priority"])
        self.assertEqual("number", props["types"]["custom"])
        self.assertTrue(any("collision" in item for item in receipt["diagnostics"]))
        bookmarks = self.read_json(self.config / "bookmarks.json")
        self.assertEqual([self.user_note.name, render.HOME], [item["path"] for item in bookmarks["items"]])
        self.assertEqual(2, bookmarks["other"])
        graph = self.read_json(self.config / "graph.json")
        self.assertEqual("original", graph["search"])
        self.assertTrue(graph["collapse-filter"])
        self.assertEqual(["tag:#personal", *(query for query, _ in config.COLORS)],
                         [item["query"] for item in graph["colorGroups"]])
        self.assertEqual([rgb for _, rgb in config.COLORS],
                         [item["color"]["rgb"] for item in graph["colorGroups"][1:]])
        self.assertIn("Set up your first goal", self.home.read_text(encoding="utf-8"))

    def test_graph_filter_explicitly_excludes_sessions(self):
        self.setup_workspace(graph_filter=True)
        graph = self.read_json(self.config / "graph.json")
        self.assertIn(f'path:"{GENERATED_ROOT}/"', graph["search"])
        self.assertIn(f'-path:"{GENERATED_ROOT}/Learning/Sessions/"', graph["search"])
        self.assertTrue(graph["hideUnresolved"])
        self.assertEqual([], self.setup_workspace(graph_filter=True)["changes"])

    def test_dry_run_never_creates_state_or_changes_vault(self):
        proposed = provision.setup(self.vault, self.state, apply=False)
        self.assertTrue(proposed["changes"])
        self.assertFalse(self.state.exists())
        self.assertFalse(self.generated.exists())
        for name, content in self.config_files.items():
            self.assertEqual(content, (self.config / name).read_bytes())

    def test_legacy_list_and_nested_bookmark(self):
        (self.config / "core-plugins.json").write_bytes(b'["sync","random-note"]\n')
        bookmarks = b'{"items":[{"type":"group","items":[{"type":"file","path":"Research and Learn/Home.md"}]}]}'
        (self.config / "bookmarks.json").write_bytes(bookmarks)
        receipt = self.setup_workspace()
        self.assertEqual(["sync", "random-note", *config.REQUIRED_PLUGINS],
                         self.read_json(self.config / "core-plugins.json"))
        self.assertEqual(bookmarks, (self.config / "bookmarks.json").read_bytes())
        change = next(item for item in receipt["changes"] if item["path"].endswith("core-plugins.json"))
        self.assertEqual(set(config.REQUIRED_PLUGINS), change["keys"].keys())

    def test_rollback_preserves_intervening_user_edits(self):
        receipt = self.setup_workspace()
        edit = self.home.read_bytes() + b"\nUser text"
        self.home.write_bytes(edit)
        core = self.config / "core-plugins.json"
        changed = self.read_json(core)
        changed["bases"] = False
        core.write_bytes(vault.json_bytes(changed))
        result = provision.rollback(receipt["receipt_id"], self.vault, self.state, apply=True)
        self.assertEqual({render.HOME, ".custom/core-plugins.json"}, {c["path"] for c in result["conflicts"]})
        self.assertEqual(edit, self.home.read_bytes())
        self.assertEqual(changed, self.read_json(core))
        self.assertFalse((self.generated / "Help.md").exists())
        self.assertEqual(self.config_files["graph.json"], (self.config / "graph.json").read_bytes())

    def test_config_rollback_preserves_sync_graph_and_nested_property_edits(self):
        receipt = self.setup_workspace(graph_filter=True)
        updates = {"core-plugins.json": {"sync": True}, "graph.json": {"zoom": 0.75}}
        expected = {}
        for name in (*updates, "types.json"):
            path = self.config / name
            value = self.read_json(path)
            original = json.loads(self.config_files[name])
            if name == "types.json":
                value["types"]["my-field"] = original["types"]["my-field"] = "text"
            else:
                value.update(updates[name])
                original.update(updates[name])
            path.write_bytes(json.dumps(value, separators=(",", ":")).encode())
            expected[name] = original
        self.detector.return_value = True
        preview = provision.rollback(receipt["receipt_id"], self.vault, self.state)
        self.assertTrue(any("Obsidian is running" in message for message in preview["diagnostics"]))
        self.detector.return_value = False
        self.assertEqual([], preview["conflicts"])
        self.assertTrue(self.read_json(self.config / "core-plugins.json")["bases"])
        result = provision.rollback(receipt["receipt_id"], self.vault, self.state, apply=True)
        self.assertEqual([], result["conflicts"])
        for name, original in expected.items():
            self.assertEqual(original, self.read_json(self.config / name))

    def test_config_key_undo_refuses_ambiguous_or_unverified_values(self):
        keys = {"workspaces": {"before": None, "after": config._hash(True)}}
        for current, backup in (
            (b'["workspaces"]', None),
            (b'{"workspaces":false,"workspaces":true}', None),
            (b'{"workspaces":1}', None),
            (b'{"workspaces":true}', b'{"workspaces":false}'),
            (b'{"workspaces":true}', b'[]'),
        ):
            with self.subTest(current=current, backup=backup), self.assertRaises(ValueError):
                config.undo_keys("core-plugins.json", current, backup, keys)
        current = b'{"workspaces":true,"sync":true}'
        self.assertEqual({"sync": True}, json.loads(config.undo_keys("core-plugins.json", current, None, keys)))
        self.assertIsNone(config.undo_keys("core-plugins.json", b'{ "workspaces": true }', None, keys))

    def test_managed_region_edits_create_conflict(self):
        self.setup_workspace()
        before = self.home.read_bytes().replace(b"> [!tip] Continue", b"> [!tip] User change")
        self.home.write_bytes(before)
        result = self.project()
        conflict = self.home.with_name("Home.rl-conflict.md")
        self.assertEqual(before, self.home.read_bytes())
        self.assertIn("Resume session", conflict.read_text(encoding="utf-8"))
        self.assertEqual(render.HOME, result["conflicts"][0]["path"])
        self.assertIs(result["acknowledge"], False)
        self.assertEqual([], self.project()["changes"])

    def test_leftover_lock_file_does_not_block_projection(self):
        self.state.mkdir()
        legacy = self.state / ".workspace.lock"
        script = """import os, pathlib, sys
from runtime.workspace.vault import lock
path = pathlib.Path(sys.argv[1])
path.write_text(str(os.getpid()), encoding="ascii")
with lock(path):
    os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(legacy)], check=True, timeout=10)
        self.assertTrue(legacy.is_file())
        receipt = self.project()
        self.assertIs(receipt["acknowledge"], True)
        journal = self.state / "receipts" / f"{receipt['receipt_id']}.json"
        pending = self.read_json(journal)
        pending["acknowledge"] = False
        for change in pending["changes"]:
            del change["written"]
        original = vault.json_bytes(pending)
        journal.write_bytes(original)
        replay = self.project()
        self.assertIs(replay["acknowledge"], True)
        self.assertEqual([], replay["changes"])
        self.assertEqual(original, journal.read_bytes())

    def test_failed_file_write_prevents_acknowledgement_until_retry(self):
        write = vault.write

        def fail_home(path, content, expected, guard=None):
            if path == self.home:
                raise OSError("Injected write failure")
            return write(path, content, expected, guard)

        with patch.object(vault, "write", side_effect=fail_home):
            failed = self.project()
        self.assertIs(failed["acknowledge"], False)
        self.assertFalse(self.home.exists())
        self.assertTrue(any(item["path"] == render.HOME and not item["written"] for item in failed["changes"]))
        self.assertIs(self.project()["acknowledge"], True)
        self.assertTrue(self.home.is_file())

    def test_identical_projection_preserves_file_hashes_and_receipts(self):
        model = self.model()
        first = self.project(model)

        def hashes():
            return {path: vault.digest(path.read_bytes()) for root in (self.vault, self.state)
                    for path in root.rglob("*") if path.is_file()}

        original = hashes()
        second = self.project(model)
        self.assertIs(first["acknowledge"], True)
        self.assertIs(second["acknowledge"], True)
        self.assertEqual([], second["changes"])
        self.assertIsNone(second["receipt_id"])
        self.assertEqual(original, hashes())

    def test_removed_frontier_and_reviews_become_historical(self):
        model = self.model()
        self.project(model)
        frontier = self.generated / "Knowledge/Capabilities/new-capability--cap.md"
        review = self.generated / "Learning/Reviews/try-retrieval--retrieval.md"
        frontier.write_bytes(frontier.read_bytes() + b"\nLearner section\n")
        model["goals"][0]["state"] = "complete"
        model.update(nodes=[], reviews=[], routes=[], **{"continue": None})
        self.assertIs(self.project(model)["acknowledge"], True)
        for path in (frontier, review):
            note = path.read_bytes()
            self.assertIn(b'rl_state: "historical"', note)
            self.assertIn(b"rl_frontier: false", note)
            self.assertIn(b"No longer on an active route", note)
        self.assertTrue(frontier.read_bytes().endswith(b"\nLearner section\n"))
        canvas = self.read_json(self.generated / "Maps/goal.canvas")
        self.assertEqual([], canvas["edges"])
        self.assertIn("Goal closed / deferred", canvas["nodes"][0]["text"])
        self.assertEqual([], self.project(model)["changes"])

    def test_retirement_preserves_edited_notes_and_maps_as_conflicts(self):
        model = self.model()
        self.project(model)
        frontier = self.generated / "Knowledge/Capabilities/new-capability--cap.md"
        canvas = self.generated / "Maps/goal.canvas"
        edited_note = frontier.read_bytes().replace(b"# New capability", b"# Learner edit")
        edited_canvas = canvas.read_bytes() + b"\n"
        frontier.write_bytes(edited_note)
        canvas.write_bytes(edited_canvas)
        model["goals"][0]["state"] = "deferred"
        model["nodes"] = []
        result = self.project(model)
        self.assertIs(result["acknowledge"], False)
        self.assertEqual({path.relative_to(self.vault).as_posix() for path in (frontier, canvas)},
                         {item["path"] for item in result["conflicts"]})
        self.assertEqual(edited_note, frontier.read_bytes())
        self.assertEqual(edited_canvas, canvas.read_bytes())
        self.assertIn("Goal closed / deferred",
                      canvas.with_name("goal.canvas.rl-conflict.md").read_text(encoding="utf-8"))
        self.assertIs(self.project(model)["acknowledge"], False)

    def test_canvas_labels_alternatives_and_draws_only_supplied_edges(self):
        model = self.model()
        model["goals"][0]["requires"] = ["cap", "existing"]
        model["routes"][0]["alternatives"] = [
            {"target": "goal", "group": "direct", "members": ["cap"], "selected": True},
            {"target": "goal", "group": "indirect", "members": ["existing"], "selected": False},
        ]
        model["routes"][0]["edges"].append(["cap", "goal", "selected prerequisite"])
        self.project(model)
        canvas = self.read_json(self.generated / "Maps/goal.canvas")
        details = next(node["text"] for node in canvas["nodes"] if node["type"] == "text")
        self.assertIn("Selected route: direct for Test goal", details)
        self.assertIn("Alternative not selected: indirect for Test goal", details)
        self.assertEqual({"prerequisite for", "selected prerequisite"}, {edge["label"] for edge in canvas["edges"]})
        self.assertEqual(2, len(canvas["edges"]))

    def test_unmanaged_bytes_and_renamed_note_are_preserved(self):
        self.project()
        before = self.home.read_bytes()
        self.home.write_bytes(before.replace(b"\n# rl:properties", b"\ncustom: mine\n# rl:properties")
                              + b"\r\nMy notes stay here.\n")
        source = self.generated / "Goals/test-goal--goal.md"
        renamed = source.with_name("Renamed goal.md")
        source.rename(renamed)
        model = self.model()
        model["graph_revision"] = 3
        model["goals"][0]["title"] = "Better title"
        self.assertEqual([], self.project(model)["conflicts"])
        after = self.home.read_bytes()
        self.assertIn(b"custom: mine\n", after)
        self.assertTrue(after.endswith(b"\r\nMy notes stay here.\n"))
        self.assertIn(b"Goals/Renamed goal.md|Better title", after)
        self.assertFalse(source.exists())

    def test_setup_after_projection_is_noop(self):
        self.setup_workspace()
        self.project()
        self.assertEqual([], self.setup_workspace()["changes"])
        self.assertIn(b"Resume session", self.home.read_bytes())

    @unittest.skipIf(yaml is None, "PyYAML is optional and not installed")
    def test_bases_parse_with_native_view_keys_and_flat_properties(self):
        self.project()
        files = list((self.generated / "Views").glob("*.base"))
        self.assertEqual(6, len(files))
        for path in files:
            with self.subTest(path=path.name):
                base = yaml.safe_load(path.read_bytes())
                self.assertIn(f'file.inFolder("{GENERATED_ROOT}")', base["filters"]["and"])
                for view in base["views"]:
                    self.assertEqual("table", view["type"])
                    self.assertEqual("file.name", view["order"][0])
                    self.assertIn(view["sort"][0]["property"], view["order"])
                    self.assertIn(view["sort"][0]["direction"], {"ASC", "DESC"})
        frontier = yaml.safe_load((self.generated / "Views/Frontier.base").read_bytes())["views"][0]
        self.assertEqual({"property": "rl_priority", "direction": "DESC"}, frontier["sort"][0])
        note = next((self.generated / "Knowledge/Capabilities").glob("*.md"))
        props = yaml.safe_load(note.read_text(encoding="utf-8").split("---")[1])
        self.assertTrue(props["rl_managed"])
        self.assertEqual(0.5, props["rl_priority"])
        self.assertTrue(all(key.startswith("rl_") for key in props))

    def test_canvas_and_wiki_links_resolve(self):
        self.project()
        path = self.generated / "Maps/goal.canvas"
        original = path.read_bytes()
        canvas = self.read_json(path)
        ids = {node["id"]: node for node in canvas["nodes"]}
        self.assertEqual(len(ids), len(canvas["nodes"]))
        self.assertTrue(any(node.get("file") == self.user_note.name for node in ids.values()))
        for node in ids.values():
            if node["type"] == "file":
                self.assertTrue((self.vault / node["file"]).is_file())
        for edge in canvas["edges"]:
            self.assertLess(ids[edge["fromNode"]]["x"], ids[edge["toNode"]]["x"])
        for file in self.generated.rglob("*"):
            if file.suffix in {".md", ".canvas"}:
                for target in re.findall(r"\[\[([^|\]#]+)", file.read_text(encoding="utf-8")):
                    self.assertTrue((self.vault / target).is_file(), (file, target))
        self.assertFalse((self.generated / "Knowledge/Concepts").exists())
        self.assertEqual(1, self.home.read_bytes().count(b"> [!tip] Continue"))
        self.assertEqual(1, self.home.read_bytes().count(b"https://ilimni.io"))
        self.assertEqual([], self.project()["changes"])
        self.assertEqual(original, path.read_bytes())

    def test_canvas_node_cap(self):
        model = self.model()
        model["routes"][0]["layers"][0].extend(f"route-step-{i}" for i in range(80))
        self.project(model)
        canvas = self.read_json(self.generated / "Maps/goal.canvas")
        self.assertEqual(60, len(canvas["nodes"]))
        self.assertTrue(any(node.get("file", "").endswith("test-goal--goal.md") for node in canvas["nodes"]))

    def test_repair_limits_writes_to_derived_views(self):
        self.project()
        path = self.generated / "Maps/goal.canvas"
        original = path.read_bytes()
        path.unlink()
        session = self.generated / "Learning/Sessions/first/Session.md"
        session.unlink()
        result = provision.repair(self.vault, self.state, apply=True)
        self.assertEqual({path, self.home}, {self.vault / item["path"] for item in result["changes"]})
        self.assertEqual(original, path.read_bytes())
        self.assertFalse(session.exists())
        repaired = self.home.read_text(encoding="utf-8")
        self.assertNotIn("Learning/Sessions/first/Session.md", repaired)

    def test_refuses_configuration_while_running(self):
        self.detector.return_value = True
        result = self.setup_workspace()
        self.assertTrue(self.home.is_file())
        self.assertTrue(any("Obsidian is running" in item for item in result["diagnostics"]))
        self.assertFalse(any(item["config"] for item in result["changes"]))
        configure = provision.configure_obsidian(self.vault, self.state, apply=True)
        self.assertEqual([], configure["changes"])
        self.assertTrue(configure["conflicts"])
        for name, content in self.config_files.items():
            self.assertEqual(content, (self.config / name).read_bytes())

    def test_doctor_and_command_dispatch(self):
        plugin = self.config / "plugins" / "finenotes"
        plugin.mkdir()
        (plugin / "manifest.json").write_text('{"id":"finenotes","version":"3.0.0"}', encoding="utf-8")
        parser = argparse.ArgumentParser()
        commands.add_commands(parser.add_subparsers(dest="cmd"))
        flags = ["--vault", str(self.vault), "--state-dir", str(self.state)]
        report = commands.dispatch(parser.parse_args(["doctor", "--json", *flags]))
        self.assertEqual(str(self.config), report["config_folder"])
        self.assertEqual("3.0.0", report["finenotes"]["version"])
        self.assertEqual({"core": True, "community": ["remotely-save"]}, report["sync"])
        projection = self.state.parent / "projection.json"
        projection.write_bytes(vault.json_bytes(self.model()))
        commands.dispatch(parser.parse_args(["project", "--projection", str(projection), "--apply", *flags]))
        status = commands.dispatch(parser.parse_args(["status", *flags]))
        self.assertEqual(self.model()["generated_at"], status["last_projection"])

    def test_path_safety(self):
        with self.assertRaises(ValueError):
            provision.setup(self.vault, self.vault / "state", apply=True)
        with self.assertRaises(ValueError):
            provision.setup(self.vault / ".." / "vault", self.state)
        with self.assertRaises(ValueError):
            vault.generated_path(self.vault, f"{GENERATED_ROOT}/Learning/Sessions/first/Notebook.md")
        with self.assertRaises(ValueError):
            vault.generated_path(self.vault, f"{GENERATED_ROOT}/../Home.md")
        model = self.model()
        model["nodes"][1]["path"] = "../outside.md"
        self.project(model)
        self.assertFalse((self.generated / "Knowledge/Concepts").exists())

    @patch("runtime.workspace.cli.executable", return_value="obsidian-test")
    @patch("runtime.workspace.cli.subprocess.run")
    def test_cli_identity_disabled_and_allowlist(self, invoke, binary):
        invoke.return_value = subprocess.CompletedProcess([], 0, "Command line interface is not enabled", "")
        self.assertFalse(cli.run(self.vault, "version")["enabled"])
        with self.assertRaises(ValueError):
            cli.run(self.vault, "eval", code="bad")
        with self.assertRaises(ValueError):
            cli.run(self.vault, "open", path="../outside.md")
        invoke.side_effect = [
            subprocess.CompletedProcess([], 0, str(self.vault), ""),
            subprocess.CompletedProcess([], 0, "1.15.1", ""),
        ]
        self.assertEqual("1.15.1", cli.run(self.vault, "version")["output"])
        self.assertEqual(["obsidian-test", "vault=vault", "version"], invoke.call_args.args[0])
