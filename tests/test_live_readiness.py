"""Synthetic ledgers exercise the live-readiness report. No orders or external access."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.app.execution.live_readiness import DAY, HOUR, _report, get_live_readiness
from backend.app.research.profit_probability import EDGE_MODEL_VERSION as MODEL_VERSION, EDGE_STRATEGY as STRATEGY

NOW = 20000 * DAY + HOUR


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)

    def fills(self, name, cases):
        with closing(sqlite3.connect(self.state / (name + ".sqlite"))) as db, db:
            db.execute("CREATE TABLE paper_fills(ts INTEGER, data TEXT)")
            for pid, start, pnl, version, regime in cases:
                base = {
                    "position_id": pid,
                    "strategy_version": version,
                    "model_version": MODEL_VERSION,
                    "mode": "PAPER",
                    "entry_regime": regime,
                    "symbol": "BTCUSDT",
                }
                buy = base | {
                    "action": "BUY",
                    "qty": 1,
                    "timestamp": start,
                    "position_pnl": None,
                    "profit_probability": 0.42,
                    "expected_net_return": 0.005,
                    "uncertainty": 0.003,
                    "net_edge": 0.002,
                    "realized_pnl": 0.0,
                }
                db.execute("INSERT INTO paper_fills VALUES(?,?)", (start, json.dumps(buy)))
                for i in range(2 if pnl is not None else 1):
                    ts = start + i + 1
                    sell = base | {
                        "action": "SELL",
                        "qty": 0.5,
                        "timestamp": ts,
                        "realized_pnl": (pnl or 0) / 2,
                        "position_pnl": pnl if i == 1 else None,
                    }
                    db.execute("INSERT INTO paper_fills VALUES(?,?)", (ts, json.dumps(sell)))

    def test_empty_path_read_only_and_cached_results_are_independent(self):
        first = get_live_readiness(self.state)
        self.assertEqual(first["status"], "NOT_READY_FOR_LIVE_TRADING")
        self.assertEqual(first["facts"]["venue"], "Binance Kazakhstan")
        self.assertEqual(first["facts"]["regulator_record"]["status_at_check"], "active")
        self.assertTrue(first["facts"]["adapter_available"])
        self.assertFalse(first["facts"]["account_access"]["verified"])
        self.assertEqual(first["closed_positions"], 0)
        first["gates"].clear()
        self.assertTrue(get_live_readiness(self.state)["gates"])
        self.assertEqual(list(self.state.iterdir()), [])

    def test_coverage_rejects_missing_hour_legacy_stream_and_future_timestamps(self):
        first = (NOW // DAY - 30) * 24
        with closing(sqlite3.connect(self.state / "observations.sqlite")) as db, db:
            db.execute(
                "CREATE TABLE probability_hours(strategy TEXT,model TEXT,hour INTEGER,first_ts INTEGER,last_ts INTEGER)"
            )
            db.executemany(
                "INSERT INTO probability_hours VALUES(?,?,?,?,?)",
                [(STRATEGY, MODEL_VERSION, h, h * HOUR, h * HOUR + 1) for h in range(first, NOW // HOUR)],
            )
        self.assertEqual(_report(self.state, NOW)["paper_days"], 30)
        with closing(sqlite3.connect(self.state / "observations.sqlite")) as db, db:
            db.execute("UPDATE probability_hours SET strategy='OLD' WHERE hour=?", (first + 9 * 24 + 3,))
        self.assertEqual(_report(self.state, NOW)["paper_days"], 20)
        with closing(sqlite3.connect(self.state / "observations.sqlite")) as db, db:
            db.execute("UPDATE probability_hours SET last_ts=? WHERE hour=?", (NOW + 1, first))
        self.assertEqual(_report(self.state, NOW)["paper_days"], 0)

    def test_separate_portfolios_partial_exits_and_overlapping_windows(self):
        t = NOW - 200 * HOUR
        completed = [
            ("one", t, 1.0, STRATEGY, "bull"),
            ("two", t + HOUR, 2.0, STRATEGY, "bear"),
            ("three", t + 5 * HOUR, -0.5, STRATEGY, "sideways"),
            ("open", t + 12 * HOUR, None, STRATEGY, "bear"),
            ("older-rule", t - 10 * HOUR, 20.0, "old", "bull"),
        ]
        self.fills("primary", completed)
        self.fills("scale", completed)
        info = _report(self.state, NOW)
        primary = info["facts"]["accounts"]["primary"]
        self.assertEqual(primary["completed_positions"], 3)
        self.assertEqual(info["closed_positions"], 2)
        self.assertEqual(primary["regimes"], ["bull", "sideways"])
        self.assertEqual(primary["unclosed_positions"], 1)
        self.assertEqual(primary["profit_factor"], 2.0)
        self.assertIsNone(primary["expectancy_ci95_usdt"])

    def test_winning_paper_ledger_cannot_unlock_real_funds(self):
        base = NOW - 200 * HOUR
        self.fills(
            "primary",
            [(str(i), base + i * 5 * HOUR, 1.0, STRATEGY, "bull" if i % 2 else "bear") for i in range(31)],
        )
        info = _report(self.state, NOW)
        checks = {g["id"]: g["passed"] for g in info["gates"]}
        self.assertTrue(checks["net_expectancy"])
        self.assertFalse(checks["independent_oos"])
        self.assertTrue(checks["execution"])
        self.assertFalse(checks["account_access"])
        self.assertEqual(info["status"], "NOT_READY_FOR_LIVE_TRADING")

    def test_version_two_requires_reconciled_positive_edge_and_valid_probability(self):
        self.fills("primary", [(str(i), NOW - (i + 1) * 5 * HOUR, 1.0, STRATEGY, "bull") for i in range(4)])
        with closing(sqlite3.connect(self.state / "primary.sqlite")) as db, db:
            for i, patch in enumerate(
                ({"net_edge": -0.002}, {"expected_net_return": 0.006}, {"profit_probability": 1.1})
            ):
                db.execute(
                    """UPDATE paper_fills SET data=json_patch(data,?)
                              WHERE json_extract(data,'$.action')='BUY' AND json_extract(data,'$.position_id')=?""",
                    (json.dumps(patch), str(i)),
                )
        report = _report(self.state, NOW)
        account = report["facts"]["accounts"]["primary"]
        self.assertEqual(account["inconsistent_positions"], 3)
        self.assertEqual(account["disjoint_positions"], 1)
        self.assertEqual(report["facts"]["historical"]["portfolio_simulated"], True)
