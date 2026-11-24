"""Explicitly synthetic, private fixtures for integration. Never shipped as trained evidence."""

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.__main__ import activate, backup
from backend.app.api.server import PaperServer
from backend.app.core.engine import Engine, SYMBOLS
from backend.app.data.market import Candle, MarketRules, Quote
from backend.app.research.features import FEATURES
from backend.app.research.models import STRATEGY_VERSION, digest
from backend.app.research.signals import FORMAT


class SyntheticMarket:
    def __init__(self):
        self.now = int(time.time()) // 3600 * 3600 + 10
        self.price = 100.0
        self.fail = False

    def quote(self, symbol):
        if self.fail:
            raise TimeoutError("synthetic outage")
        return Quote(symbol, self.price - 0.01, self.price + 0.01, 1000.0, 1000.0, self.now)

    def candles(self, symbol, interval, limit):
        end = self.now // 3600 * 3600
        return [
            Candle(symbol, interval, end - (limit - i) * 3600, 100.0, 100.1, 99.9, 100.0, 1000.0)
            for i in range(limit)
        ]

    def rules(self, symbol):
        return MarketRules(0.00001, 0.00001, 5.0, 0.01)


def activation_fixture(folder, now):
    n = len(FEATURES)
    model = {
        "features": list(FEATURES),
        "mean": [0.0] * n,
        "scale": [100.0] * n,
        "weights": [[0.0, 0.0, 5.0]] + [[0.0, 0.0, 0.0] for _ in range(n)],
        "temperature": 1.0,
        "class_mean": [-0.02, 0.0, 0.025],
        "margin_by_band": [0.001] * 5,
        "horizon": 4,
        "trained_through": now - 10 * 86400,
    }
    model["version"] = "softmax-" + digest(model)[:16]
    measured = dict(
        trades=80,
        expectancy_ci=[0.001, 0.01],
        profit_factor=1.5,
        net_return=0.01,
        max_drawdown=0.02,
        terminal_quantity=0.0,
        regimes=3,
        ex_top3_pnl=0.02,
        double_cost_return=0.005,
        stressed_execution_return=0.003,
        stress_exits_complete=True,
        positive_folds=3,
    )
    evidence = dict(
        primary=measured,
        peer=measured,
        model_version=model["version"],
        strategy="ml_return",
        symbol="BTCUSDT",
        interval="1h",
        peer_symbol="ETHUSDT",
        test_first=now - 8 * 86400,
        test_end=now - 86400,
    )
    blob = dict(
        format=FORMAT,
        symbol="BTCUSDT",
        interval="1h",
        strategy="ml_return",
        strategy_version=STRATEGY_VERSION,
        model=model,
        observer=model,
        status="VALIDATED",
        evidence=evidence,
    )
    path = folder / "synthetic-test-only.json"
    path.write_text(json.dumps(blob | {"checksum": digest(blob)}))
    activate(folder, path, "ml_return")


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.market = SyntheticMarket()
        self.engine = self.start_engine()

    def start_engine(self):
        return Engine(self.folder, market=self.market, clock=lambda: self.market.now, probability_mode=False)

    def request(self, server, path, *, method="GET", body=None, headers=None):
        client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            client.request(method, path, body, headers or {})
            res = client.getresponse()
            return res.status, res.read()
        finally:
            client.close()

    def server(self):
        server = PaperServer(("127.0.0.1", 0), self.engine)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_candle_to_forecast_risk_fill_and_dashboard_then_restart_exit(self):
        activation_fixture(self.folder, self.market.now)
        self.engine = self.start_engine()
        result = self.engine.cycle()
        self.assertEqual(result[0]["decision"]["status"], "FILLED", result)
        server = self.server()
        status, body = self.request(server, "/api/status/primary")
        self.assertEqual(status, 200)
        data = json.loads(body)
        signal = data["markets"]["BTCUSDT"]["signals"]["primary"]
        self.assertEqual(signal["forecast"]["status"], "ACTIVE")
        self.assertEqual(signal["action"], "BUY")
        self.assertEqual(data["portfolio"]["fill_count"], 1)
        self.assertLess(data["portfolio"]["cash"], 20)
        self.assertGreater(data["portfolio"]["total_fees"], 0)
        self.assertGreater(self.engine.view("scale")["portfolio"]["cash"], 20)
        self.assertEqual(self.request(server, "/")[0], 200)
        self.engine.cycle()
        self.assertEqual(self.engine.view("primary")["portfolio"]["fill_count"], 1)
        self.engine.brokers["primary"].set_kill(True)
        self.engine = self.start_engine()
        self.market.now += 2
        self.engine.cycle()
        p = self.engine.view("primary")["portfolio"]
        self.assertEqual(p["positions"], [])
        self.assertEqual(p["fill_count"], 2)
        self.assertTrue(p["kill_switch"])
        self.assertEqual(p["closed_trades"], 1)
        self.assertLess(p["equity"], 20)

    def test_unapproved_artifact_and_data_downtime(self):
        result = self.engine.cycle()
        self.assertEqual([x["decision"]["action"] for x in result], ["NO_TRADE"] * len(SYMBOLS))
        self.market.fail = True
        result = self.engine.cycle()
        self.assertTrue(all(x["state"] == "DEGRADED" for x in result))
        state = self.engine.view("primary")
        self.assertEqual(state["portfolio"]["fill_count"], 0)
        self.assertEqual(state["status"], "DEGRADED")
        self.assertIn("bars", state["markets"]["BTCUSDT"])
        self.market.fail = False
        self.market.now += 30
        self.assertTrue(all(x["state"] == "OK" for x in self.engine.cycle()))

    def test_completed_monthly_observer_cannot_activate_its_own_strategy(self):
        activation_fixture(self.folder, self.market.now)
        monthly = self.folder / "research-runs/monthly/2026-10"
        monthly.mkdir(parents=True)
        (monthly / "watch.json").write_text("{}")
        (monthly / "BTCUSDT_1h_model.json").write_bytes((self.folder / "synthetic-test-only.json").read_bytes())
        (self.folder / "BTCUSDT.approval.json").unlink()
        self.engine = self.start_engine()
        self.engine.cycle()
        snap = self.engine.view("primary")
        signal = snap["markets"]["BTCUSDT"]["signals"]["primary"]
        self.assertEqual(signal["forecast"]["status"], "EXPERIMENTAL")
        self.assertEqual(signal["action"], "NO_TRADE")
        self.assertFalse(snap["active_strategies"])
        self.assertEqual(snap["portfolio"]["fill_count"], 0)

    def test_paper_only_authentication_and_account_isolation(self):
        with patch.dict(os.environ, {"TRADING_MODE": "LIVE"}), self.assertRaises(ValueError):
            self.start_engine()
        server = self.server()
        path = "/api/kill"
        data = json.dumps({"account": "primary", "enabled": True})
        self.assertEqual(self.request(server, path, method="POST", body=data)[0], 401)
        headers = {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"}
        self.assertEqual(
            self.request(
                server, path, method="POST", body=data, headers=headers | {"Origin": "https://other.invalid"}
            )[0],
            403,
        )
        self.assertEqual(self.request(server, path, method="POST", body=data, headers=headers)[0], 200)
        self.assertTrue(self.engine.view("primary")["portfolio"]["kill_switch"])
        self.assertFalse(self.engine.view("scale")["portfolio"]["kill_switch"])
        self.assertEqual(self.request(server, "/api/live")[0], 404)
        self.assertEqual(self.request(server, "/api/status/primary", headers={"Host": "invalid.example"})[0], 403)

    def test_real_account_requires_auth_and_external_cash_flows_do_not_create_profit(self):
        server = self.server()
        self.assertEqual(self.request(server, "/api/real-account")[0], 401)
        headers = {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"}
        path = "/api/real-account/import"
        csv = (
            "timestamp,kind,amount_usdt,reference\n"
            "2024-01-01T00:00:00Z,OPENING_EQUITY,20,open\n"
            "2024-01-02T10:00:00Z,DEPOSIT,90,deposit\n"
            "2024-01-03T00:00:00Z,CLOSING_EQUITY,108,close\n"
        )
        data = json.dumps({"venue": "binance_kz", "csv_text": csv, "flows_complete": True})
        self.assertEqual(self.request(server, path, method="POST", body=data)[0], 401)
        status, raw = self.request(server, path, method="POST", body=data, headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["pnl_usdt"], -2.0)
        status, raw = self.request(server, "/api/real-account", headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertIn("readiness", json.loads(raw))
        self.assertEqual(self.engine.view("primary")["portfolio"]["equity"], 20.0)

    def test_backed_up_open_position_reconciles_in_isolation(self):
        activation_fixture(self.folder, self.market.now)
        self.engine = self.start_engine()
        self.engine.cycle()
        saved = backup(self.folder, self.folder / "backups")
        restored = Engine(
            saved["backup"], market=self.market, clock=lambda: self.market.now, probability_mode=False
        )
        before = self.engine.view("primary")["portfolio"]
        after = restored.view("primary")["portfolio"]
        self.assertEqual(before["positions"], after["positions"])
        self.assertEqual(before["equity"], after["equity"])
        self.assertEqual(after["fill_count"], 1)
        self.assertFalse(restored.artifacts)
