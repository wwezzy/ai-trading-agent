"""Synthetic two-leg spot books. None of these prices are market observations."""

from dataclasses import replace
from decimal import Decimal
import unittest

from backend.app.data.conversion import build_route, normalize_candles
from backend.app.data.market import Candle, MarketRules, Quote
from backend.app.risk.policy import RiskLimits


D = Decimal
NOW = 3600 * 500000


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.native = Quote("ALPHABTC", 0.0099, 0.0101, 1000, 1000, NOW)
        self.nrules = MarketRules(0.01, 0.01, 0.001, 0.00001)
        self.limits = RiskLimits()

    def route(self, inverse=False, *, bridge=None, brules=None, native=None, nrules=None):
        if inverse:
            default_book = Quote("USDTBTC", 0.00001998, 0.00002002, 100000, 100000, NOW)
            default_rules = MarketRules(0.01, 0.01, 0.0001, 0.00000001)
        else:
            default_book = Quote("BTCUSDT", 49950.0, 50050.0, 5.0, 5.0, NOW)
            default_rules = MarketRules(0.00001, 0.00001, 5.0, 0.01)
        return build_route(
            native or self.native,
            nrules or self.nrules,
            bridge or default_book,
            brules or default_rules,
            inverse=inverse,
            limits=self.limits,
            now=NOW,
        )

    def test_two_leg_settlement_both_orientations_and_fee_ledger(self):
        for inv in (False, True):
            route = self.route(inv)
            for side in ("BUY", "SELL"):
                with self.subTest(inverse=inv, side=side):
                    f = route.fill(side, D("1.234"))
                    self.assertEqual(f.qty, D("1.23"))
                    native = next(x for x in f.legs if x["symbol"] == self.native.symbol)
                    bridge = next(x for x in f.legs if x["symbol"] != self.native.symbol)
                    bridge_amount = D(bridge["qty"])
                    native_value = D(native["notional_quote"])
                    native_fee = D(native["fee_quote"])
                    bridge_value = D(bridge["notional_quote"])
                    bridge_fee = D(bridge["fee_quote"])
                    bridge_price = D(bridge["price"])
                    dust = D(f.residue["amount"])
                    self.assertEqual(f.residue["currency"], "BTC")
                    self.assertGreaterEqual(dust, 0)
                    self.assertTrue(f.bridge_fee_usdt > 0 and f.fee > 0)
                    if side == "BUY":
                        self.assertIs(f.legs[0], bridge)
                        self.assertTrue(f.cash_delta < 0)
                        self.assertEqual(-f.cash_delta, bridge_amount if inv else bridge_value + bridge_fee)
                        btc_obtained = bridge_value - bridge_fee if inv else bridge_amount
                        self.assertEqual(btc_obtained, native_value + native_fee + dust)
                        self.assertAlmostEqual(-f.cash_delta, f.qty * f.price + f.fee, places=20)
                    else:
                        self.assertIs(f.legs[0], native)
                        self.assertTrue(f.cash_delta > 0)
                        self.assertEqual(f.cash_delta, bridge_amount if inv else bridge_value - bridge_fee)
                        btc_spent = bridge_value + bridge_fee if inv else bridge_amount
                        self.assertEqual(native_value - native_fee, btc_spent + dust)
                        self.assertAlmostEqual(f.cash_delta, f.qty * f.price - f.fee, places=20)
                    self.assertEqual(f.bridge_fee_usdt, bridge_fee / bridge_price if inv else bridge_fee)
            self.assertLess(route.fill("SELL", 1).cash_delta, -route.fill("BUY", 1).cash_delta)

    def test_exact_cash_depth_limits_and_consumed_bridge_quote(self):
        route = self.route()
        first = route.fill("BUY", 3, max_cash=300)
        self.assertLessEqual(-first.cash_delta, 300)
        self.assertLess(first.qty, 3)
        self.assertEqual(first.qty % D(".01"), 0)
        with self.assertRaises(ValueError):
            route.fill("BUY", 1, max_cash=1)
        for inv in (True, False):
            route = self.route(inv)
            side = "SELL" if inv else "BUY"
            qty = route.bridge.bid_qty if inv else route.bridge.ask_qty
            with self.assertRaises(ValueError):
                route.fill("BUY", 1, consumed={(route.bridge.symbol, side, NOW): D(str(qty))})
        limited = self.route(brules=MarketRules(0.00001, 0.00001, 5.0, 0.01, max_notional=250))
        self.assertLessEqual(D(limited.fill("BUY", 2).legs[0]["notional_quote"]), 250)
        limited = self.route(nrules=replace(self.nrules, max_qty=0.25))
        self.assertEqual(limited.fill("SELL", 2).qty, D(".25"))

    def test_forecast_accounts_for_fx_fees_rounding_and_dust(self):
        for inv in (False, True):
            route = self.route(inv)
            forecast = route.forecast_quote(1000, self.limits)
            self.assertLess(forecast.bid, route.quote.bid)
            self.assertGreater(forecast.ask, route.quote.ask)
            # Dollar prices are derived from BTC conversion, never from USD=BTC parity.
            self.assertGreater(route.quote.ask, 500)
            self.assertLess(route.quote.bid, 500)
            with self.assertRaises(ValueError):
                route.forecast_quote(0.001, self.limits)

    def test_stale_mismatched_or_reused_leg_rejected(self):
        with self.assertRaisesRegex(ValueError, "STALE_QUOTE"):
            self.route(native=replace(self.native, ts=NOW - 300))
        with self.assertRaisesRegex(ValueError, "PAIR_MISMATCH"):
            self.route(bridge=Quote("ETHUSDT", 100.0, 101.0, 1.0, 1.0, NOW))
        with self.assertRaisesRegex(ValueError, "PAIR_LOOP"):
            self.route(native=replace(self.native, symbol="USDTBTC"))

    def test_minimum_sell_lot_passes_filters_on_both_legs_after_fees_and_rounding(self):
        for inverse, bridge_rules in (
            (False, MarketRules(0.00001, 0.00001, 113.0, 0.01)),
            (True, MarketRules(0.01, 0.01, 0.002124, 0.00000001)),
        ):
            with self.subTest(inverse=inverse):
                route = self.route(inverse, brules=bridge_rules)
                minimum = route.minimum_sell_qty()
                self.assertEqual(route.fill("SELL", minimum).qty, minimum)
                with self.assertRaisesRegex(ValueError, "CONVERSION_MINIMUM"):
                    route.fill("SELL", minimum - D(str(route.native_rules.step_size)))

    def test_normalized_ohlc_respects_extrema_and_timestamps(self):
        native = [Candle("ALPHABTC", "1h", NOW + i * 3600, 2.0, 4.0, 1.0, 3.0, 5.0) for i in range(4)]
        for inv in (False, True):
            fx = [Candle("USDTBTC" if inv else "BTCUSDT", "1h", b.ts, 20.0, 40.0, 10.0, 30.0, 9.0) for b in native]
            result = normalize_candles(native[1:], fx, inverse=inv)
            self.assertEqual(len(result), 3)
            last = result[-1]
            self.assertEqual(
                (last.open, last.high, last.low, last.close, last.volume),
                (0.1, 0.4, 0.025, 0.1, 5.0) if inv else (40.0, 160.0, 10.0, 90.0, 5.0),
            )
            with self.assertRaisesRegex(ValueError, "MISALIGNED"):
                normalize_candles(native, fx[:-1], inverse=inv)
            with self.assertRaisesRegex(ValueError, "GAP"):
                normalize_candles(native, fx[:1] + fx[2:], inverse=inv)


if __name__ == "__main__":
    unittest.main()
