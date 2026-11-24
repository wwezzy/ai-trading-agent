"""All prices and timestamps in this file are synthetic test fixtures."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from backend.app.execution.paper import Intent, PaperBroker
from backend.app.risk.policy import RiskLimits

T = 1728000000
S = "BTCUSDT"
ACTIVE = {(S, "1h", "trend/v1", "model/v1"), ("ETHUSDT", "1h", "trend/v1", "model/v1")}


@dataclass
class SyntheticCandle:
    symbol: str = S
    interval: str = "1h"
    ts: int = T - 3600
    open: float = 100.0
    high: float = 101.0
    low: float = 99.0
    close: float = 100.0
    volume: float = 50.0


@dataclass
class SyntheticQuote:
    symbol: str = S
    bid: float = 99.99
    ask: float = 100.01
    bid_qty: float = 2.0
    ask_qty: float = 2.0
    ts: int = T


@dataclass
class SyntheticRules:
    min_qty: float = 0.0001
    step_size: float = 0.0001
    min_notional: float = 5.0
    tick_size: float = 0.01


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "broker.sqlite"
        self.broker = PaperBroker(self.path, capital=1000, active=ACTIVE)
        self.quote = SyntheticQuote()
        self.bar = SyntheticCandle()
        self.rules = SyntheticRules()
        self.intent = Intent("BUY", "fixture signal", "trend/v1", "model/v1", 0.8, 0.012, 0.003, 0.02, T + 3599)

    def send(
        self, action="BUY", *, broker=None, quote=None, candle=None, rules=None, now=T, cycle=None, **changes
    ):
        return (broker or self.broker).process(
            candle=candle or self.bar,
            quote=quote or self.quote,
            rules=rules or self.rules,
            intent=replace(self.intent, action=action, **changes),
            now=now,
            cycle_id=cycle,
        )

    def test_broker_rechecks_approval_expiry_independently_of_the_forecast(self):
        expired = {key: T - 1 for key in ACTIVE}
        broker = PaperBroker(self.path, capital=1000, active=expired)
        self.assertEqual(self.send(broker=broker)["reason"], "STRATEGY_APPROVAL_EXPIRED")
        self.assertEqual(broker.snapshot(now=T)["fill_count"], 0)

    def test_restart_mid_bar_cannot_chase_a_next_open_signal(self):
        late = T + 91
        self.assertEqual(
            self.send(now=late, quote=replace(self.quote, ts=late))["reason"], "NEXT_OPEN_ENTRY_WINDOW_PASSED"
        )

    def test_entry_fees_depth_partial_and_persistence(self):
        out = self.send(quote=replace(self.quote, ask_qty=0.7))
        self.assertEqual(out["status"], "PARTIAL")
        self.assertEqual(out["filled_qty"], 0.7)
        p = self.broker.snapshot(now=T)
        self.assertEqual(p["positions"][0]["qty"], 0.7)
        self.assertEqual(out["fill_price"], 100.07)
        self.assertAlmostEqual(p["cash"], 1000 - 0.7 * 100.07 * 1.001)
        self.assertLess(p["equity"], 1000)
        self.assertGreater(p["total_fees"], 0)
        self.assertIsNone(p["win_rate"])
        reopened = PaperBroker(self.path, capital=1000, active=ACTIVE)
        self.assertEqual(reopened.snapshot(now=T), p)
        self.assertEqual(self.send(broker=reopened)["reason"], "DUPLICATE_ORDER")

    def test_concurrent_duplicate_submission(self):
        with ThreadPoolExecutor(max_workers=8) as tasks:
            outcomes = list(tasks.map(lambda _: self.send(cycle="same-request"), range(12)))
        self.assertTrue(all(out == outcomes[0] for out in outcomes))
        self.assertEqual(self.broker.snapshot(T)["fill_count"], 1)

    def test_small_portfolio_rejects_min_order(self):
        small = PaperBroker(self.path.parent / "tiny.db", 20, active=ACTIVE)
        out = self.send(broker=small)
        self.assertEqual(out["reason"], "MINIMUM_ORDER")
        self.assertEqual(small.snapshot(T)["cash"], 20.0)
        impossible = self.send(rules=replace(self.rules, min_qty=100))
        self.assertEqual(impossible["reason"], "MINIMUM_ORDER")

    def test_invalid_forecasts(self):
        for params in (
            {"confidence": 1.01},
            {"expected_net_return": float("nan")},
            {"uncertainty": -1},
            {"stop_fraction": 0.0001},
            {"expires_at": T},
            {"expected_net_return": 0.001},
            {"expected_net_return": float("inf")},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.send(**params)["status"], "REJECTED")
        self.assertEqual(self.broker.snapshot(T)["fill_count"], 0)

    def test_limits_require_finite_bounded_values(self):
        for params in (
            {"risk_per_trade": 0.011},
            {"slippage": 1},
            {"daily_loss": float("nan")},
            {"quote_age_seconds": -1},
        ):
            with self.assertRaises(ValueError):
                RiskLimits(**params)
        with self.assertRaisesRegex(ValueError, "CONFIGURATION_MISMATCH"):
            PaperBroker(self.path, capital=1001)

    def test_protected_broker_even_with_fabricated_buy(self):
        noauth = PaperBroker(self.path, capital=1000)
        self.assertEqual(self.send(broker=noauth)["reason"], "STRATEGY_NOT_ACTIVE")
        self.assertEqual(self.send(strategy_version="unknown")["reason"], "STRATEGY_NOT_ACTIVE")
        self.assertEqual(self.send(action="SELL")["reason"], "NO_POSITION")
        with self.assertRaises(TypeError):
            Intent(action="BUY", risk_per_trade=1)
        self.assertEqual(self.broker.snapshot(T)["fill_count"], 0)

    def test_bad_or_missing_data(self):
        for q in (
            replace(self.quote, ts=T - 16),
            replace(self.quote, ts=T + 1),
            replace(self.quote, bid=-1),
            replace(self.quote, bid=float("nan")),
            replace(self.quote, ask=99),
            replace(self.quote, ask_qty=float("inf")),
            replace(self.quote, symbol="FUTURES"),
            replace(self.quote, ask_qty=0.000001),
        ):
            with self.subTest(quote=q):
                self.assertEqual(self.send(quote=q)["status"], "REJECTED")
        for bar in (
            replace(self.bar, ts=T),
            replace(self.bar, ts=T - 7200),
            replace(self.bar, high=1),
            replace(self.bar, symbol="ETHUSDT"),
        ):
            self.assertEqual(self.send(candle=bar)["status"], "REJECTED")
        out = self.broker.process(candle=None, quote=None, rules=None, intent=self.intent, now=T)
        self.assertEqual(out["status"], "REJECTED")
        self.assertEqual(self.broker.snapshot(T)["fill_count"], 0)

    def test_spread_price_gap_limit_prices_and_exposure(self):
        self.assertEqual(self.send(quote=replace(self.quote, bid=96))["reason"], "EXCESSIVE_SPREAD")
        self.assertEqual(self.send(quote=replace(self.quote, bid=103, ask=103.02))["reason"], "PRICE_GAP")
        self.assertEqual(self.send(limit_price=100.0)["reason"], "LIMIT_NOT_MARKETABLE")
        self.assertEqual(self.send(limit_price=101.001)["reason"], "INVALID_LIMIT_PRICE")
        self.assertIn(self.send(limit_price=101.0)["status"], {"PARTIAL", "FILLED"})
        self.assertEqual(self.broker.snapshot(T)["trades"][0]["order_type"], "LIMIT_IOC")
        self.assertLessEqual(self.broker.snapshot(T)["exposure"], 0.5)
        self.assertEqual(
            self.send(candle=replace(self.bar, symbol="ETHUSDT"), quote=replace(self.quote, symbol="ETHUSDT"))[
                "reason"
            ],
            "MAX_POSITIONS",
        )

    def test_gap_through_stop_and_independent_kill_switch(self):
        self.send()
        stop = self.broker.snapshot(T)["positions"][0]["stop_loss"]
        q = replace(self.quote, ts=T + 1, bid=95.0, ask=95.1)
        err = self.broker.protect(replace(q, ts=T - 20), self.rules, T + 1)
        self.assertEqual(err["reason"], "STALE_QUOTE")
        out = self.broker.protect(q, self.rules, T + 1)
        self.assertEqual(out["reason"], "STOP_LOSS")
        self.assertLess(out["fill_price"], stop)
        self.assertEqual(self.broker.snapshot(T + 1)["positions"], [])
        self.broker.set_kill(True, now=T + 2)
        self.assertTrue(PaperBroker(self.path, 1000).snapshot(T + 2)["kill_switch"])
        self.assertEqual(
            self.send(
                now=T + 3,
                quote=replace(self.quote, ts=T + 3),
                candle=replace(self.bar, symbol="ETHUSDT"),
            )["reason"],
            "CANDLE_MISMATCH",
        )

    def test_kill_liquidates_on_fresh_quote_after_restart_even_without_model(self):
        self.send()
        self.broker.set_kill(True, T)
        other = PaperBroker(self.path, 1000)
        q = replace(self.quote, ts=T + 16)
        out = other.protect(q, self.rules, T + 16)
        self.assertEqual(out["action"], "EMERGENCY_STOP")
        self.assertEqual(other.snapshot(T + 16)["positions"], [])
        self.assertEqual(
            self.send(
                broker=other,
                quote=replace(q, symbol="ETHUSDT"),
                candle=replace(self.bar, symbol="ETHUSDT"),
                now=T + 16,
            )["reason"],
            "KILL_SWITCH",
        )

    def test_repeated_quote_does_not_consume_depth_twice(self):
        self.send()
        self.broker.set_kill(True, T)
        q = replace(self.quote, bid_qty=0.6, ts=T + 1)
        self.assertEqual(self.broker.protect(q, self.rules, T + 1)["status"], "PARTIAL")
        remaining = self.broker.snapshot(T + 1)["positions"][0]["qty"]
        self.broker.protect(q, self.rules, T + 1)
        self.assertEqual(self.broker.snapshot(T + 1)["positions"][0]["qty"], remaining)
        self.broker.protect(replace(q, ts=T + 2, bid_qty=3.0), self.rules, T + 2)
        self.assertEqual(self.broker.snapshot(T + 2)["closed_trades"], 1)

    def test_reconciliation_detects_inconsistent_ledger(self):
        self.send()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as con:
            con.execute("UPDATE paper_state SET data=json_set(data,'$.cash','0')")
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_FAILED"):
            self.send()
        with self.assertRaisesRegex(ValueError, "RECONCILIATION_FAILED"):
            PaperBroker(self.path, 1000)

    def test_atomic_rollback_on_storage_failure(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as con:
            con.execute(
                "CREATE TRIGGER abort_fill BEFORE INSERT ON paper_fills BEGIN SELECT RAISE(ABORT,'test failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.send()
        snap = self.broker.snapshot(T)
        self.assertEqual(snap["cash"], 1000)
        self.assertEqual(snap["positions"], [])

    def test_api_circuit_and_cooldown_expiry(self):
        for _ in range(3):
            self.broker.record_failure("fixture timeout", T)
        self.assertEqual(self.send()["reason"], "API_CIRCUIT_OPEN")
        out = self.send(quote=replace(self.quote, ts=T + 301), now=T + 301)
        self.assertEqual(out["reason"], "NEXT_OPEN_ENTRY_WINDOW_PASSED")
        out = self.send(quote=replace(self.quote, ts=T + 3600), now=T + 3600,
                        candle=replace(self.bar, ts=T), expires_at=T + 7199)
        self.assertIn(out["status"], {"FILLED", "PARTIAL"})

    def test_utc_daily_weekly_limits_and_drawdown(self):
        for key, gap, reason in (
            ("day", 88.0, "DAILY_LOSS_LIMIT"),
            ("week", 75.0, "WEEKLY_LOSS_LIMIT"),
            ("dd", 55.0, "MAX_DRAWDOWN"),
        ):
            with self.subTest(key=key):
                limits = RiskLimits(daily_loss=0.5 if key != "day" else 0.02)
                b = PaperBroker(self.path.parent / (key + ".db"), 1000, active=ACTIVE, limits=limits)
                self.send(broker=b)
                out = b.protect(replace(self.quote, bid=gap, ask=gap + 0.01, ts=T + 1), self.rules, T + 1)
                self.assertEqual(out["reason"], reason)
                t = T + 3600
                reason2 = self.send(
                    broker=b,
                    now=t,
                    quote=replace(self.quote, ts=t),
                    candle=replace(self.bar, ts=T),
                    expires_at=t + 100,
                )["reason"]
                self.assertEqual(reason2, reason)

    def test_loss_streak_cooldown_and_no_martingale(self):
        for i in range(3):
            t = T + i * 3600
            q = replace(self.quote, ts=t)
            c = replace(self.bar, ts=t - 3600)
            self.send(broker=self.broker, quote=q, candle=c, now=t, expires_at=t + 3500)
            out = self.send("SELL", quote=replace(q, ts=t + 10), candle=c, now=t + 10, expires_at=t + 3500)
            self.assertEqual(out["status"], "FILLED")
        t = T + 10800
        out = self.send(
            quote=replace(self.quote, ts=t), candle=replace(self.bar, ts=t - 3600), now=t, expires_at=t + 3500
        )
        self.assertEqual(out["reason"], "LOSS_STREAK_COOLDOWN")
        self.assertEqual(self.broker.snapshot(t)["closed_trades"], 3)

    def test_invalid_inputs_cannot_override_protection(self):
        self.send()
        q = replace(self.quote, bid=97.0, ask=97.1, ts=T + 1)
        out = self.broker.process(
            quote=q,
            candle=None,
            rules=self.rules,
            intent=Intent("BUY", expected_net_return=float("nan")),
            now=T + 1,
        )
        self.assertEqual(out["reason"], "STOP_LOSS")
        self.assertEqual(self.broker.snapshot(T + 1)["positions"], [])

    def test_horizon_exit_after_restart_without_forecast_or_approval(self):
        self.send()
        b = PaperBroker(self.path, 1000)
        t = T + 4 * 3600
        before = b.protect(replace(self.quote, ts=t - 1), self.rules, t - 1)
        self.assertEqual(before["action"], "HOLD")
        out = b.protect(replace(self.quote, ts=t), self.rules, t)
        self.assertEqual(out["reason"], "HOLDING_HORIZON")
        self.assertEqual(b.snapshot(t)["positions"], [])

    def test_actual_costs_can_veto_an_apparently_profitable_signal(self):
        out = self.send(
            quote=replace(self.quote, bid=99.9, ask=100.1), expected_net_return=0.004, uncertainty=0.003
        )
        self.assertEqual(out["reason"], "INSUFFICIENT_NET_EDGE_AT_QUOTE")
        self.assertLess(out["expected_net_return"], 0.003)

    def test_symbol_failure_count_survives_healthy_peer(self):
        for i in range(3):
            self.broker.record_failure("fixture timeout", T + i, symbol=S)
            self.send(
                "NO_TRADE",
                quote=replace(self.quote, symbol="ETHUSDT", ts=T + i),
                candle=replace(self.bar, symbol="ETHUSDT"),
                now=T + i,
            )
        self.assertEqual(self.send(quote=replace(self.quote, ts=T + 3), now=T + 3)["reason"], "API_CIRCUIT_OPEN")

    def test_stale_portfolio_mark_and_daily_backfill(self):
        self.send()
        snap = self.broker.snapshot(T)
        self.broker.protect(self.quote, self.rules, T + 20)
        self.broker.protect(replace(self.quote, symbol="ETHUSDT", ts=T + 21), self.rules, T + 21)
        self.assertEqual(snap["equity_history"], self.broker.snapshot(T + 21)["equity_history"])
        self.assertEqual(self.broker.position(S), snap["positions"][0])
        with closing(sqlite3.connect(self.path, isolation_level=None)) as con:
            con.execute("DROP TABLE paper_daily")
        restored = PaperBroker(self.path, 1000)
        with closing(sqlite3.connect(self.path)) as con:
            daily = con.execute("SELECT ts,equity FROM paper_daily").fetchall()
        self.assertEqual(daily, [(T, snap["equity"])])
        self.assertEqual(restored.position(S), snap["positions"][0])

    def test_utc_loss_latch_survives_rebound_after_partial_exit(self):
        self.send()
        q = replace(self.quote, bid=88.0, ask=88.01, bid_qty=0.1, ts=T + 1)
        partial = self.broker.protect(q, self.rules, T + 1)
        self.assertEqual(partial["reason"], "DAILY_LOSS_LIMIT")
        self.assertEqual(partial["status"], "PARTIAL")
        rebound = replace(self.quote, bid=103.0, ask=103.01, ts=T + 2)
        self.broker.protect(rebound, self.rules, T + 2)
        self.assertGreater(self.broker.snapshot(T + 2)["equity"], 1000.0)
        peer = self.send(
            now=T + 2,
            candle=replace(self.bar, symbol="ETHUSDT"),
            quote=replace(self.quote, symbol="ETHUSDT", ts=T + 2),
        )
        self.assertEqual(peer["reason"], "DAILY_LOSS_LIMIT")

    def test_overexposure_after_appreciation_reduces_position(self):
        self.send()
        q = replace(self.quote, bid=600.0, ask=600.01, ts=T + 1)
        out = self.broker.protect(q, self.rules, T + 1)
        self.assertEqual(out["reason"], "MAX_EXPOSURE")
        self.assertIsNone(self.broker.position(S))


if __name__ == "__main__":
    unittest.main()
