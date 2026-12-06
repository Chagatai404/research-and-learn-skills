"""Vertical slice 2 through the real CLI: generated worksheet -> FineNotes notebook in a disposable
vault -> (simulated) tablet save -> live status -> explicit submission snapshot -> page images ->
snapshot-bound assessment -> persistent evidence -> replan.

The tablet save is a synthetic device sidecar in FineNotes 3.0.0's documented layout; real
device sync is a separate, manual release gate (docs/finenotes.md).
"""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "workspace.py"
ENGINE = shutil.which("lualatex") or shutil.which("typst")
MARKER = "PRIVATE-RUBRIC-7f3a"


def _sidecar(path: Path, kind: str, data: dict) -> str:
    compressor = zlib.compressobj(wbits=-15)
    encoded = "v2:" + base64.b64encode(compressor.compress(json.dumps(data).encode()) + compressor.flush()).decode()
    path.write_text(f"%%finenotes-{kind}\n{encoded}\n%%\n", encoding="utf-8")
    value = 0xcbf29ce484222325
    for byte in encoded.encode():
        value = ((value ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    return f"{value:016x}"


@unittest.skipUnless(ENGINE, "needs lualatex or typst to compile the worksheet")
class DocumentLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.db, self.vault, self.state = base / "profile.sqlite3", base / "vault", base / "state"
        self.vault.mkdir()
        (self.vault / "Existing note.md").write_text("user content", encoding="utf-8")
        self.spec = base / "spec.json"
        self.spec.write_text(json.dumps({
            "schema": "rl-worksheet/1", "id": "mle-01", "title": "Maximum likelihood", "subject": "Statistics",
            "items": [{"id": "q1", "points": 4, "space": {"kind": "grid", "height_mm": 80},
                       "prompt": r"Let $X_1, \ldots, X_n$ be iid with $f(x) = \theta x^{\theta-1}$ on $(0,1)$. "
                                 r"Find $\hat{\theta}$."}],
            "rubric": [{"item": "q1", "criteria": [{"id": "q1a", "description": MARKER, "points": 4}]}]}),
            encoding="utf-8")

    def cli(self, *args, fail=False):
        proc = subprocess.run([sys.executable, str(CLI), "--db", str(self.db), "--today", "2026-12-05", *args],
                              capture_output=True, text=True, encoding="utf-8")
        if fail:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            return proc.stderr
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_worksheet_to_committed_evidence(self):
        self.cli("admit", "capability", "mle", "Derive a maximum likelihood estimator", "--source", "STAT303 wk9",
                 "--purpose", "goal_routing")
        self.cli("goal", "add", "stat-mle", "Maximum likelihood", "--target", "mle")
        valid_spec = self.spec.read_text(encoding="utf-8")
        invalid = json.loads(valid_spec)
        invalid["items"][0]["prompt"] = ""
        self.spec.write_text(json.dumps(invalid), encoding="utf-8")
        self.assertIn("prompt", self.cli("worksheet", str(self.spec), "--vault", str(self.vault),
                                         "--capability", "mle", "--goal", "stat-mle",
                                         "--state-dir", str(self.state), fail=True))
        self.assertFalse(list(self.vault.rglob("mle-01")))
        self.assertFalse(list(self.state.rglob("*.rubric.json")))
        self.spec.write_text(valid_spec, encoding="utf-8")
        started = self.cli("worksheet", str(self.spec), "--vault", str(self.vault), "--capability", "mle",
                           "--goal", "stat-mle", "--state-dir", str(self.state))
        attempt = started["attempt"]
        self.assertTrue((self.vault / started["worksheet"]).is_file())
        self.assertTrue((self.vault / started["notebook_note"]).is_file())
        learner_files = [p for p in self.vault.rglob("*") if p.is_file()]
        self.assertFalse(any(MARKER.encode() in p.read_bytes() for p in learner_files), "rubric leaked into vault")
        self.assertTrue(any(MARKER in p.read_text(encoding="utf-8") for p in (self.state / "private").rglob("*.json")))
        self.assertEqual((self.vault / "Existing note.md").read_text(encoding="utf-8"), "user content")
        self.assertEqual(self.cli("next", "stat-mle")["status"], "resume")

        # Simulated tablet save: one FineNotes 3.0.0 device page sidecar with two strokes.
        note = (self.vault / started["notebook_note"]).read_text(encoding="utf-8")
        notebook_id = note.split("v2+device-pages=", 1)[1].split(":", 1)[0]
        device = self.vault / started["notebook"] / "Pages" / notebook_id
        device.mkdir(parents=True)
        page = {"dev": "tablet", "page": "p1", "rev": 3, "vv": {"tablet": 2}, "tomb": [],
                "strokes": [{"id": "tablet.1", "d": "tablet.1", "color": "#1a1a1a", "size": 3, "tool": "pen",
                             "pts": [20000, 40000, 200, 30000, 42000, 200, 40000, 41000, 180]},
                            {"id": "tablet.2", "d": "tablet.2", "color": "#1a1a1a", "size": 3, "tool": "pen",
                             "pts": [20000, 50000, 200, 45000, 52000, 200]}]}
        digest = _sidecar(device / "p1.tablet.md", "page", page)
        _sidecar(device / "_meta.tablet.md", "meta", {"dev": "tablet", "pages": [],
                                                      "files": {"p1": {"rev": 3, "hash": digest}}})
        status = self.cli("document-status", attempt, "--vault", str(self.vault))
        self.assertEqual((status["pages_with_ink"], status["missing_assets"], status["conflicts"]), (1, [], []))
        self.assertIn("unknown", status["remote_sync"])

        self.cli("snapshot", attempt, "--vault", str(self.vault), "--state-dir", str(self.state), fail=True)
        frozen = self.cli("snapshot", attempt, "--vault", str(self.vault), "--state-dir", str(self.state),
                          "--confirm-complete")
        self.assertEqual((frozen["status"], frozen["ink_strokes"], frozen["empty"]), ("submitted", 2, False))
        try:
            import PIL  # noqa: F401
            have_images = bool(shutil.which("pdftoppm"))
        except ImportError:
            have_images = False
        if have_images:
            self.assertEqual(len(frozen["images"]), started["pages"])
            self.assertTrue(all(Path(p).is_file() for p in frozen["images"]))
        again = self.cli("snapshot", attempt, "--vault", str(self.vault), "--state-dir", str(self.state),
                         "--confirm-complete")
        self.assertEqual((again["status"], again["snapshot_hash"]), ("already_submitted", frozen["snapshot_hash"]))

        from runtime.session import verify_registered_snapshot
        registered = {**started, **frozen}
        self.assertEqual(verify_registered_snapshot(registered)["hash"], frozen["snapshot_hash"])
        with self.assertRaisesRegex(ValueError, "manifest"):
            verify_registered_snapshot({**registered, "snapshot_hash": "0" * 64})
        with self.assertRaisesRegex(ValueError, "image list"):
            verify_registered_snapshot({**registered, "images": [started["worksheet"]]})

        from runtime.documents._paths import read_stable

        def incomplete_transfer(path, **kwargs):
            data, modified = read_stable(path, **kwargs)
            if path.name == Path(started["worksheet"]).name:
                return data[:-1], modified
            return data, modified

        with patch("runtime.session.read_stable", side_effect=incomplete_transfer):
            with self.assertRaisesRegex(ValueError, "snapshot content changed"):
                verify_registered_snapshot(registered)

        proposal = {"attempt_id": attempt, "scope": "worksheet:stat-mle", "response": "theta_hat = -n / sum log x_i",
                    "transcription_confidence": "verified", "verdict": "correct", "assistance": "none",
                    "mode": "routine", "rationale": "log-likelihood maximised correctly",
                    "criteria": [{"id": "q1a", "verdict": "correct", "note": "Correct MLE"}], "assessor": "model"}
        self.assertIn("snapshot", self.cli("submit", json.dumps(proposal), fail=True))
        proposal["snapshot_hash"] = frozen["snapshot_hash"]
        proposal["rubric_revision"] = started["rubric_revision"]
        result = self.cli("submit", json.dumps(proposal))
        self.assertEqual(result["commit"]["status"], "committed")
        self.assertEqual(result["next"]["status"], "complete")
        sessions = self.cli("status")["recent_sessions"]
        self.assertEqual(sessions[0]["state"], "committed")

        # Persistent knowledge update becomes visible in native Obsidian files via the outbox.
        self.assertGreater(self.cli("status")["outbox_pending"], 0)
        projected = self.cli("project", "--vault", str(self.vault), "--state-dir", str(self.state / "ws"), "--apply")
        self.assertEqual(projected["receipt"]["conflicts"], [])
        self.assertEqual(self.cli("status")["outbox_pending"], 0)
        session_note = self.vault / started["session_note"]
        self.assertTrue(session_note.is_file(), "session note sits beside its worksheet")
        text = session_note.read_text(encoding="utf-8")
        self.assertIn('rl_state: "committed"', text)
        self.assertIn(Path(started["worksheet"]).name, text)
        home = (self.vault / "Research and Learn" / "Home.md").read_text(encoding="utf-8")
        self.assertIn("Maximum likelihood", home)
        self.assertNotIn(MARKER, home + text)
        again = self.cli("project", "--vault", str(self.vault), "--state-dir", str(self.state / "ws"), "--apply")
        self.assertEqual(again["events"], 0)
        self.assertEqual((self.vault / "Existing note.md").read_text(encoding="utf-8"), "user content")


if __name__ == "__main__":
    unittest.main()
