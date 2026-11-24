"""Synthetic paper fills only. The forward qualification function never creates a database."""

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from backend.app.data.market import Candle, MarketRules, Quote
from backend.app.execution.paper import Intent, PaperBroker
from backend.app.research.forward_gate import FROZEN, N, START, Trade, assess, forward_gate


class ForwardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.db = cls.root / "primary.sqlite"
        cls.symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
        broker = PaperBroker(cls.db, 20, expected_value_policy=True)
        broker.set_probability_universe(dict.fromkeys(cls.symbols, "USDT"), *FROZEN[:2])
        rules = MarketRules(0.00001, 0.00001, 0.01, 0.0001)
        for i in range(65):
            at = START + i * 5 * 3600
            symbol = cls.symbols[i % 3]
            q = Quote(symbol, 99.99, 100.01, 50, 50, at)
            bar = Candle(symbol, "1h", at - 3600, 100.0, 101.0, 99.0, 100.0, 100.0)
            intent = Intent(
                "BUY",
                "fixture",
                *FROZEN[:2],
                0.96,
                0.03,
                0.001,
                0.02,
                at + 300,
                profit_probability=0.48 if i % 2 else None,
                entry_regime=["bear", "bull"][i % 2],
            )
            order = broker.process(candle=bar, quote=q, rules=rules, intent=intent, now=at)
            if order["status"] != "FILLED":
                raise AssertionError(order)
            sell = 99.4 if i % 12 == 0 else 105.0
            for h in (1, 2, 3, 4):
                price = sell if h == 4 else 100
                exit_order = broker.protect(
                    replace(q, ts=at + h * 3600, bid=price, ask=price + 0.02), rules, at + h * 3600
                )
            if exit_order["action"] != "SELL":
                raise AssertionError(exit_order)
        cls.now = at + 4 * 3600

    def copy_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        shutil.copy(self.db, path / "primary.sqlite")
        return path

    def test_full_broker_journal_passes_with_frozen_selection(self):
        report = forward_gate(self.root, self.now)
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["eligible_symbols"], sorted(self.symbols))
        self.assertEqual(report["facts"]["holdout"]["last_close"], START + (2 * N - 1) * 5 * 3600 + 4 * 3600)
        self.assertEqual(report["facts"]["holdout"]["first_entry"], START + N * 5 * 3600)
        self.assertGreater(report["facts"]["prequalification"]["ci95_mean_usdt"][0], 0)
        self.assertGreater(report["facts"]["max_marked_drawdown"], 0)
        json.dumps(report, allow_nan=False)

    def test_only_scale_database_is_ineligible_and_nothing_is_created(self):
        path = self.copy_ledger()
        (path / "primary.sqlite").rename(path / "scale.sqlite")
        self.assertFalse(forward_gate(path, self.now)["passed"])
        self.assertFalse((path / "primary.sqlite").exists())

    def test_shared_exit_timestamp_and_confirmed_two_leg_market_are_excluded(self):
        path = self.copy_ledger()
        with closing(sqlite3.connect(path / "primary.sqlite")) as db, db:
            earlier = START + 4 * 3600
            db.execute(
                "UPDATE paper_fills SET ts=?,data=json_set(data,'$.timestamp',?,'$.quote_ts',?) WHERE rowid=3",
                (earlier, earlier, earlier),
            )
            for rowid in (7, 8):
                fill = json.loads(db.execute("SELECT data FROM paper_fills WHERE rowid=?", (rowid,)).fetchone()[0])
                fill.update(
                    requires_route=True,
                    quote_asset="BTC",
                    symbol="SOLBTC",
                    legs=[{"symbol": "BTCUSDT"}, {"symbol": "SOLBTC"}],
                )
                db.execute("UPDATE paper_fills SET data=? WHERE rowid=?", (json.dumps(fill), rowid))
        facts = forward_gate(path, self.now)["facts"]
        self.assertEqual(facts["excluded"], {"overlap": 1, "routed": 1})
        self.assertEqual(facts["holdout_n"], N)
        self.assertEqual(facts["holdout"]["first_entry"], START + (N + 2) * 5 * 3600)

    def test_missing_marks_or_execution_costs_block_the_gate(self):
        for sql in (
            "DELETE FROM paper_equity WHERE ts=(SELECT MIN(ts) FROM paper_fills)",
            "DELETE FROM paper_equity WHERE ts=(SELECT MIN(ts)+3600 FROM paper_fills)",
            "UPDATE paper_fills SET data=json_remove(data,'$.slippage_cost') WHERE rowid=1",
            "UPDATE paper_fills SET data=json_set(data,'$.cash_after','150') WHERE rowid=1",
            "UPDATE paper_fills SET data=json_set(data,'$.position_pnl',50) WHERE rowid=2",
            "UPDATE paper_fills SET data=json_set(data,'$.quote_asset','BTC') WHERE rowid=1",
            "UPDATE paper_equity SET equity=1.0 WHERE ts=(SELECT MIN(ts)+3600 FROM paper_fills)",
            "UPDATE paper_state SET data=json_set(data,'$.max_drawdown','0.08')",
            "UPDATE paper_state SET data=json_set(data,'$.entry_model_version','old-model')",
            "UPDATE paper_fills SET data=json_remove(data,'$.uncertainty') WHERE rowid=1",
            "UPDATE paper_fills SET data=json_set(data,'$.net_edge',0.2) WHERE rowid=1",
        ):
            with self.subTest(sql=sql):
                path = self.copy_ledger()
                with closing(sqlite3.connect(path / "primary.sqlite")) as db, db:
                    db.execute(sql)
                report = forward_gate(path, self.now)
                self.assertFalse(report["passed"])
                self.assertEqual(report["eligible_symbols"], [])

    def test_qualification_cannot_use_future_or_partial_closures(self):
        path = self.copy_ledger()
        end = START + (2 * N - 1) * 5 * 3600 + 1
        with closing(sqlite3.connect(path / "primary.sqlite")) as db, db:
            db.execute("UPDATE paper_state SET data=json_set(data,'$.last_ts',?)", (end,))
        result = forward_gate(path, end)
        self.assertEqual(result["facts"]["holdout_n"], N - 1)
        self.assertFalse(result["passed"])

    def test_stress_concentration_and_fixed_threshold_cannot_be_optimized_away(self):
        base = [
            Trade(
                "BTCUSDT" if i % 2 else "ETHUSDT",
                "bull" if i % 3 else "sideways",
                START + i * 20000,
                START + i * 20000 + 14000,
                0.03,
                0.01,
                1,
                0.01,
                0.01,
                2,
            )
            for i in range(N)
        ]
        self.assertTrue(assess(base)["passed"])
        for records, test in (
            ([replace(t, cost=2) for t in base], "double_all_costs"),
            ([replace(t, turnover=2000) for t in base], "stress_execution"),
            ([replace(t, pnl=4 if t.symbol == "BTCUSDT" else -0.2) for t in base], "without_best_symbol"),
            ([replace(t, pnl=4 if i < 10 else -0.2) for i, t in enumerate(base)], "without_best_third"),
            ([replace(t, pnl=40 if i < 3 else -0.2) for i, t in enumerate(base)], "without_best_three_trades"),
            ([replace(t, uncertainty=0.022) for t in base], "higher_uncertainty_margin"),
        ):
            with self.subTest(test=test):
                checks = assess(records)
                self.assertFalse(checks["passed"])
                self.assertFalse(checks["scenarios"][test]["passed"])

    def test_failed_first_holdout_remains_failed_after_five_more_winners(self):
        path = self.copy_ledger()
        with closing(sqlite3.connect(path / "primary.sqlite")) as db, db:
            db.execute(
                """UPDATE paper_fills SET data=json_set(data,'$.uncertainty',0.024,'$.net_edge',0.006)
                          WHERE ts>=? AND ts<? AND json_extract(data,'$.action')='BUY'""",
                (START + N * 5 * 3600, START + 2 * N * 5 * 3600),
            )
        report = forward_gate(path, self.now)
        self.assertFalse(report["passed"])
        self.assertTrue(report["facts"]["prequalification"]["passed"])
        self.assertEqual(report["facts"]["holdout"]["higher_uncertainty_margin_n"], 0)
