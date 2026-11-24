"""Monthly challenger scheduling, lineage protection and recoverable offline research."""
import json
import sqlite3
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.app.data.market import DataError
from backend.app.monitoring import research_watch as watch


class ResearchWatch(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def test_single_writer_and_release_after_exception(self):
        with self.assertRaises(RuntimeError):
            with watch.exclusive(self.state):
                with self.assertRaises(sqlite3.OperationalError):
                    with watch.exclusive(self.state):
                        self.fail("unexpected second writer")
                raise RuntimeError("synthetic interruption")
        with watch.exclusive(self.state):
            pass

    def test_incomplete_month_is_never_a_holdout(self):
        now = datetime(2026, 11, 24, tzinfo=UTC)
        self.assertIsNone(watch.pending_month(self.state, "2026-11", now))
        self.assertEqual(watch.pending_month(self.state, "2026-09", now), "2026-09")
        report = self.state / "monthly" / "2026-09" / "watch.json"
        report.parent.mkdir(parents=True)
        report.write_text("{}", encoding="utf-8")
        self.assertEqual(watch.pending_month(self.state, "2026-09", now), "2026-10")

    def test_refuses_artifact_destination(self):
        with self.assertRaisesRegex(ValueError, "outside artifact"):
            watch.run_once(watch.BUNDLED, offline=True)

    def test_policy_change_requires_explicit_lineage_review(self):
        now = datetime.now(UTC)
        baseline = watch.seed_registry(self.state, watch.DATA, watch.BUNDLED, now)
        changed = {**baseline["protocol"], "version": "synthetic-change"}
        with patch.object(watch, "protocol", return_value=changed), self.assertRaisesRegex(DataError, "changed"):
            watch.seed_registry(self.state, watch.DATA, watch.BUNDLED, now)

    def test_offline_interrupted_replay_recovers_without_promoting_or_reusing_test(self):
        month = "2026-10"
        dest = self.state / "research-runs" / "replays" / month
        original = {p.name: p.read_bytes() for p in watch.BUNDLED.glob("*1h_model.json")}
        with patch.object(watch.research, "run", side_effect=RuntimeError("synthetic interruption")):
            with self.assertRaises(RuntimeError):
                watch.run_once(self.state, offline=True, replay_month=month)
        self.assertFalse(dest.exists())
        with patch("backend.app.data.archive.urlopen", side_effect=AssertionError("offline network request")):
            result = watch.run_once(self.state, offline=True, replay_month=month)
        self.assertEqual(result["design"], "RETROSPECTIVE")
        report = json.loads((dest / "watch.json").read_text(encoding="utf-8"))
        self.assertEqual(report["test_end"] - report["test_start"], 31 * 86400)
        self.assertFalse(report["automatic_promotion"])
        for comp in report["comparison"].values():
            self.assertTrue(comp["available"])
            self.assertLessEqual(comp["trained_through"], report["test_start"])
            self.assertGreater(comp["labels"], 100)
        with patch.object(watch.research, "run", side_effect=AssertionError("reused holdout")):
            self.assertEqual(watch.run_once(self.state, offline=True, replay_month=month)["status"],
                             "ALREADY_RECORDED")
        self.assertEqual(original, {p.name: p.read_bytes() for p in watch.BUNDLED.glob("*1h_model.json")})


if __name__ == "__main__":
    unittest.main()
