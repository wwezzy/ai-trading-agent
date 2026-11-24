"""Synthetic hourly paths for checking the probability policy and settlement chronology."""

from dataclasses import replace
from unittest.mock import patch

import numpy as np
import pytest

from backend.app.data.market import Candle, MarketRules, Quote
from backend.app.research.profit_probability import (
    EDGE_MODEL_VERSION,
    EDGE_STRATEGY,
    HISTORY,
    MODEL_VERSION,
    NEIGHBOURS,
    STRATEGY,
    ProfitHistory,
    expectancy_signal,
    probability_signal,
)
from backend.app.risk.policy import RiskLimits

LIMITS = RiskLimits()
RULES = MarketRules(0.00001, 0.00001, 5.0, 0.01)


def synthetic_path(n=600, drift=0.002):
    price = 100.0
    bars = []
    for i in range(n):
        nxt = price * (1 + drift)
        bars.append(
            Candle(
                "BTCUSDT", "1h", i * 3600, price, max(price, nxt) * 1.0005, min(price, nxt) * 0.9995, nxt, 1000.0
            )
        )
        price = nxt
    return bars


def evaluate(bars, *, gap=0.0, delay=5, in_position=False, entry_ts=None, signal=probability_signal):
    mid = bars[-1].close * (1 + gap)
    now = bars[-1].ts + 3600 + delay
    quote = Quote(bars[-1].symbol, mid * 0.9999, mid * 1.0001, 5.0, 5.0, now)
    return signal(bars, quote, RULES, now=now, limits=LIMITS, in_position=in_position, entry_ts=entry_ts)


def test_positive_completed_outcomes_buy_negative_outcomes_abstain():
    up = evaluate(synthetic_path())
    assert up["action"] == "BUY"
    assert up["profit_probability"] == 49 / 50
    assert up["sample_size"] == NEIGHBOURS
    assert up["wins"] == NEIGHBOURS
    assert up["strategy_version"] == STRATEGY and up["model_version"] == MODEL_VERSION
    assert up["expected_net_return"] > up["uncertainty"]
    assert 0 < up["stop_fraction"] < 0.1
    down = evaluate(synthetic_path(drift=-0.002))
    assert down["action"] == "NO_TRADE"
    assert down["profit_probability"] == 1 / 50
    assert down["expected_net_return"] < 0


def test_exactly_ninety_is_rejected_and_above_can_buy():
    frame = ProfitHistory(synthetic_path())
    opts = dict(spread=0.0002, tick=0.01, limits=LIMITS)
    with patch.object(frame, "realized_returns", return_value=np.array([0.01] * 44 + [-0.002] * 4)):
        assert frame.setup(550, **opts)["profit_probability"] == 0.9
        assert frame.setup(550, **opts)["action"] == "NO_TRADE"
    with patch.object(frame, "realized_returns", return_value=np.array([0.01] * 45 + [-0.002] * 3)):
        assert frame.setup(550, **opts)["action"] == "BUY"
    with patch.object(frame, "realized_returns", return_value=np.array([0.001] * 45 + [-0.05] * 3)):
        s = frame.setup(550, **opts)
        assert s["profit_probability"] == 0.92 and s["action"] == "NO_TRADE"


def test_unexpired_price_and_sufficient_information_required():
    bars = synthetic_path()
    assert evaluate(bars[:120])["profit_probability"] is None
    assert evaluate(bars[:200] + bars[201:])["reason"] == "invalid or discontinuous hourly candle series"
    assert evaluate(bars, delay=91)["action"] == "NO_TRADE"
    assert evaluate(bars, delay=-1)["profit_probability"] is None
    assert evaluate(bars, gap=0.04)["action"] == "NO_TRADE"
    assert evaluate(bars, in_position=True, entry_ts=bars[-1].ts)["action"] == "HOLD"
    assert evaluate(bars, in_position=True, entry_ts=bars[-5].ts)["action"] == "SELL"


def test_new_venue_symbol_and_unresolved_thin_history():
    bars = [replace(b, symbol="币安人生USDT") for b in synthetic_path()]
    assert evaluate(bars)["action"] == "BUY"
    assert (
        evaluate([replace(b, volume=0.0) if i % 5 == 4 else b for i, b in enumerate(bars)])["profit_probability"]
        is None
    )


def test_costs_stop_and_gap_are_reflected_in_settled_labels():
    flat = synthetic_path(110, 0.0)
    hist = ProfitHistory(flat)
    base = dict(spread=0.0002, tick=0.01, limits=LIMITS)
    normal = hist.realized_returns([40], **base)[0]
    # Explicit next-open buy and four-hour sale, including fee, tick and friction.
    buy = np.ceil(100 * 1.0001 * 1.0005 / 0.01) * 0.01
    sell = np.floor(100 * 0.9999 * 0.9995 / 0.01) * 0.01
    assert normal == pytest.approx(sell * 0.999 / (buy * 1.001) - 1)
    assert normal < 0
    assert hist.realized_returns([40], **base, entry_floor_gap=0.005)[0] < normal
    shocked = list(flat)
    shocked[42] = replace(shocked[42], open=96.0, low=95.0)
    stopped = ProfitHistory(shocked).realized_returns([40], **base)[0]
    assert stopped == pytest.approx((np.floor((96 * 0.9999 * 0.9995) / 0.01) * 0.01) * 0.999 / (buy * 1.001) - 1)
    assert np.isnan(hist.realized_returns([0, len(flat) - 5], **base)).all()


def test_prefix_and_live_window_reproduce_same_prediction_without_future_information():
    bars = synthetic_path(780)
    i = 622
    opts = dict(spread=0.0002, tick=0.01, limits=LIMITS)
    original = ProfitHistory(bars)
    replay = original.setup(i, **opts)
    prefix = ProfitHistory(bars[i - HISTORY + 1 : i + 1]).setup(HISTORY - 1, **opts)
    assert replay == prefix
    later = list(bars)
    for j in range(i + 1, len(later)):
        later[j] = replace(later[j], high=later[j].high * 5, low=later[j].low * 0.01)
    assert replay == ProfitHistory(later).setup(i, **opts)
    observed = evaluate(bars[: i + 1])
    assert observed["profit_probability"] == replay["profit_probability"]
    assert observed["expected_net_return"] == pytest.approx(replay["expected_net_return"])


def test_cross_pair_conversion_cost_is_charged_separately_from_market_spread_gate():
    history = ProfitHistory(synthetic_path())
    opts = dict(tick=0.01, limits=LIMITS)
    assert history.setup(500, spread=0.004, **opts)["profit_probability"] is None
    widened = history.setup(500, spread=0.004, market_spread=0.0002, **opts)
    native = history.setup(500, spread=0.0002, **opts)
    assert widened["profit_probability"] is not None
    assert widened["expected_net_return"] < native["expected_net_return"]


def test_expectancy_uses_signed_payoffs_and_permits_profitable_minority_of_winners():
    bars = synthetic_path()
    # 37.5% gain 2.5%, 58.3% lose 0.5%, two break even. All figures already include friction.
    outcomes = np.array([0.025] * 18 + [-0.005] * 28 + [0.0] * 2)
    with patch.object(ProfitHistory, "realized_returns", return_value=outcomes):
        buy = evaluate(bars, signal=expectancy_signal)
        assert evaluate(bars)["action"] == "NO_TRADE"
    assert buy["action"] == "BUY" and buy["sample_size"] == 48
    assert buy["strategy_version"] == EDGE_STRATEGY and buy["model_version"] == EDGE_MODEL_VERSION
    assert buy["profit_probability"] == 19 / 50 and buy["win_fraction"] == 18 / 48
    assert buy["loss_fraction"] == 28 / 48 and buy["flat_fraction"] == 2 / 48
    assert buy["mean_win_return"] == pytest.approx(0.025)
    assert buy["mean_loss_return"] == pytest.approx(-0.005)
    ev = buy["win_fraction"] * buy["mean_win_return"] + buy["loss_fraction"] * buy["mean_loss_return"]
    assert buy["expected_net_return"] == pytest.approx(ev)
    assert buy["net_edge"] == pytest.approx(ev - outcomes.std(ddof=1) / np.sqrt(48)) and buy["net_edge"] > 0
    assert buy["forecast"]["net_edge"] == buy["net_edge"]


def test_high_win_frequency_with_negative_net_expectancy_and_marginal_edge_abstain():
    frame = ProfitHistory(synthetic_path())
    opts = dict(spread=0.0002, tick=0.01, limits=LIMITS)
    for returns in (
        [0.001] * 45 + [-0.025] * 3,
        [0.0101] * 24 + [-0.01] * 24,
        [0.0] * 48,
    ):
        with patch.object(frame, "realized_returns", return_value=np.array(returns)):
            result = frame.expectancy_setup(500, **opts)
        assert result["action"] == "NO_TRADE" and result["net_edge"] <= 0
        assert result["expected_net_return"] == pytest.approx(np.mean(returns))
    with patch.object(frame, "realized_returns", return_value=np.full(47, 0.05)):
        result = frame.expectancy_setup(500, **opts)
        assert result["action"] == "NO_TRADE" and result["net_edge"] is None


def test_expectancy_ranking_distinguishes_payoffs_at_equal_win_fraction_and_replays_causally():
    bars = synthetic_path(780)
    i = 622
    frame = ProfitHistory(bars)
    opts = dict(spread=0.0002, tick=0.01, limits=LIMITS)
    observed = frame.expectancy_setup(i, **opts)
    assert observed == ProfitHistory(bars[i - HISTORY + 1 : i + 1]).expectancy_setup(HISTORY - 1, **opts)
    assert evaluate(bars[: i + 1], signal=expectancy_signal)["net_edge"] == pytest.approx(observed["net_edge"])
    scores = []
    for gain in (0.01, 0.03):
        with patch.object(frame, "realized_returns", return_value=np.array([gain] * 24 + [-0.002] * 24)):
            scores.append(frame.expectancy_setup(i, **opts)["net_edge"])
    assert 0 < scores[0] < scores[1]
