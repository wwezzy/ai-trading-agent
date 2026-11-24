"""Synthetic fixtures only, used for causal and failure-path regression tests."""

import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from backend.app.data.market import Candle
from backend.app.research.backtest import Assumptions, simulate
from backend.app.research.features import HORIZON, forward_returns, make_frame
from backend.app.research.models import STRATEGY_VERSION, digest, fit_model, outputs, quality
from backend.app.research.signals import FORMAT, MAX_MODEL_AGE, approved_version, get_signal


def synthetic(n=1200):
    rng = np.random.default_rng(41)
    prices = 100 * np.exp(np.cumsum(rng.normal(0.0001, 0.004, n + 1)))
    return [
        Candle(
            "BTCUSDT",
            "1h",
            i * 3600,
            float(prices[i]),
            float(max(prices[i : i + 2]) * 1.001),
            float(min(prices[i : i + 2]) * 0.999),
            float(prices[i + 1]),
            1000.0 + i % 25,
        )
        for i in range(n)
    ]


class ResearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bars = synthetic()
        cls.f = make_frame(cls.bars)
        cls.model = fit_model(cls.f, 900)

    def test_future_bars_cannot_change_features_or_training(self):
        short = make_frame(self.bars[:900])
        np.testing.assert_allclose(self.f.x[:900], short.x, equal_nan=True)
        self.assertEqual(self.model, fit_model(short, 900))
        self.assertLess(self.model["train_last"] + (HORIZON + 1) * 3600, self.model["calibration_first"])
        self.assertLess(self.model["calibration_last"] + (HORIZON + 1) * 3600, 900 * 3600)
        np.testing.assert_allclose(
            outputs(short, self.model)["p"], outputs(self.f, self.model)["p"][:900], equal_nan=True
        )

    def test_horizon_next_open_and_censored_tail(self):
        r = forward_returns(self.f)
        self.assertAlmostEqual(r[400], self.bars[405].open / self.bars[401].open - 1)
        self.assertTrue(np.isnan(r[-(HORIZON + 1) :]).all())

    def test_gap_blocks_labels_and_requires_rewarm(self):
        f = make_frame(self.bars[:500] + self.bars[501:])
        self.assertTrue(np.isnan(forward_returns(f)[499]))
        self.assertFalse(f.ok[500:590].any())
        self.assertTrue(f.ok[600])

    def test_empty_stale_mixed_and_unclosed_bars(self):
        t = self.bars[-1].ts + 3600
        for bars, now in [
            ([], t),
            (self.bars, t + 3600),
            (self.bars, t - 1),
            ([self.bars[0], replace(self.bars[1], symbol="ETHUSDT")], t),
        ]:
            with self.subTest(now=now):
                self.assertEqual(get_signal(bars, now=now)["action"], "NO_TRADE")
        self.assertEqual(get_signal(self.bars, now=t, in_position=True, entry_ts=t - 4 * 3600)["action"], "SELL")

    def test_actual_next_open_and_conservative_gap_stop(self):
        bars = [Candle("BTCUSDT", "1h", i * 3600, 100.0, 100.0, 100.0, 100.0, 20000.0) for i in range(240)]
        bars[202] = Candle("BTCUSDT", "1h", 202 * 3600, 80.0, 83.0, 77.0, 81.0, 20000.0)
        f = make_frame(bars)
        signal = np.zeros(240, dtype=bool)
        signal[200] = True
        x = simulate(f, signal, 199, 220)
        self.assertEqual(x["trades"], 1)
        trade = x["ledger"][0]
        self.assertEqual(trade["entry_ts"], 201 * 3600)
        self.assertEqual(trade["exit_ts"], 202 * 3600)
        self.assertLess(trade["price"], 80.0)
        self.assertLess(x["net_return"], 0)
        self.assertAlmostEqual(
            x["gross_return"], x["net_return"] + (x["fees"] + x["slippage"] + x["spread_cost"]) / 20
        )

    def test_minimum_and_delay_failure(self):
        signal = np.ones(len(self.bars), dtype=bool)
        for cfg in (Assumptions(min_notional=21.0), Assumptions(reject_every=1), Assumptions(participation=0)):
            result = simulate(self.f, signal, 220, 340, cfg)
            self.assertEqual(result["trades"], 0)
            self.assertGreater(result["rejected"], 0)

    def test_partial_stop_stays_latched_after_rebound(self):
        bars = [Candle("BTCUSDT", "1h", i * 3600, 100.0, 100.0, 100.0, 100.0, 100_000.0) for i in range(240)]
        bars[201] = replace(bars[201], volume=1000.0)
        bars[202] = replace(bars[202], open=98.5, low=98.5, close=100.0)
        f = make_frame(bars)
        signal = np.zeros(240, dtype=bool)
        signal[200] = True
        result = simulate(f, signal, 199, 220, Assumptions(capital=1000.0))
        self.assertEqual(result["partial_fills"], 1)
        self.assertEqual(result["ledger"][0]["exit_ts"], 203 * 3600)
        self.assertEqual(result["ledger"][0]["reason"], "gap_or_stop")
        self.assertEqual(result["terminal_quantity"], 0)

    def test_entry_gap_blocks_entry(self):
        bars = list(self.bars)
        current = bars[201]
        bars[201] = replace(current, open=200.0, high=200.0)
        f = make_frame(bars)
        signal = np.zeros(len(bars), dtype=bool)
        signal[200] = True
        result = simulate(f, signal, 199, 220)
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(result["fills"], 0)

    def test_model_output_and_tied_prior_auc(self):
        p = outputs(self.f, self.model)["p"][self.f.ok]
        np.testing.assert_allclose(p.sum(1), 1.0)
        q = quality(np.tile([0.3, 0.3, 0.4], (9, 1)), np.arange(9) % 3)
        self.assertEqual(q["classes"]["up"]["auc"], 0.5)
        self.assertAlmostEqual(sum(b["n"] for b in q["reliability"]), 9)

    def test_explicit_activation_incomplete_forged_and_expired_evidence(self):
        m = self.model
        measured = dict(
            trades=50,
            expectancy_ci=[0.01, 0.02],
            profit_factor=1.4,
            net_return=0.02,
            max_drawdown=0.04,
            terminal_quantity=0.0,
            regimes=3,
            ex_top3_pnl=1.0,
            double_cost_return=0.005,
            stressed_execution_return=0.01,
            stress_exits_complete=True,
            positive_folds=3,
        )
        evidence = dict(
            primary=measured,
            peer=measured,
            model_version=m["version"],
            strategy="trend",
            symbol="BTCUSDT",
            interval="1h",
            peer_symbol="ETHUSDT",
            test_first=900 * 3600,
            test_end=1000 * 3600,
        )
        blob = dict(
            format=FORMAT,
            symbol="BTCUSDT",
            interval="1h",
            strategy="trend",
            strategy_version=STRATEGY_VERSION,
            model=m,
            observer=m,
            status="VALIDATED",
            evidence=evidence,
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.json"

            def put(obj):
                path.write_text(json.dumps(obj | {"checksum": digest(obj)}), encoding="utf-8")

            put(blob)
            now = 1200 * 3600
            self.assertIsNotNone(approved_version(path, "trend", now=now))
            self.assertIsNone(approved_version(path, None, now=now))
            self.assertIsNone(approved_version(path, "trend", now=950 * 3600))
            self.assertIsNone(approved_version(path, "trend", now=m["trained_through"] + MAX_MODEL_AGE + 1))
            obs = get_signal(self.bars, now=now, artifact_path=path)
            self.assertEqual(obs["action"], "NO_TRADE")
            self.assertEqual(obs["forecast"]["status"], "EXPERIMENTAL")
            for update in (
                {"peer_symbol": None},
                {"model_version": "wrong"},
                {"peer": {}},
                {"primary": measured | {"expectancy_ci": [0.1, -1]}},
                {"primary": measured | {"trades": 4}},
            ):
                put(blob | {"evidence": evidence | update})
                self.assertIsNone(approved_version(path, "trend", now=now))
            corrupt = copy.deepcopy(blob)
            corrupt["model"]["weights"][0][0] += 0.5
            put(corrupt)
            self.assertIsNone(approved_version(path, "trend", now=now))
            put(blob)
            path.write_text(path.read_text().replace("1.4", "NaN", 1))
            self.assertIsNone(approved_version(path, "trend", now=now))


if __name__ == "__main__":
    unittest.main()
