"""Allocation, selection and risk integration with a synthetic exchange. No private network I/O."""

import tempfile
import sqlite3
from contextlib import closing
from dataclasses import replace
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
            self.assertTrue(self.adapter.buy.call_args.kwargs["entry_guard"]())
        args = self.adapter.buy.call_args.kwargs
        self.assertEqual(args["symbol"], "SOLUSDT")
        self.assertTrue(0 < args["max_usdt"] < 10)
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

    def test_owner_signal_two_losses_can_be_followed_by_a_fresh_order(self):
        venue = Venue()
        venue.now = self.market.now
        self.market.growth["ABCUSDT"] = 0.003
        state = self.path / "owner"
        exchange = broker(state, venue)
        worker = live.Worker(
            state,
            "21.34",
            exchange,
            self.market,
            self.limits,
            clock=lambda: venue.now,
            entry_policy=live.OWNER_SIGNAL,
            funding_kzt=12300,
            daily_ceiling_kzt=6150,
        )
        self.ready["gates"] = [{"id": k, "passed": k in {"venue", "execution"}} for k in live.REQUIRED_GATES]
        self.scan["direct_candidates"] = ["ABCUSDT"]
        with (
            patch.object(live, "get_live_readiness", return_value=self.ready),
            patch.object(live, "scan_snapshot", return_value=self.scan),
            patch.object(self.market, "last", return_value=10.0),
        ):
            self.assertEqual(worker.cycle(), "ORDER_RECORDED")
            for _ in range(2):
                venue.now = self.market.now = venue.now + 4 * 3600 + 150
                self.assertEqual(worker.cycle(), "AWAITING_NEXT_OPEN")
                closed = exchange.snapshot()
                results = [D(row["net_pnl_usdt"]) for row in closed["closed_positions"]]
                self.assertTrue(all(pnl < 0 for pnl in results))
                self.assertEqual(D(closed["realized_net_usdt"]), sum(results))
                venue.now = self.market.now = (venue.now // 3600 + 1) * 3600 + 3
                self.scan.update(hour=venue.now // 3600 * 3600, ts=venue.now)
                self.assertEqual(worker.cycle(), "ORDER_RECORDED")
        self.assertEqual([order["side"] for order in venue.posts], ["BUY", "SELL", "BUY", "SELL", "BUY"])
        purchases = [D(order["quantity"]) for order in venue.posts if order["side"] == "BUY"]
        self.assertEqual(purchases, sorted(purchases, reverse=True))
        self.assertFalse(live.qualified(self.ready))
        self.assertEqual(live.read_auto_session(state)["entry_policy"], live.OWNER_SIGNAL)

    def test_realized_sum_reconciles_net_cost_and_proceeds_as_decimal(self):
        exchange = broker(self.path, Venue())
        # The ledger stores final proceeds after sell fees and acquisition cost including buy fees.
        with closing(sqlite3.connect(exchange.db_path)) as db, db:
            db.executemany(
                """INSERT INTO positions(id,symbol,status,spent,proceeds,stop_fraction,exit_at,closed_at)
                   VALUES(?,'ABCUSDT','CLOSED','10.01',?,'0.01',1,1)""",
                [("one", "5.01"), ("two", "5.01"), ("three", "11.01")],
            )
        self.assertEqual(D(exchange.snapshot()["realized_net_usdt"]), D("-9"))
        with closing(sqlite3.connect(exchange.db_path)) as db, db:
            db.execute("UPDATE positions SET proceeds='20.01' WHERE id='three'")
        self.assertEqual(D(exchange.snapshot()["realized_net_usdt"]), D("0"))
        with closing(sqlite3.connect(exchange.db_path)) as db, db:
            db.execute("UPDATE positions SET priced=0 WHERE id='three'")
        self.assertIsNone(exchange.snapshot()["realized_net_usdt"])
        self.assertEqual(
            live.Worker(self.path, 20, exchange, self.market, self.limits).cycle(), "UNVALUED_COMMISSION"
        )

    def test_process_retries_stays_singleton_and_stops_cleanly(self):
        delays = []
        observed = []
        now = self.market.now

        def wait(delay):
            delays.append(delay)
            if delay:
                observed.append(live.read_auto_session(self.path, now=now))
                with self.assertRaisesRegex(RuntimeError, "эксклюзивный"):
                    self.worker.run(sleep=lambda _: self.fail("second worker must not trade"))
            if len(delays) >= 3:
                live.stop_entries(self.path)

        empty = self.adapter.maintain.return_value
        self.adapter.snapshot.return_value = empty
        self.adapter.maintain.side_effect = [TimeoutError("unavailable"), empty, empty]
        with patch.object(live, "get_live_readiness", return_value={"gates": [], "facts": {}}):
            self.worker.run(sleep=wait)
        self.assertEqual(delays, [0, 6, 4])
        self.assertTrue(all(snapshot["running"] for snapshot in observed))
        self.assertEqual(observed[-1]["status"], "RETRY_TimeoutError")
        status = live.read_auto_session(self.path, now=now)
        self.assertFalse(status["running"])
        self.assertEqual(status["last_cycle"], now)
        self.assertEqual(status["status"], "OPERATOR_OR_RISK_STOP")
        self.adapter.buy.assert_not_called()

    def test_receipt_basis_is_fixed_and_daily_hard_limit_latches(self):
        state = self.path / "funded"
        state.mkdir()
        receipt = dict(funding_kzt="12300", daily_ceiling_kzt="6150")
        alloc = live.Allocation(state, "21.34", **receipt)
        now = self.market.now
        # Isolate the owner's absolute ceiling from the stricter normal percentage guardrails.
        limits = replace(self.limits, daily_loss=1, weekly_loss=1, drawdown=1)
        self.assertEqual(alloc.mark(D("21.34"), now, limits), "")
        self.assertEqual(alloc.mark(D("10.680"), now + 1, limits), "")
        self.assertEqual(alloc.mark(D("10.67"), now + 2, limits), "DAILY_LOSS")
        self.assertEqual(
            live.Allocation(state, "21.3400", **receipt).mark(D("20"), now + 3, limits),
            "DAILY_LOSS",
        )
        self.assertEqual(alloc.mark(D("20"), now + 86400, limits), "")
        summary = live.read_auto_session(state, now=now + 86400)
        self.assertEqual((summary["funding_kzt"], summary["daily_ceiling_kzt"]), ("12300", "6150"))
        self.assertEqual(D(summary["daily_ceiling_usdt"]), D("10.67"))
        with self.assertRaises(ValueError):
            live.Allocation(state, "21.35", **receipt)
        with self.assertRaises(ValueError):
            live.Allocation(self.path, 20, **receipt)
        for change in (
            {"daily_ceiling_kzt": "7000"},
            {"funding_kzt": "13000"},
            {"entry_policy": live.OWNER_SIGNAL},
        ):
            with self.assertRaises(ValueError):
                live.Allocation(state, "21.34", **(receipt | change))

    def test_expired_heartbeat_does_not_report_process_running(self):
        self.worker.allocation.heartbeat(self.market.now, True, "NO_TRADE")
        status = live.read_auto_session(self.path, now=self.market.now + 121)
        self.assertFalse(status["running"])
        self.assertEqual(status["status"], "HEARTBEAT_STALE")

    def test_owner_signal_resume_only_removes_operator_pause(self):
        state = self.path / "owner"
        state.mkdir()
        alloc = live.Allocation(
            state, 21, funding_kzt=12500, daily_ceiling_kzt=3800, entry_policy=live.OWNER_SIGNAL
        )
        live.stop_entries(state)
        with patch.object(live, "get_live_readiness", return_value={"gates": [], "facts": {}}):
            self.assertEqual(live.main(["--state", str(state), "resume"]), 0)
            self.assertEqual(alloc.mark(D("21"), self.market.now, self.limits), "")
            self.assertEqual(alloc.mark(D("14"), self.market.now + 1, self.limits), "MAX_DRAWDOWN")
            self.assertEqual(live.main(["--state", str(state), "resume"]), 2)
        self.assertEqual(alloc.mark(D("21"), self.market.now + 86400, self.limits), "MAX_DRAWDOWN")

    def test_legacy_session_migrates_without_changing_its_policy_or_budget(self):
        with closing(sqlite3.connect(self.worker.allocation.path)) as db, db:
            db.execute("DROP TABLE allocation_policy")
            db.execute("DROP TABLE worker")
        legacy = live.read_auto_session(self.path)
        self.assertEqual((legacy["entry_policy"], legacy["capital_usdt"]), (live.QUALIFIED, "20"))
        with self.assertRaises(ValueError):
            live.Allocation(
                self.path, 20, funding_kzt=12000, daily_ceiling_kzt=3000, entry_policy=live.OWNER_SIGNAL
            )
        self.assertEqual(live.Allocation(self.path, 20).budget, D("20"))

    def test_start_on_signal_requires_receipt_and_respects_scan_and_venue(self):
        with self.assertRaises(SystemExit):
            live.main(["--state", str(self.path), "run", "--capital-usdt", "20", "--start-on-signal"])
        state = self.path / "receipt"
        state.mkdir()
        with self.assertRaises(ValueError):
            live.Allocation(state, 12, funding_kzt=300, daily_ceiling_kzt=301)
        worker = live.Worker(
            state,
            12,
            self.adapter,
            self.market,
            self.limits,
            clock=lambda: self.market.now,
            funding_kzt=300,
            daily_ceiling_kzt=100,
            entry_policy=live.OWNER_SIGNAL,
        )
        with patch.object(live, "get_live_readiness", return_value=self.ready):
            with patch.object(live, "scan_snapshot", return_value=self.scan | {"state": "DEGRADED"}):
                self.assertEqual(worker.cycle(), "WAITING_FOR_SCAN")
            self.ready["gates"] = [{"id": "venue", "passed": False}, {"id": "execution", "passed": True}]
            with patch.object(live, "scan_snapshot", return_value=self.scan):
                self.assertEqual(worker.cycle(), "NO_TRADE")
        self.adapter.buy.assert_not_called()

    def test_owner_fixed_money_ceiling_is_independent_of_profits_and_rollovers(self):
        state = self.path / "authorized"
        state.mkdir()
        receipt = dict(funding_kzt=14940, daily_ceiling_kzt=2988, entry_policy=live.OWNER_SIGNAL)
        now = self.market.now
        allocation = live.Allocation(state, 24, **receipt)
        self.assertEqual(live.read_auto_session(state)["daily_loss_limit_usdt"], "4.8")
        # The receipt cap is an absolute amount. A daily loss above the legacy 2% is permitted.
        for value in ("24", "23.30", "22.48", "31.50"):
            self.assertEqual(allocation.mark(D(value), now, self.limits), "")
        self.assertEqual(allocation.mark(D("26.701"), now + 86400, self.limits), "")
        # Exactly 4.8 off the peak. The permanent stop wins even when other limits also trigger.
        self.assertEqual(allocation.mark(D("26.70"), now + 86400 + 1, self.limits), "MAX_DRAWDOWN")
        reopened = live.Allocation(state, 24, **receipt)
        self.assertEqual(reopened.mark(D("80"), now + 8 * 86400, self.limits), "MAX_DRAWDOWN")

    def test_gains_do_not_increase_authorized_position_sizing(self):
        state = self.path / "cash"
        state.mkdir()
        worker = live.Worker(
            state,
            24,
            self.adapter,
            self.market,
            self.limits,
            clock=lambda: self.market.now,
            funding_kzt=14940,
            daily_ceiling_kzt=2988,
            entry_policy=live.OWNER_SIGNAL,
        )
        self.adapter.maintain.return_value["closed_positions"] = [
            {"closed_at": self.market.now - 7200, "net_pnl_usdt": "26.50"}
        ]
        self.scan["direct_candidates"] = ["SOLUSDT"]
        with (
            patch.object(live, "get_live_readiness", return_value=self.ready),
            patch.object(live, "scan_snapshot", return_value=self.scan),
            patch.object(live, "trade_plan", wraps=live.trade_plan) as size,
        ):
            self.assertEqual(worker.cycle(), "ORDER_RECORDED")
        self.assertEqual(size.call_args.args[3], D("24"))
        self.assertLessEqual(self.adapter.buy.call_args.kwargs["max_usdt"], D("24"))

    def test_cli_explicit_early_policy_uses_only_injected_credential_factory(self):
        state = self.path / "cli"
        state.mkdir()
        factory = MagicMock(return_value=self.adapter)
        args = [
            "--state",
            str(state),
            "run",
            "--funded-usdt",
            "24.5",
            "--funding-kzt",
            "12400",
            "--daily-ceiling-kzt",
            "1984",
        ]
        with (
            patch.object(live, "get_live_readiness", return_value={"gates": [], "facts": {}}),
            patch.object(live.Worker, "run", autospec=True) as run,
        ):
            self.assertEqual(live.main(args, adapter_factory=factory), 2)
            factory.assert_not_called()
            self.assertEqual(live.main([*args, "--start-on-signal"], adapter_factory=factory), 0)
            factory.assert_called_once_with(state.resolve())
            self.assertEqual(run.call_args.args[0].entry_policy, live.OWNER_SIGNAL)
        self.assertEqual(live.read_auto_session(state)["daily_ceiling_usdt"], "3.92")
