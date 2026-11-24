"""Allocation, selection and risk integration with a synthetic exchange. No private network I/O."""

import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from backend.app.execution import live_runner as live
from backend.app.risk.policy import D, RiskLimits
from tests.test_spot_scanner import SyntheticExchange
from tests.test_binance_kz import Venue, broker


class LiveWorkerTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.market = SyntheticExchange()
        self.limits = RiskLimits()
        self.adapter = MagicMock()
        self.adapter.maintain.return_value = {
            "pending_orders": [],
            "open_positions": [],
            "closed_positions": [],
            "pnl_verified": True,
        }
        self.book = {
            "bid": "99.995",
            "ask": "100.005",
            "bid_qty": "100",
            "ask_qty": "100",
            "tick": ".0001",
            "step": ".00001",
            "min_qty": ".00001",
            "min_notional": "5",
            "buy_fee_rate": ".001",
            "sell_fee_rate": ".001",
            "free_usdt": "1000",
        }
        self.adapter.preflight.return_value = self.book
        self.worker = live.Worker(
            self.path, 20, self.adapter, self.market, self.limits, clock=lambda: self.market.now
        )
        self.ready = {
            "gates": [{"id": k, "passed": True} for k in live.REQUIRED_GATES],
            "facts": {"forward": {"eligible_symbols": ["SOLUSDT", "ADAUSDT"]}},
        }
        self.scan = {
            "hour": self.market.now // 3600 * 3600,
            "ts": self.market.now,
            "state": "OK",
            "strategy": live.EDGE_STRATEGY,
            "model": live.EDGE_MODEL_VERSION,
            "direct_candidates": ["BTCEUR", "BADUSDT", "SOLUSDT", "ADAUSDT"],
        }

    def test_live_selection_fresh_prediction_price_and_immutable_budget(self):
        with (
            patch.object(live, "get_live_readiness", return_value=self.ready),
            patch.object(live, "scan_snapshot", return_value=self.scan),
        ):
            self.assertEqual(self.worker.cycle(), "ORDER_RECORDED")
        args = self.adapter.buy.call_args.kwargs
        self.assertEqual(args["symbol"], "SOLUSDT")
        self.assertTrue(0 < args["max_usdt"] < 10)
        self.assertTrue(args["entry_guard"]())
        live.stop_entries(self.path)
        self.assertFalse(args["entry_guard"]())
        with self.assertRaises(ValueError):
            live.Allocation(self.path, 19)
        with self.assertRaises(ValueError):
            live.Allocation(self.path, 21)

    def test_no_private_entry_calls_when_evidence_missing(self):
        self.ready["gates"][0]["passed"] = False
        with patch.object(live, "get_live_readiness", return_value=self.ready):
            self.assertEqual(self.worker.cycle(), "INSUFFICIENT_EVIDENCE")
        self.adapter.preflight.assert_not_called()
        self.adapter.buy.assert_not_called()

    def test_qualified_strategy_flows_through_exchange_order_and_reconciled_exit(self):
        # Only the readiness evidence and remote exchange are fixtures. The forecast, risk checks,
        # production adapter, exchange filter parsing and SQLite position journal run normally.
        venue = Venue()
        venue.now = self.market.now
        self.market.growth["ABCUSDT"] = 0.003
        adapter = broker(self.path, venue)
        runner = live.Worker(self.path, 20, adapter, self.market, self.limits, clock=lambda: venue.now)
        self.ready["facts"]["forward"]["eligible_symbols"] = ["ABCUSDT"]
        self.scan["direct_candidates"] = ["ABCUSDT"]
        with (
            patch.object(live, "get_live_readiness", return_value=self.ready),
            patch.object(live, "scan_snapshot", return_value=self.scan),
            patch.object(self.market, "last", return_value=10.0),
        ):
            self.assertEqual(runner.cycle(), "ORDER_RECORDED")
            self.assertEqual([o["side"] for o in venue.posts], ["BUY"])
            live.stop_entries(self.path)
            self.assertEqual(runner.cycle(), "OPERATOR_OR_RISK_STOP")
        self.assertEqual([o["side"] for o in venue.posts], ["BUY", "SELL"])
        ledger = adapter.snapshot()
        self.assertFalse(ledger["pending_orders"] or ledger["open_positions"])
        self.assertEqual(len(ledger["closed_positions"]), 1)
        self.assertTrue(ledger["pnl_verified"])

    def test_expectancy_checks_payoff_independently_of_win_rate(self):
        bars = self.market.candles("SOLUSDT", "1h", 500)
        fake = {
            "action": "BUY",
            "profit_probability": 0.96,
            "model_version": live.EDGE_MODEL_VERSION,
            "strategy_version": live.EDGE_STRATEGY,
            "expected_net_return": -0.001,
            "uncertainty": 0.0005,
            "stop_fraction": 0.01,
            "expires_at": self.market.now + 60,
        }
        with patch.object(live, "expectancy_signal", return_value=fake):
            self.assertIsNone(live.trade_plan("SOLUSDT", bars, self.book, D("20"), self.limits, self.market.now))
            fake.update(profit_probability=0.42, expected_net_return=0.002)
            self.assertIsNotNone(
                live.trade_plan("SOLUSDT", bars, self.book, D("20"), self.limits, self.market.now)
            )

    def test_drawdown_survives_restart_and_operator_stop(self):
        risk = self.worker.allocation
        self.assertEqual(risk.mark(D("20"), self.market.now, self.limits), "")
        self.assertEqual(risk.mark(D("19.5"), self.market.now + 1, self.limits), "DAILY_LOSS")
        self.assertEqual(risk.mark(D("18"), self.market.now + 2, self.limits), "MAX_DRAWDOWN")
        live.stop_entries(self.path)
        self.assertEqual(
            live.Allocation(self.path, 20).mark(D("20"), self.market.now + 86400, self.limits), "MAX_DRAWDOWN"
        )

    def test_pause_requests_protective_exit_and_never_sells_other_inventory(self):
        self.adapter.maintain.return_value["open_positions"] = [
            {"symbol": "SOLUSDT", "qty": "0.06", "spent": "6", "proceeds": "0"}
        ]
        live.stop_entries(self.path)
        self.assertEqual(self.worker.cycle(), "OPERATOR_OR_RISK_STOP")
        self.adapter.maintain.assert_called_with(force_exit=True)
        self.adapter.buy.assert_not_called()
