import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.kag import permission, queue, store, transcribe, transcripts


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        root = self.base / "source"
        root.mkdir()
        self.path = self.base / "index.sqlite3"
        store.add_source(self.path, root, "course", "subject")
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.enterContext(patch.object(queue, "_now", return_value=self.now))
        self.enterContext(patch.object(transcribe, "TRANSCRIBE_DIR", self.base / "batches"))
        self.enterContext(patch.object(transcribe, "_render"))

    def add(self, name, status="needs_transcription", kind="pdf", age=60, keyed=True):
        with store.connect(self.path, write=True) as db:
            stamp = int((self.now - timedelta(minutes=age)).timestamp() * 1e9)
            doc = db.execute("""INSERT INTO document(source,relpath,kind,mtime,pages,status,extractor,indexed,sha256)
                              VALUES (1,?,?,?,1,?,'stub','now','abc')""", (name, kind, stamp, status)).lastrowid
            key = f"{doc:064x}"
            db.execute("INSERT INTO page VALUES (?,1,0,?)", (doc, keyed))
            if keyed:
                db.execute("INSERT INTO transcribe_page VALUES (?,1,?)", (doc, key))
        return key

    def test_order_and_deferred_counts(self):
        other = self.add("B/notes.pdf")
        late = self.add("A/Lecture 10.pdf")
        early = self.add("A/Lecture 2.pdf")
        direct = self.add("A/\u0130statistik.pdf")
        ink = self.add("A/journal", kind="finenotes")
        self.add("B/draft", kind="finenotes", age=10)
        self.add("C/book.pdf", status="ok")
        with store.connect(self.path, write=True) as db:  # one stray page in a printed three-page book
            db.execute("UPDATE document SET pages=3 WHERE relpath='C/book.pdf'")
        args = dict(scope_id="subject", topic="istatistik")
        plan = queue.plan(self.path, **args)
        self.assertEqual((plan["remaining"], plan["skipped_stray"]), (6, 1))
        keys = [p["page_key"] for p in plan["pages"]]
        self.assertEqual(keys, [direct, early, late, other, ink])
        self.assertEqual([p["reason"] for p in plan["pages"][:4]],
                         ["matches topic", "same folder as a match", "same folder as a match", "scanned notes"])
        self.assertEqual(keys, [p["page_key"] for p in transcribe.next_batch(self.path, **args)["batch"]])
        with store.connect(self.path, write=True) as db:
            db.execute("INSERT INTO chunk VALUES ('hypothesis',1,1,'fixture')")
        self.assertEqual(queue.plan(self.path, topic="hypothesis")["pages"][0]["page_key"], other)

    def test_expiry_release_and_old_schema(self):
        key = self.add("lesson.pdf")
        with store.connect(self.path, write=True) as db:
            db.execute("DROP TABLE transcribe_claim")
        self.assertEqual(queue.plan(self.path)["remaining"], 1)
        with patch.object(transcribe, "_render", side_effect=ValueError("render failed")), self.assertRaises(ValueError):
            transcribe.next_batch(self.path)
        first = transcribe.next_batch(self.path, holder="a")
        self.assertEqual(len(first["batch"]), 1)
        self.assertEqual(transcribe.next_batch(self.path, holder="b")["batch"], [])
        self.assertEqual(transcribe.next_batch(self.path, holder="a")["batch"], [])
        with patch.object(queue, "_now", return_value=self.now + queue.LEASE):
            second = transcribe.next_batch(self.path, holder="a")
            self.assertNotEqual(first["lease"], second["lease"])
            self.assertEqual(first["batch"][0]["lease"], first["lease"])
            self.submit(key, "alpha", lease=first["lease"])
            with store.connect(self.path) as db:
                self.assertEqual(db.execute("SELECT lease FROM transcribe_claim").fetchone()[0], second["lease"])
            with self.assertRaisesRegex(ValueError, "Stale lease"):
                self.submit(key, "beta", lease=first["lease"], replace=True)
            self.submit(key, "alpha", lease=second["lease"])
            with store.connect(self.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM transcribe_claim").fetchone()[0], 0)

    def submit(self, key, text, lease=None, replace=False):
        file = self.base / "submission.json"
        file.write_text(json.dumps([dict(page_key=key, lease=lease, text=text, blank=False, confidence="high")]))
        return transcribe.submit(self.path, file, "host", replace=replace)

    def test_four_page_scan_progress(self):
        self.add("scan.pdf")
        permission.configure(self.path, "subject", "auto")
        with store.connect(self.path, write=True) as db:
            db.execute("UPDATE document SET pages=4")
            for number in range(2, 5):
                db.execute("INSERT INTO page VALUES (1,?,0,1)", (number,))
                db.execute("INSERT INTO transcribe_page VALUES (1,?,?)", (number, f"{number:064x}"))
        batch = transcribe.next_batch(self.path, limit=2)
        for page in batch["batch"]:
            self.submit(page["page_key"], "read", lease=page["lease"])
        self.assertEqual(queue.plan(self.path)["remaining"], 2)
        self.assertEqual(store.status(self.path)["documents"]["needs_transcription"], 1)
        with store.connect(self.path) as db:
            self.assertEqual(permission.automatic(db), {"subject": 2})
            self.assertIn("subject 2", permission.pending_report(db, "cli")[1])
        # A pre-fix index recorded this partially read scan as ok.
        with store.connect(self.path, write=True) as db:
            db.execute("ALTER TABLE transcribe_claim DROP COLUMN lease")
            db.execute("UPDATE document SET status='ok'")
        self.assertEqual(queue.plan(self.path)["remaining"], 2)
        self.assertEqual(store.status(self.path)["documents"]["needs_transcription"], 1)
        with store.connect(self.path) as db:
            self.assertEqual(permission.automatic(db), {"subject": 2})
            self.assertIn("subject 2", permission.pending_report(db, "cli")[1])
        batch = transcribe.next_batch(self.path)
        self.assertEqual(len(batch["batch"]), 2)
        for page in batch["batch"]:
            self.submit(page["page_key"], "read", lease=page["lease"])
        self.assertEqual(store.status(self.path)["documents"]["ok"], 1)

    def test_snapshot_lock_and_revision(self):
        key = self.add("scan.pdf")
        queue.page(self.path, key)
        self.submit(key, "first")
        old = queue.page(self.path, key)["revision"]
        def change(*_):
            with closing(sqlite3.connect(self.path, timeout=0)) as writer, writer:
                writer.execute("BEGIN IMMEDIATE")
            self.submit(key, "replacement", replace=True)
        out = self.base / "changed"
        with patch.object(transcribe, "_render", side_effect=change), self.assertRaisesRegex(ValueError, "changed"):
            queue.page(self.path, key, out=out)
        self.assertFalse(out.exists())
        with self.assertRaisesRegex(ValueError, "revision"):
            transcribe.check(self.path, key, "reviewer", old)
        fresh = queue.page(self.path, key)
        self.assertEqual(fresh["label"], "machine, unverified")
        transcribe.check(self.path, key, "reviewer", fresh["revision"])

    def test_ambiguous_locator_and_distinct_sync_keys(self):
        first = self.add("notes.pdf")
        second = self.add("other.pdf")
        root = self.base / "other"
        root.mkdir()
        store.add_source(self.path, root, "course", "subject")
        with store.connect(self.path, write=True) as db:
            db.execute("UPDATE document SET source=2, relpath='notes.pdf' WHERE id=2")
        with self.assertRaises(ValueError) as problem:
            queue.page(self.path, "notes.pdf#page=1", "subject")
        for value in (first, second, str(root), str(self.base / "source"), "source 1", "source 2"):
            self.assertIn(value, str(problem.exception))
        permission.configure(self.path, "subject", "auto")
        with store.connect(self.path, write=True) as db:
            db.execute("UPDATE transcribe_page SET page_key=?", (first,))
            names, detail, _ = permission.pending_report(db, "cli")
            self.assertEqual(len(names), 2)
            self.assertIn("subject 1 ", detail)
            self.assertEqual(permission.automatic(db), {"subject": 1})
        self.assertEqual(queue.plan(self.path)["remaining"], 1)

    def test_vault_root(self):
        key = self.add("notes.pdf")
        vault = self.base / "vault"
        (vault / ".obsidian").mkdir(parents=True)
        for folder in (vault, vault / "inside"):
            with self.assertRaisesRegex(ValueError, "Transcription output must be outside an Obsidian vault"):
                queue.page(self.path, key, out=folder)
            with self.assertRaisesRegex(ValueError, "Transcription output must be outside an Obsidian vault"):
                transcribe.next_batch(self.path, out=folder)
            with self.assertRaisesRegex(ValueError, "vault"):
                transcripts.export_transcripts(self.path, folder)

    def batch_file(self, name, entries):
        file = self.base / name
        file.write_text(json.dumps([dict(entry, blank=False, confidence="high") for entry in entries]))
        return file

    def test_stale_lease_first_does_not_fail_live_batch(self):
        # Review N2: claude's lease expires, codex reserves the pages, claude submits page 1 late.
        first, second = self.add("a.pdf"), self.add("b.pdf")
        stale = transcribe.next_batch(self.path, holder="claude")
        with patch.object(queue, "_now", return_value=self.now + queue.LEASE + timedelta(minutes=1)):
            live = transcribe.next_batch(self.path, holder="codex")
            self.assertEqual({p["page_key"] for p in live["batch"]}, {first, second})
            late = self.batch_file("claude.json", [dict(page_key=first, lease=stale["lease"], text="claude text")])
            self.assertEqual(transcribe.submit(self.path, late, "claude")["submitted"], 1)
            with store.connect(self.path) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM transcribe_claim").fetchone()[0], 2)
            # A lease-less correction still needs --replace and does not count as a stale write.
            batch = self.batch_file("codex.json", [dict(page_key=p["page_key"], lease=live["lease"],
                                                        text=f"codex {p['page_key'][-1]}") for p in live["batch"]])
            self.assertEqual(transcribe.submit(self.path, batch, "codex")["submitted"], 2)
            with store.connect(self.path) as db:
                self.assertEqual(transcribe._current(db, first)["text"], f"codex {first[-1]}")
                self.assertEqual(transcribe._current(db, second)["text"], f"codex {second[-1]}")
                self.assertEqual(db.execute("SELECT count(*) FROM transcribe_claim").fetchone()[0], 0)
            # Only the live holder's own claim lets it replace that text; a later stale write needs --replace.
            with self.assertRaisesRegex(ValueError, "--replace"):
                transcribe.submit(self.path, late, "claude")

    def test_live_lease_keeps_user_verified_and_manual_text(self):
        key = self.add("a.pdf")
        stale = transcribe.next_batch(self.path, holder="claude")
        with patch.object(queue, "_now", return_value=self.now + queue.LEASE + timedelta(minutes=1)):
            live = transcribe.next_batch(self.path, holder="codex")
            self.submit(key, "claude text", lease=stale["lease"])
            transcribe.verify(self.path, key)
            batch = self.batch_file("codex.json", [dict(page_key=key, lease=live["lease"], text="codex text")])
            with self.assertRaisesRegex(ValueError, "verified"):
                transcribe.submit(self.path, batch, "codex")
        other = self.add("b.pdf")
        live = transcribe.next_batch(self.path, holder="codex")
        self.submit(other, "manual correction")  # no lease: not a stale batch
        batch = self.batch_file("codex2.json", [dict(page_key=other, lease=live["lease"], text="codex text")])
        with self.assertRaisesRegex(ValueError, "--replace"):
            transcribe.submit(self.path, batch, "codex")

    def test_live_lease_keeps_stale_text_checked_meanwhile(self):
        # Review R2-2: stale text that was checked after it was written is not replaced without --replace.
        key, _ = self.add("a.pdf"), self.add("b.pdf")
        stale = transcribe.next_batch(self.path, holder="claude")
        with patch.object(queue, "_now", return_value=self.now + queue.LEASE + timedelta(minutes=1)):
            live = transcribe.next_batch(self.path, holder="codex")
            self.submit(key, "claude text", lease=stale["lease"])
            transcribe.check(self.path, key, "reviewer", queue.page(self.path, key)["revision"])
            self.assertEqual(queue.page(self.path, key)["label"], "machine, checked")
            with self.assertRaisesRegex(ValueError, "--replace"):
                self.submit(key, "codex text", lease=live["lease"])
            page = queue.page(self.path, key)
            self.assertEqual((page["text"], page["label"]), ("claude text", "machine, checked"))
            self.assertEqual(self.submit(key, "codex text", lease=live["lease"], replace=True)["submitted"], 1)

    def test_half_read_scan_after_142_refresh(self):
        # Review N9: a 1.4.2 host on the same index refreshes status by unread pages.
        self.add("scan.pdf")
        with store.connect(self.path, write=True) as db:
            db.execute("UPDATE document SET pages=4")
            for number in range(2, 5):
                db.execute("INSERT INTO page VALUES (1,?,0,1)", (number,))
                db.execute("INSERT INTO transcribe_page VALUES (1,?,?)", (number, f"{number:064x}"))
        permission.configure(self.path, "subject", "auto")
        for _ in range(2):
            page = transcribe.next_batch(self.path, limit=1)["batch"][0]
            self.submit(page["page_key"], "read", lease=page["lease"])
        with store.connect(self.path, write=True) as db:
            db.execute("""UPDATE document SET status = CASE WHEN (SELECT count(*) FROM page
                       WHERE document = ? AND needs_transcription = 1) * 2 >
                       CASE WHEN kind = 'finenotes' THEN 0 ELSE pages END
                   THEN 'needs_transcription' ELSE 'ok' END WHERE id = ?""", (1, 1))
            self.assertEqual(db.execute("SELECT status FROM document").fetchone()[0], "ok")
        plan = queue.plan(self.path)
        self.assertEqual((plan["remaining"], plan["skipped_stray"]), (2, 0))
        self.assertEqual(store.status(self.path)["documents"]["needs_transcription"], 1)
        with store.connect(self.path) as db:
            self.assertEqual(permission.automatic(db), {"subject": 2})
            self.assertIn("subject 2", permission.pending_report(db, "cli")[1])
        self.assertEqual(len(transcribe.next_batch(self.path)["batch"]), 2)

    def test_turkish_folder_and_passage(self):
        word = "\u0131\u015f\u011f\u00e7\u00f6\u00fc"
        first = self.add(word + ".pdf")
        second = self.add("neutral.pdf")
        self.add("neighbour.pdf")
        for fallback in (False, True):
            with store.connect(self.path, write=True) as db:
                if fallback:
                    db.execute("DROP TABLE chunk")
                    db.execute(store.FALLBACK)
                db.execute("INSERT INTO chunk VALUES (?,2,1,'fixture')", (word,))
            for query in (word, "isgcou"):
                rows = queue.plan(self.path, topic=query)["pages"]
                self.assertEqual({r["page_key"] for r in rows if r["reason"] == "matches topic"}, {first, second})
                self.assertEqual(rows[-1]["reason"], "scanned notes")

    def test_single_stray_and_text_layer(self):
        self.add("stray.pdf", status="ok")
        self.add("searchable.pdf", status="ok", keyed=False)
        for name, keyed in [("stray.pdf", True), ("searchable.pdf", False)]:
            result = queue.page(self.path, name + "#page=1")
            data = json.loads((Path(result["directory"]) / "page.json").read_text())
            self.assertEqual((data["submittable"], data["label"]), (keyed, None))
            self.assertEqual(queue.page(self.path, data["page_key"])["locator"], data["locator"])

    def test_process_reservations(self):
        for number in range(4):
            self.add(f"lesson{number}.pdf")
        code = """import sys,json
from runtime.kag import transcribe
transcribe._render = lambda *args: None
sys.stdin.readline()
print(json.dumps(transcribe.next_batch(sys.argv[1], out=sys.argv[2], limit=2, holder="same")))
"""
        with subprocess.Popen([sys.executable, "-c", code, str(self.path), str(self.base / "a")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as a, subprocess.Popen(
                [sys.executable, "-c", code, str(self.path), str(self.base / "b")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE) as b:
            for proc in (a, b):
                proc.stdin.write(b"start\n")
                proc.stdin.flush()
            results = [json.loads(proc.communicate(timeout=60)[0]) for proc in (a, b)]
        keys = [{r["page_key"] for r in result["batch"]} for result in results]
        self.assertEqual([len(k) for k in keys], [2, 2])
        self.assertTrue(keys[0].isdisjoint(keys[1]))
