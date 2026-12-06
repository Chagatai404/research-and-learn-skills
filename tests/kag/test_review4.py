"""Release review 4 fixes for KAG: scope isolation, provenance, change detection, names, limits."""
import io
import os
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

from runtime.kag import extract, knowledge, paths, retrieve, store, transcribe  # noqa: E402
from runtime.knowledge import store as profile_store  # noqa: E402

GATE = "The Hadamard gate puts a qubit into an equal superposition of zero and one."


class Base(unittest.TestCase):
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
        return file

    def register(self, scope, kind="course"):
        return store.add_source(self.kag, self.roots[scope], kind, scope)

    def profile_write(self, nodes=(), goals=(), groups=()):
        db = profile_store.open_store(self.profile, backup_dir=self.base / "backups")
        try:
            for ident, title, aliases, scope in nodes:
                profile_store.admit_node(db, "concept", ident, title, "synthetic", "retrieval", aliases,
                                         scope=scope)
            for ident, targets, scope in goals:
                profile_store.create_goal(db, ident, ident, targets, scope=scope)
            for target, group, members in groups:
                profile_store.add_group(db, target, group, members, "synthetic")
            db.commit()
        finally:
            db.close()


class ScopeTests(Base):
    def test_scope_id_cannot_span_kinds(self):
        self.write("X", "a.md", GATE)
        self.write("Y", "b.md", GATE)
        self.register("X", "course")
        with self.assertRaisesRegex(ValueError, "already used"):
            store.add_source(self.kag, self.roots["Y"], "project", "X")
        store.add_source(self.kag, self.roots["Y"], "course", "X")  # the same kind may repeat the id

    def test_unknown_scope_is_an_error(self):
        self.write("QC", "a.md", GATE)
        self.register("QC")
        store.ingest(self.kag)
        self.profile_write(nodes=[("had", "Hadamard gate", [], "personal")])
        with self.assertRaisesRegex(ValueError, "Unknown KAG scope"):
            retrieve.retrieve(self.kag, "Hadamard gate", self.profile, scope_id="NOPE")
        with self.assertRaisesRegex(ValueError, "Unknown KAG scope"):
            store.ask(self.kag, "Hadamard", scope_id="NOPE")
        with self.assertRaisesRegex(ValueError, "Unknown KAG scope"):
            knowledge.link(self.kag, self.profile, "NOPE")
        with self.assertRaisesRegex(ValueError, "Unknown KAG scope"):
            retrieve.retrieve(self.base / "empty.sqlite3", "Hadamard gate", self.profile, scope_id="QC")

    def test_foreign_concepts_goals_and_edges_do_not_leak(self):
        self.write("QC", "a.md", GATE)
        self.write("PRJ", "b.md", "Notes on the Bessel expansion for the project.")
        self.register("QC", "course")
        self.register("PRJ", "project")
        store.ingest(self.kag)
        self.profile_write(
            nodes=[("had", "Hadamard gate", [], "personal"),
                   ("bes", "Bessel expansion", [], "PRJ"),
                   ("sec", "Secret topology", [], "OTHER")],
            goals=[("pg", ["bes"], "PRJ"), ("og", ["sec"], "OTHER")],
            groups=[("had", "needs", ["sec"])])
        knowledge.link(self.kag, self.profile)
        result = retrieve.retrieve(self.kag, "Bessel expansion and Secret topology and Hadamard gate",
                                   self.profile, scope_id="QC", goal="pg")
        self.assertEqual({c["title"] for c in result["concepts"]}, {"Hadamard gate"})
        self.assertFalse(any(c["goal_target"] for c in result["concepts"]))
        self.assertEqual(result["prerequisites"], [])
        own = retrieve.retrieve(self.kag, "Bessel expansion", self.profile, scope_id="PRJ", goal="pg")
        self.assertEqual([(c["id"], c["goal_target"]) for c in own["concepts"]], [("bes", True)])

    def test_course_goal_works_with_its_own_scope(self):
        self.write("QC", "a.md", GATE)
        self.register("QC")
        store.ingest(self.kag)
        self.profile_write(nodes=[("had", "Hadamard gate", [], "QC")], goals=[("cg", ["had"], "QC")])
        result = retrieve.retrieve(self.kag, "Hadamard gate", self.profile, scope_id="QC", goal="cg")
        self.assertEqual([(c["id"], c["goal_target"]) for c in result["concepts"]], [("had", True)])


class ProvenanceTests(Base):
    def test_retrieve_shows_transcript_provenance_like_ask(self):
        self.write("QC", "a.md", "plain note")
        self.register("QC")
        store.ingest(self.kag)
        with closing(sqlite3.connect(self.kag)) as db:
            document = db.execute("SELECT id FROM document").fetchone()[0]
            cursor = db.execute("INSERT INTO chunk(text, document, page, locator) VALUES (?,?,1,?)",
                                ("bessel expansion", document, "a.md#page=1"))
            db.execute("INSERT INTO transcript VALUES (1, 'k', 'e', '1', 'bessel expansion', 'low', 0, 0, 'now')")
            db.execute("INSERT INTO transcript_chunk VALUES (?,?,?,?)", (cursor.lastrowid, document, 1, 1))
            db.commit()
        asked = store.ask(self.kag, "bessel")["passages"][0]
        got = retrieve.retrieve(self.kag, "bessel", None)["passages"][0]
        self.assertEqual(asked["transcription"], "machine, unverified")
        self.assertEqual(got["transcription"], asked["transcription"])
        self.assertEqual(got["confidence"], "low")

    def test_plain_text_is_text_layer_with_no_confidence(self):
        self.write("QC", "a.md", GATE)
        self.register("QC")
        store.ingest(self.kag)
        got = retrieve.retrieve(self.kag, "Hadamard", None)["passages"][0]
        self.assertEqual((got["transcription"], got["confidence"]), ("text-layer", None))


class ChangeDetectionTests(Base):
    def _edit_same_size(self):
        note = self.write("QC", "n.md", "matrix topology")
        self.register("QC")
        store.ingest(self.kag)
        before = note.stat()
        note.write_text("matrix geometry", encoding="utf-8")
        os.utime(note, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_rehash_finds_same_size_edit_with_restored_mtime(self):
        self._edit_same_size()
        result = store.ingest(self.kag, rehash=True)
        self.assertEqual(result["changed"], 1)
        self.assertTrue(store.ask(self.kag, "geometry")["passages"])
        self.assertFalse(store.ask(self.kag, "topology")["passages"])

    @unittest.skipIf(os.name == "nt", "st_ctime is the creation time on Windows; use --rehash there")
    def test_ctime_detects_same_size_edit_with_restored_mtime(self):
        self._edit_same_size()
        self.assertEqual(store.ingest(self.kag)["changed"], 1)
        self.assertTrue(store.ask(self.kag, "geometry")["passages"])

    def test_old_index_without_ctime_opens_and_ingests(self):
        self.write("QC", "n.md", "matrix topology")
        self.register("QC")
        store.ingest(self.kag)
        with closing(sqlite3.connect(self.kag)) as db:
            db.execute("ALTER TABLE document DROP COLUMN ctime")
            db.commit()
        self.assertEqual(store.ingest(self.kag, dry_run=True)["unchanged"], 1)
        self.assertEqual(store.ingest(self.kag)["unchanged"], 1)
        self.assertEqual(store.ingest(self.kag)["unchanged"], 1)

    def test_links_are_invalidated_when_chunk_rows_change(self):
        note = self.write("QC", "n.md", "A measured sample was prepared.")
        self.register("QC")
        store.ingest(self.kag)
        self.profile_write(nodes=[("ms", "measured sample", [], "personal")])
        knowledge.link(self.kag, self.profile)
        self.assertEqual(len(self._mentions()), 1)
        # Same chunk text, different bytes: the document is re-stored with new chunk row IDs.
        note.write_text("A measured sample was prepared.\n\n\n", encoding="utf-8")
        self.assertEqual(store.ingest(self.kag)["changed"], 1)
        self.assertEqual(self._mentions(), [])
        stats = knowledge.link(self.kag, self.profile)
        self.assertEqual(stats["relinked_documents"], 1)
        with closing(sqlite3.connect(self.kag)) as db:
            ids = {r[0] for r in db.execute("SELECT rowid FROM chunk")}
        self.assertEqual({r[0] for r in self._mentions()}, ids)

    def test_fingerprint_binds_chunk_identity(self):
        self.assertNotEqual(knowledge._fingerprint([(1, 1, "same")]), knowledge._fingerprint([(2, 1, "same")]))

    def test_transcript_activation_invalidates_links(self):
        self.write("QC", "n.md", "A measured sample was prepared.")
        self.register("QC")
        store.ingest(self.kag)
        self.profile_write(nodes=[("ms", "measured sample", [], "personal")])
        knowledge.link(self.kag, self.profile)
        with store.connect(self.kag, write=True) as db:
            document = db.execute("SELECT id FROM document").fetchone()[0]
            db.execute("INSERT INTO page VALUES (?, 9, 0, 1)", (document,))
            transcribe._activate_page(db, document, 9, "n.md#page=9", {"blank": True, "text": "", "id": 0})
        self.assertEqual(self._mentions(), [])

    def _mentions(self):
        with closing(sqlite3.connect(self.kag)) as db:
            return db.execute("SELECT chunk, node FROM kag_mention").fetchall()


class CredentialNameTests(Base):
    def test_credential_names_and_folders_are_never_indexed(self):
        names = ["id_ed25519.txt", "id_ed25519.pub.txt", "id_ecdsa.md", "id_dsa.txt", "id_rsa.txt.md",
                 "github_ed25519.txt", ".env.txt", "credentials.txt", "private.key.txt", "server.pem.txt",
                 "keystore.jks.md", "cert.p12.txt", ".netrc.txt", ".pypirc.md", ".npmrc.txt",
                 "authorized_keys.txt", "known_hosts.txt", ".git-credentials.txt", "wallet.kdbx.txt"]
        for name in names:
            self.write("S", name, "MARKER")
        for folder in (".ssh", ".aws", ".gnupg", ".kube", ".azure"):
            self.write("S", f"{folder}/notes.md", "MARKER")
        self.write("S", "lecture.md", "ordinary lecture")
        self.write("S", "tokenization.md", "ordinary")
        self.register("S")
        store.ingest(self.kag)
        with closing(sqlite3.connect(self.kag)) as db:
            indexed = sorted(r[0] for r in db.execute("SELECT relpath FROM document"))
        self.assertEqual(indexed, ["lecture.md", "tokenization.md"])
        self.assertEqual(store.ask(self.kag, "MARKER")["passages"], [])

    def test_study_files_named_after_algorithms_are_indexed_and_skips_are_listed(self):
        study = ["lecture_dsa.md", "CS201_DSA.md", "week1_dsa.html", "hw2_rsa.tex", "chapter7_rsa.md",
                 "notes_ecdsa.md", "exam.key.md", "linear.key.ideas.md", "calculus.env.md", "sorting_dsa.txt"]
        for name in study:
            self.write("S", name, "ordinary study text")
        self.write("S", "server_rsa.txt", "MARKER")
        self.write("S", "sub/id_rsa.txt", "MARKER")
        self.register("S")
        result = store.ingest(self.kag)
        self.assertEqual(result["protected_names"], ["server_rsa.txt", "sub/id_rsa.txt"])
        with closing(sqlite3.connect(self.kag)) as db:
            indexed = {r[0] for r in db.execute("SELECT relpath FROM document")}
        self.assertEqual(indexed, set(study))

    def test_credential_folder_stays_excluded_when_included_by_name(self):
        self.write("S", ".ssh/notes.md", "MARKER")
        store.add_source(self.kag, self.base / "src-S", "course", "S", include=["**/.ssh/**"])
        store.ingest(self.kag)
        self.assertEqual(store.ask(self.kag, "MARKER")["passages"], [])

    def test_source_inside_credential_folder_is_refused(self):
        folder = self.base / ".ssh" / "notes"
        folder.mkdir(parents=True)
        with self.assertRaises(ValueError):
            paths.validate_root(folder.resolve())


class ReadSizes(io.RawIOBase):
    """Stream that records every requested read size."""

    def __init__(self, total):
        self.total, self.sent, self.requests = total, 0, []

    def readable(self):
        return True

    def read(self, size=-1):
        self.requests.append(size)
        if size is None or size < 0:
            size = self.total - self.sent
        size = min(size, self.total - self.sent)
        self.sent += size
        return b"a " * (size // 2) + b"a" * (size % 2)


class LimitTests(Base):
    def test_documented_limits_allow_a_large_textbook(self):
        self.assertGreaterEqual(extract.MAX_PAGES, 700)
        self.assertGreaterEqual(extract.INPUT_LIMITS["pdf"], 100 * 1024 * 1024)
        self.assertGreaterEqual(extract.MAX_TOOL_OUTPUT, 64 * 1024 * 1024)
        self.assertGreaterEqual(extract.MAX_CHUNKS, 700 * 20)
        pages = ["page %d " % n + "word " * 300 for n in range(700)]
        with patch.object(extract, "_run", return_value="\f".join(pages) + "\f"):
            result = extract.extract("pdf", io.BytesIO(b"%PDF"), {"pdftotext": "x"}, self.base,
                                     pdf_mode="off")
        self.assertEqual((result.status, len(result.pages)), ("ok", 700))

    def test_plain_text_read_is_bounded(self):
        stream = ReadSizes(10_000)
        with patch.dict(extract.INPUT_LIMITS, {"plain": 1_000}):
            result = extract.extract("plain", stream, {}, self.base)
        self.assertEqual(result.status, "error")
        self.assertIn("limit", result.error)
        self.assertTrue(all(size is not None and 0 < size <= 1_001 for size in stream.requests),
                        stream.requests)

    def test_html_and_notebook_reads_are_bounded(self):
        for kind in ("html", "notebook"):
            stream = ReadSizes(10_000)
            with patch.dict(extract.INPUT_LIMITS, {kind: 1_000}):
                result = extract.extract(kind, stream, {}, self.base)
            self.assertEqual(result.status, "error", kind)
            self.assertTrue(all(size is not None and 0 < size <= 1_001 for size in stream.requests),
                            (kind, stream.requests))

    def test_decoded_text_and_chunk_limits(self):
        with patch.object(extract, "MAX_TEXT_CHARS", 500):
            result = extract.extract("plain", io.BytesIO(b"word " * 400), {}, self.base)
        self.assertEqual(result.status, "error")
        self.assertIn("limit", result.error)
        with patch.object(extract, "MAX_CHUNKS", 2):
            result = extract.extract("plain", io.BytesIO(b"word " * 2000), {}, self.base)
        self.assertEqual(result.status, "error")
        self.assertIn("chunks", result.error)

    def test_notebook_shape_limit(self):
        data = b'{"cells": [' + b",".join([b'{"cell_type":"code","source":""}'] * 20) + b"]}"
        with patch.object(extract, "MAX_NOTEBOOK_CELLS", 10):
            result = extract.extract("notebook", io.BytesIO(data), {}, self.base)
        self.assertEqual(result.status, "error")
        self.assertIn("cells", result.error)

    def test_subprocess_output_is_capped_while_streaming(self):
        script = "import sys\nfor _ in range(2000): sys.stdout.write('x' * 1000)\n"
        with self.assertRaisesRegex(ValueError, "output exceeds"):
            extract._run(sys.executable, ["-c", script], limit=10_000)
        self.assertEqual(extract._run(sys.executable, ["-c", "print('ok')"], limit=10_000).strip(), "ok")

    def test_subprocess_stdin_is_streamed_and_capped(self):
        script = "import sys\nsys.stdout.write(str(len(sys.stdin.buffer.read())))\n"
        out = extract._run(sys.executable, ["-c", script], io.BytesIO(b"a" * 5000), limit=100)
        self.assertEqual(out, "5000")
        with self.assertRaisesRegex(ValueError, "limit"):
            extract._run(sys.executable, ["-c", script], io.BytesIO(b"a" * 5000), limit=100,
                         input_limit=1000)

    def test_page_limit_for_pdf_extraction(self):
        pages = "\f".join(["text " * 20] * 5) + "\f"
        with patch.object(extract, "_run", return_value=pages), patch.object(extract, "MAX_PAGES", 3):
            result = extract.extract("pdf", io.BytesIO(b"%PDF"), {"pdftotext": "x"}, self.base,
                                     pdf_mode="off")
        self.assertEqual(result.status, "error")
        self.assertIn("pages", result.error)

    def test_oversized_file_is_a_per_file_error_and_run_continues(self):
        self.write("QC", "big.md", "x" * 3000)
        self.write("QC", "ok.md", "Hadamard gate")
        self.register("QC")
        with patch.dict(extract.INPUT_LIMITS, {"plain": 1_000}):
            self.write("QC", "ok.md", "Hadamard gate")
            result = store.ingest(self.kag)
        self.assertEqual(result["errors"], 1)
        with closing(sqlite3.connect(self.kag)) as db:
            rows = dict(db.execute("SELECT relpath, status FROM document"))
            error = db.execute("SELECT error FROM document WHERE relpath = 'big.md'").fetchone()[0]
        self.assertEqual(rows, {"big.md": "error", "ok.md": "ok"})
        self.assertIn("limit", error)


if __name__ == "__main__":
    unittest.main()


class FloodingTests(Base):
    """One long document must not crowd out others, and identical files list once."""

    def setUp(self):
        super().setUp()
        book = "\n\n".join(
            f"Chapter {n}. Phase estimation uses the quantum Fourier transform to read an eigenphase. "
            f"Filler sentence number {n} about unrelated matters keeps this passage distinct." * 3
            for n in range(40))
        self.write("BOOK", "textbook.md", book)
        self.write("NOTES", "lecture.md", "Phase estimation: my own summary of the eigenphase idea.")
        self.write("NOTES", "dupes/a/handout.md", "Phase estimation handout shared between folders.")
        self.write("NOTES", "dupes/b/handout.md", "Phase estimation handout shared between folders.")
        self.register("BOOK", "course")
        self.register("NOTES", "course")
        store.ingest(self.kag)

    def test_ask_caps_one_document_and_keeps_other_documents(self):
        result = store.ask(self.kag, "phase estimation", limit=5)["passages"]
        locators = [p["locator"] for p in result]
        self.assertEqual(locators.count("textbook.md"), store.PER_DOCUMENT)  # 3 + 2 other documents
        self.assertIn("lecture.md", locators)

    def test_ask_lists_identical_files_once_with_other_locations(self):
        result = store.ask(self.kag, "phase estimation", limit=8)["passages"]
        handouts = [p for p in result if p["locator"].endswith("handout.md")]
        self.assertEqual(len(handouts), 1)
        other = "dupes/b/handout.md" if handouts[0]["locator"] == "dupes/a/handout.md" else "dupes/a/handout.md"
        self.assertEqual(handouts[0]["duplicate_locators"], [other])

    def test_ask_fills_remaining_places_by_rank(self):
        only_book = store.ask(self.kag, "chapter filler", limit=8)["passages"]
        self.assertEqual(len(only_book), 8)
        self.assertEqual({p["locator"] for p in only_book}, {"textbook.md"})
        ranks = [p["rank"] for p in only_book]
        self.assertEqual(ranks, sorted(ranks))

    def test_ask_is_deterministic(self):
        first = store.ask(self.kag, "phase estimation", limit=8)
        self.assertEqual(first, store.ask(self.kag, "phase estimation", limit=8))

    def test_retrieve_caps_dedupes_and_is_deterministic(self):
        result = retrieve.retrieve(self.kag, "phase estimation", None, limit=5)
        locators = [p["locator"] for p in result["passages"]]
        self.assertEqual(locators.count("textbook.md"), store.PER_DOCUMENT)
        self.assertIn("lecture.md", locators)
        handouts = [p for p in result["passages"] if p["locator"].endswith("handout.md")]
        self.assertEqual(len(handouts), 1)
        self.assertEqual(len(handouts[0]["duplicate_locators"]), 1)
        self.assertEqual(result, retrieve.retrieve(self.kag, "phase estimation", None, limit=5))

    def test_retrieve_fills_with_the_same_document_when_nothing_else_matches(self):
        result = retrieve.retrieve(self.kag, "chapter filler", None, limit=8, budget_chars=100_000)
        self.assertEqual(len(result["passages"]), 8)

    def test_diversify_is_pure_and_ordered(self):
        items = [("a", 1), ("a", 2), ("a", 3), ("a", 4), ("b", 5), ("a", 6), ("c", 7)]
        picked = store.diversify(items, 5, lambda item: item[0], per_document=3)
        self.assertEqual(picked, [("a", 1), ("a", 2), ("a", 3), ("b", 5), ("c", 7)])
        picked = store.diversify(items, 7, lambda item: item[0], per_document=3)
        self.assertEqual(picked, items)
