"""Synthetic exchange feed to exercise the complete scanning and broker entry path."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.app.core.engine import Engine
from backend.app.core.scanner import select_routes
from backend.app.data.market import Candle, Listing, MarketRules, Quote


class SyntheticExchange:
    def __init__(self):
        self.now = 1795492800 + 12
        self.ruleset = MarketRules(0.00001, 0.00001, 5.0, 0.0001)
        self.growth = {"ADAUSDT": 0.002, "SOLUSDT": 0.003, "BTCEUR": 0.0028, "EURUSDT": 0.0}
        self.specs = {
            s: Listing(s, b, q, self.ruleset)
            for s, b, q in (
                ("ADAUSDT", "ADA", "USDT"),
                ("SOLUSDT", "SOL", "USDT"),
                ("BTCEUR", "BTC", "EUR"),
                ("EURUSDT", "EUR", "USDT"),
                ("BADZZZ", "BAD", "ZZZ"),
            )
        }

    def spot_listings(self):
        return self.specs

    def rules(self, symbol):
        return self.specs[symbol].rules

    def last(self, symbol):
        return 1.1 if symbol == "EURUSDT" else 100.0

    def quote(self, symbol):
        price = self.last(symbol)
        return Quote(symbol, price * 0.99995, price * 1.00005, 5000.0, 5000.0, self.now)

    def books(self):
        return {s: self.quote(s) for s in self.growth}

    def candles(self, symbol, interval, limit):
        end = self.now // 3600 * 3600
        growth = self.growth[symbol]
        data = []
        for i in range(limit):
            close = self.last(symbol) * (1 + growth) ** (i + 1 - limit)
            op = close / (1 + growth)
            data.append(
                Candle(symbol, interval, end - (limit - i) * 3600, op, close * 1.0002, op * 0.9998, close, 10000.0)
            )
        return data


class ScannerIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.feed = SyntheticExchange()
        self.engine = Engine(self.root, market=self.feed, clock=lambda: self.feed.now)

    def test_ranks_before_buy_and_protects_altcoin_after_restart(self):
        result = self.engine.cycle()
        self.assertEqual(result[0]["state"], "OK", result)
        snap = self.engine.view("primary")
        self.assertEqual(snap["status"], "ONLINE")
        self.assertEqual(snap["scanner"]["listed"], 5)
        self.assertEqual(snap["scanner"]["excluded"]["no_usdt_conversion"], 1)
        self.assertEqual(snap["scanner"]["ranking"][0]["symbol"], "SOLUSDT")
        pos = snap["portfolio"]["positions"]
        self.assertEqual([x["symbol"] for x in pos], ["SOLUSDT"])
        self.assertGreater(snap["portfolio"]["decisions"][0]["profit_probability"], 0.9)
        self.assertEqual(self.engine.view("scale")["portfolio"]["fill_count"], 1)
        self.engine = Engine(self.root, market=self.feed, clock=lambda: self.feed.now)
        self.engine.brokers["primary"].set_kill(True, now=self.feed.now)
        self.feed.now += 2
        with patch.object(self.feed, "spot_listings", side_effect=TimeoutError("catalog offline")) as catalog:
            self.engine.scanner.protect_positions()
            catalog.assert_not_called()
        self.assertIsNone(self.engine.brokers["primary"].position(None))
        self.assertIsNotNone(self.engine.brokers["scale"].position(None))

    def test_a_routed_pair_can_fill_on_both_portfolios(self):
        self.feed.specs = {k: v for k, v in self.feed.specs.items() if k in {"BTCEUR", "EURUSDT"}}
        self.engine.cycle()
        snap = self.engine.view("primary")
        self.assertEqual(snap["scanner"]["ranking"][0]["symbol"], "BTCEUR", snap["scanner"])
        for broker in self.engine.brokers.values():
            p = broker.position(None)
            self.assertIsNotNone(p, broker.snapshot()["decisions"])
            self.assertEqual(p["bridge_symbol"], "EURUSDT")
            self.assertTrue(p["requires_route"])
        restarted = Engine(self.root, market=self.feed, clock=lambda: self.feed.now)
        primary = restarted.brokers["primary"]
        primary.set_kill(True, now=self.feed.now)
        self.feed.now += 2
        with patch.object(self.feed, "spot_listings", side_effect=TimeoutError("catalog offline")):
            with patch.object(self.feed, "rules", side_effect=TimeoutError("pair offline")):
                restarted.scanner.protect_positions()
            self.assertEqual(primary.position(None)["symbol"], "BTCEUR")
            with patch.object(self.feed, "rules", wraps=self.feed.rules) as rules:
                restarted.scanner.protect_positions()
                self.assertEqual([call.args[0] for call in rules.call_args_list], ["BTCEUR", "EURUSDT"])
        self.assertIsNone(primary.position(None))
        self.assertIsNotNone(restarted.brokers["scale"].position(None))

    def test_fair_deep_scan_and_no_fills_after_window(self):
        self.engine.scanner.batch = 1
        self.feed.now += 120
        for _ in range(6):
            self.engine.cycle()
        scan = self.engine.store.scan()
        self.assertEqual(scan["checked_this_hour"], scan["eligible"])
        self.assertGreater(scan["positive_edge"], 0)
        self.assertEqual(self.engine.view("primary")["portfolio"]["fill_count"], 0)

    def test_catalog_failure_blocks_entries(self):
        self.assertEqual(self.engine.view("primary")["status"], "WAITING_FOR_DATA")
        self.engine.store.set_scan({"model": "old-model", "strategy": "old-strategy", "ranking": ["obsolete"]})
        with patch.object(self.feed, "spot_listings", side_effect=TimeoutError("fixture")):
            self.assertEqual(self.engine.cycle()[0]["state"], "DEGRADED")
        failed = self.engine.view("primary")
        self.assertEqual(failed["portfolio"]["fill_count"], 0)
        self.assertEqual(failed["status"], "DEGRADED")
        self.assertEqual(failed["scanner"]["error"], "TimeoutError")
        self.assertEqual(failed["scanner"]["attempted_at"], self.feed.now)
        self.assertNotIn("ts", failed["scanner"])
        self.assertNotIn("ranking", failed["scanner"])
        self.engine.cycle()
        recovered = self.engine.view("primary")
        self.assertEqual(recovered["status"], "ONLINE")
        self.assertNotIn("error", recovered["scanner"])
        self.feed.now += 1
        with patch.object(self.feed, "books", side_effect=TimeoutError("fixture")):
            self.engine.cycle()
        stale = self.engine.view("primary")
        self.assertEqual(stale["status"], "DEGRADED")
        self.assertEqual(stale["scanner"]["ts"], recovered["scanner"]["ts"])
        self.assertEqual(stale["scanner"]["attempted_at"], self.feed.now)

    def test_closed_stream_rolls_entire_universe_and_ranks_before_entry(self):
        from unittest.mock import Mock

        self.feed.now += 120
        self.engine.cycle()
        scanner = self.engine.scanner
        self.feed.now = self.feed.now // 3600 * 3600 + 3600 + 10
        scanner.batch = 1
        scanner.feed = Mock()
        scanner.feed.completed.side_effect = lambda symbol, ts: self.feed.candles(symbol, "1h", 1)[-1]
        # This fixture moves only the last bar. Keep the history realistic across the boundary.
        original = self.feed.candles
        with patch.object(
            self.feed,
            "candles",
            side_effect=lambda s, i, limit: (
                original(s, i, limit)
                if limit == 1
                else self.fail("Complete WebSocket update should not refetch history")
            ),
        ):
            self.engine.cycle()
        scan = self.engine.store.scan()
        self.assertEqual(scan["checked_this_hour"], scan["eligible"])
        self.assertGreater(scanner.feed.completed.call_count, 1)

    def test_currency_does_not_define_global_price_parity(self):
        pairs, skipped = select_routes(self.feed.spot_listings())
        self.assertEqual(pairs["BTCEUR"].bridge.symbol, "EURUSDT")
        self.assertNotIn("BADZZZ", pairs)
        self.assertEqual(skipped["no_usdt_conversion"], 1)
