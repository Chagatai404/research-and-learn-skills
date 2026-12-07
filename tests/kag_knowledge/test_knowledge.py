"""Concept linking, proposals and hybrid retrieval over synthetic documents and temp databases."""
import argparse
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.kag import knowledge, knowledge_commands, retrieve, store  # noqa: E402
from runtime.knowledge import store as profile_store  # noqa: E402

HADAMARD = "The Hadamard gate puts a qubit into an equal superposition of zero and one."
WALSH = "The Walsh transform acts on many wires at once; on one wire it is a rotation of the sphere."
QUBIT = "A qubit is a two level system. Its state is a unit vector with two complex entries."
SCHRODINGER = "Evolution follows the Schrodinger equation, and measurement collapses the state."
FRANK = "Frank outranks Lee in the tournament table."
RANK = "The Schmidt rank counts nonzero coefficients. Rank one means a product state."


class KnowledgeTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.kag = self.base / "state" / "kag.sqlite3"
        self.profile = self.base / "state" / "profile.sqlite3"
        self.roots = {}

    def write(self, scope, relative, text):
        root = self.roots.setdefault(scope, self.base / f"src-{scope}")
        file = root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def register(self, scope):
        store.add_source(self.kag, self.roots[scope], "course", scope)

    def ingest(self):
        return store.ingest(self.kag)

    def admit(self, *nodes, groups=()):
        db = profile_store.open_store(self.profile, backup_dir=self.base / "backups")
        try:
            for ident, title, aliases in nodes:
                result = profile_store.admit_node(db, "concept", ident, title, "synthetic lecture",
                                                  "retrieval", aliases)
                self.assertEqual(result["status"], "admitted", result)
            for target, group, members in groups:
                profile_store.add_group(db, target, group, members, "synthetic lecture")
            db.commit()
        finally:
            db.close()

    def digest(self):
        return hashlib.sha256(self.profile.read_bytes()).hexdigest()

    def mentions(self):
        with closing(sqlite3.connect(self.kag)) as db:
            return db.execute("SELECT node, locator, alias FROM kag_mention ORDER BY 1, 2, 3").fetchall()


class LinkingTests(KnowledgeTestBase):
    def test_alias_diacritics_boundaries_and_skipped_aliases(self):
        self.write("QC", "physics.md", f"{SCHRODINGER}\n\n{HADAMARD}")
        self.write("QC", "ranks.md", f"{FRANK}\n\n{RANK}")
        self.write("QC", "frank.md", FRANK)
        self.register("QC")
        self.ingest()
        self.admit(("schro", "Schrödinger equation", ["wave dynamics"]),
                   ("had", "Hadamard gate", ["H"]),
                   ("rank", "rank", ["function"]))
        stats = knowledge.link(self.kag, self.profile)
        self.assertEqual(stats["nodes"], 3)
        found = set(self.mentions())
        self.assertIn(("schro", "physics.md", "Schrödinger equation"), found)  # case, diacritic
        self.assertIn(("had", "physics.md", "Hadamard gate"), found)
        self.assertIn(("rank", "ranks.md", "rank"), found)
        # "outranks" and "Frank" contain "rank" but not as a token: frank.md never matches.
        self.assertNotIn("frank.md", {locator for _, locator, _ in found})
        # One-letter alias "H" and the common word "function" are never linked on.
        self.assertFalse({alias for _, _, alias in found} & {"H", "function"})

    def test_linking_reads_only_chunks_that_can_contain_a_name(self):
        # A large index once took many minutes, because each document scanned the whole chunk table.
        for number in range(60):
            self.write("QC", f"other{number}.md", QUBIT)
        self.write("QC", "a.md", HADAMARD)
        self.register("QC")
        self.ingest()
        self.admit(("had", "Hadamard gate", []))
        with patch.object(knowledge, "fold_tokens", wraps=knowledge.fold_tokens) as read:
            stats = knowledge.link(self.kag, self.profile)
        self.assertEqual((stats["relinked_documents"], stats["mentions_added"]), (61, 1))
        self.assertLess(read.call_count, 10)

    def test_incremental_relinking(self):
        self.write("QC", "a.md", HADAMARD)
        self.write("QC", "b.md", QUBIT)
        self.register("QC")
        self.ingest()
        self.admit(("had", "Hadamard gate", []))
        first = knowledge.link(self.kag, self.profile)
        self.assertEqual((first["relinked_documents"], first["mentions_added"]), (2, 1))
        again = knowledge.link(self.kag, self.profile)
        self.assertEqual((again["relinked_documents"], again["mentions_added"]), (0, 0))
        # A changed document is the only one rescanned.
        self.write("QC", "b.md", QUBIT + " The Hadamard gate is also applied here.")
        self.ingest()
        changed = knowledge.link(self.kag, self.profile)
        self.assertEqual((changed["relinked_documents"], changed["mentions_added"]), (1, 1))
        # A new node rescans only that node, in every document.
        self.admit(("qb", "Qubit", []))
        added = knowledge.link(self.kag, self.profile)
        self.assertEqual((added["relinked_documents"], added["relinked_nodes"]), (2, 2))
        self.assertEqual({n for n, _, _ in self.mentions()}, {"had", "qb"})
        self.assertEqual(sum(1 for n, _, _ in self.mentions() if n == "had"), 2)
        self.assertEqual(knowledge.link(self.kag, self.profile)["relinked_documents"], 0)

    def test_profile_is_never_modified_or_migrated(self):
        self.write("QC", "a.md", HADAMARD)
        self.register("QC")
        self.ingest()
        self.admit(("had", "Hadamard gate", []))
        before = self.digest()
        knowledge.link(self.kag, self.profile)
        retrieve.retrieve(self.kag, "Hadamard gate", self.profile)
        self.assertEqual(self.digest(), before)

    def test_unmigrated_legacy_profile_is_read_without_migration(self):
        self.profile.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.profile)) as raw:
            raw.executescript("""
                CREATE TABLE capability(id TEXT PRIMARY KEY, title TEXT NOT NULL);
                CREATE TABLE alias(name TEXT PRIMARY KEY COLLATE NOCASE, cap TEXT);
                INSERT INTO capability VALUES ('had', 'Hadamard gate');""")
            raw.commit()
        before = self.digest()
        self.write("QC", "a.md", HADAMARD)
        self.register("QC")
        self.ingest()
        knowledge.link(self.kag, self.profile)
        self.assertEqual([m[0] for m in self.mentions()], ["had"])
        self.assertEqual(self.digest(), before)
        with closing(sqlite3.connect(self.profile)) as raw:
            tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(any(name.startswith("rl_") for name in tables))


class ProposalTests(KnowledgeTestBase):
    def setUp(self):
        super().setUp()
        self.write("QC", "a.md", f"{HADAMARD}\n\n{SCHRODINGER}")
        self.register("QC")
        self.ingest()

    def test_ready_and_rejected_proposals(self):
        items = [
            {"title": "Hadamard gate", "kind": "concept", "locator": "a.md", "purpose": "retrieval",
             "aliases": ["H gate"]},
            {"title": "Hadamard gate", "kind": "concept", "locator": "nowhere.md", "purpose": "retrieval",
             "aliases": []},
            {"title": "Toffoli gate", "kind": "concept", "locator": "a.md", "purpose": "retrieval",
             "aliases": ["CCNOT"]},
            {"title": "Schrodinger equation", "kind": "concept", "locator": "a.md", "purpose": "whim",
             "aliases": []},
        ]
        result = knowledge.propose(self.kag, items)
        statuses = [p["status"] for p in result["proposals"]]
        self.assertEqual(statuses, ["ready", "rejected", "rejected", "rejected"])
        ready = result["proposals"][0]["admit_node"]
        self.assertEqual((ready["kind"], ready["title"], ready["source"], ready["ident"]),
                         ("concept", "Hadamard gate", "a.md", "hadamard-gate"))
        self.assertIn("not in the index", result["proposals"][1]["reason"])
        self.assertIn("occurs on that page", result["proposals"][2]["reason"])
        # The arguments are accepted by the existing admission path; propose itself admitted nothing.
        self.assertFalse(self.profile.exists())
        db = profile_store.open_store(self.profile, backup_dir=self.base / "backups")
        try:
            self.assertEqual(profile_store.admit_node(db, **ready)["status"], "admitted")
        finally:
            db.close()

    def test_scope_limits_locator_lookup(self):
        item = [{"title": "Hadamard gate", "locator": "a.md", "purpose": "retrieval"}]
        self.assertEqual(knowledge.propose(self.kag, item, scope_id="OTHER")["rejected"], 1)
        self.assertEqual(knowledge.propose(self.kag, item, scope_id="QC")["ready"], 1)


class RetrievalTests(KnowledgeTestBase):
    def setUp(self):
        super().setUp()
        self.write("QC", "gates.md", HADAMARD)
        self.write("QC", "walsh.md", WALSH + " " + QUBIT)
        self.write("QC", "qubits.md", QUBIT + " Spin is one physical realisation.")
        self.write("QC", "copy1/dup.md", "The Hadamard gate appears in this duplicated handout.")
        self.write("QC", "copy2/dup.md", "The Hadamard gate appears in this duplicated handout.")
        self.write("OTHER", "gates.md", "The Hadamard gate belongs to another course entirely.")
        self.register("QC")
        self.register("OTHER")
        self.ingest()
        self.admit(("had", "Hadamard gate", ["Walsh transform"]), ("qb", "Qubit", []),
                   groups=[("had", "needs-qubit", ["qb"])])
        knowledge.link(self.kag, self.profile)

    def test_tiers_prerequisites_and_reasons(self):
        result = retrieve.retrieve(self.kag, "How does the Hadamard gate work?", self.profile, scope_id="QC")
        self.assertEqual(result["mode"], "knowledge")
        self.assertEqual([c["id"] for c in result["concepts"]], ["had"])
        self.assertEqual([p["id"] for p in result["prerequisites"]], ["qb"])
        tiers = {p["locator"]: p["tier"] for p in result["passages"]}
        self.assertEqual(tiers["gates.md"], "direct")
        self.assertEqual(tiers["walsh.md"], "concept")          # alias only, no question words
        self.assertEqual(tiers["qubits.md"], "prerequisite")    # via the prerequisite's own passages
        order = [p["tier"] for p in result["passages"]]
        self.assertEqual(order, sorted(order, key=retrieve.TIERS.index))
        prereq = next(p for p in result["passages"] if p["locator"] == "qubits.md")
        self.assertIn("prerequisite of 'Hadamard gate'", prereq["why"])
        for passage in result["passages"]:
            self.assertEqual(passage["transcription"], "text-layer")
            self.assertEqual(passage["scope"], {"kind": "course", "id": "QC"})
            self.assertTrue(passage["why"] and passage["locator"])

    def test_strict_scope_isolation(self):
        for scope, other in (("QC", "OTHER"), ("OTHER", "QC")):
            result = retrieve.retrieve(self.kag, "Hadamard gate", self.profile, scope_id=scope)
            self.assertTrue(result["passages"])
            self.assertEqual({p["scope"]["id"] for p in result["passages"]}, {scope})
            self.assertNotIn(other, json.dumps(result))
        unscoped = retrieve.retrieve(self.kag, "Hadamard gate", self.profile)
        self.assertEqual({p["scope"]["id"] for p in unscoped["passages"]}, {"QC", "OTHER"})

    def test_duplicate_text_removed(self):
        result = retrieve.retrieve(self.kag, "duplicated handout", self.profile, scope_id="QC")
        copies = [p for p in result["passages"] if "duplicated handout" in p["text"]]
        self.assertEqual(len(copies), 1)
        self.assertEqual(len(copies[0]["duplicate_locators"]), 1)

    def test_budget_is_respected(self):
        for index in range(6):
            self.write("QC", f"long{index}.md", f"Hadamard gate note {index}. " + "filler words " * 200)
        self.ingest()
        for budget in (300, 1000, 2500):
            result = retrieve.retrieve(self.kag, "Hadamard gate", self.profile, scope_id="QC",
                                       budget_chars=budget, limit=20)
            self.assertLessEqual(sum(len(p["text"]) for p in result["passages"]), budget)
            self.assertEqual(result["used_chars"], sum(len(p["text"]) for p in result["passages"]))
            self.assertTrue(result["passages"])
        limited = retrieve.retrieve(self.kag, "Hadamard gate", self.profile, limit=2)
        self.assertEqual(len(limited["passages"]), 2)

    def test_without_profile_degrades_to_lexical(self):
        for profile in (None, self.base / "missing.sqlite3"):
            result = retrieve.retrieve(self.kag, "Hadamard gate", profile, scope_id="QC")
            self.assertEqual((result["mode"], result["concepts"], result["prerequisites"]),
                             ("lexical", [], []))
            self.assertTrue(result["passages"])
            self.assertEqual({p["tier"] for p in result["passages"]}, {"direct"})
            self.assertNotIn("walsh.md", {p["locator"] for p in result["passages"]})

    def test_goal_target_is_marked_first(self):
        db = profile_store.open_store(self.profile, backup_dir=self.base / "backups")
        try:
            profile_store.create_goal(db, "goal-1", "Understand qubits", ["qb"])
            db.commit()
        finally:
            db.close()
        result = retrieve.retrieve(self.kag, "Hadamard gate and qubit", self.profile, goal="goal-1")
        self.assertEqual([c["id"] for c in result["concepts"]], ["qb", "had"])
        self.assertTrue(result["concepts"][0]["goal_target"])


class CommandTests(KnowledgeTestBase):
    def test_cli_surface(self):
        self.write("QC", "a.md", HADAMARD)
        self.register("QC")
        self.ingest()
        self.admit(("had", "Hadamard gate", []))
        parser = argparse.ArgumentParser()
        knowledge_commands.add_commands(parser.add_subparsers(dest="cmd", required=True))
        common = ["--kag-db", str(self.kag), "--profile", str(self.profile)]

        def run(*args):
            return knowledge_commands.dispatch(parser.parse_args(list(args)))

        self.assertEqual(run("kag-link", *common)["mentions_added"], 1)
        found = run("retrieve", "Hadamard gate", "--scope-id", "QC", "--budget", "500", *common)
        self.assertEqual(found["passages"][0]["locator"], "a.md")
        proposals = self.base / "proposals.json"
        proposals.write_text(json.dumps([{"title": "Hadamard gate", "locator": "wrong.md",
                                          "purpose": "retrieval"}]), encoding="utf-8")
        self.assertEqual(run("kag-propose", str(proposals), *common)["rejected"], 1)


if __name__ == "__main__":
    unittest.main()
