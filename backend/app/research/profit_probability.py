"""Rolling four-hour spot outcomes under the probability and net expectancy entry rules."""

import math

import numpy as np

from backend.app.risk.policy import RiskLimits, check_candle, market_rules, quote_values, valid_symbol
from .features import HORIZON, SECONDS, lag, rolling

STRATEGY = "paper-net-profit-90-v1"
MODEL_VERSION = "closed-analog-48-v1"
PROBABILITY_THRESHOLD = 0.90
EDGE_STRATEGY = "paper-net-expectancy-v2"
EDGE_MODEL_VERSION = "closed-analog-net-ev-48-v2"
HISTORY = 500
NEIGHBOURS = 48
WARMUP = 24
MAX_DISTANCE = 3.0
HOUR = SECONDS["1h"]


def _round_fills(book, tick, slip, buy):
    raw = book * (1 + slip if buy else 1 - slip)
    return (np.ceil(raw / tick) if buy else np.floor(raw / tick)) * tick


class ProfitHistory:
    """All feature windows are finite and trailing, including when called on a long replay."""

    def __init__(self, candles):
        if (
            not candles
            or not valid_symbol(candles[0].symbol)
            or any(b.interval != "1h" or b.symbol != candles[0].symbol for b in candles)
        ):
            raise ValueError("unsupported hourly candle series")
        self.symbol = candles[0].symbol
        self.ts = np.array([b.ts for b in candles], dtype=np.int64)
        self.o, high, self.low, self.close, self.volume = np.asarray(
            [(b.open, b.high, b.low, b.close, b.volume) for b in candles], dtype=float
        ).T
        if (
            any(not np.isfinite(x).all() for x in (self.o, high, self.low, self.close, self.volume))
            or (self.low <= 0).any()
            or (self.low > np.minimum(self.o, self.close)).any()
            or (high < np.maximum(self.o, self.close)).any()
            or (self.volume < 0).any()
            or (self.ts % HOUR).any()
            or (np.diff(self.ts) != HOUR).any()
        ):
            raise ValueError("invalid or discontinuous hourly candle series")
        previous = lag(self.close, 1)
        tr = np.maximum.reduce([high - self.low, abs(high - previous), abs(self.low - previous)])
        self.atr = rolling(tr, 14, np.mean)
        atr_pct = self.atr / self.close
        # A floor only stabilizes distances on extremely quiet candles.
        s = np.maximum(atr_pct, 1e-5)
        self.roc4 = self.close / lag(self.close, 4) - 1
        self.roc24 = self.close / lag(self.close, 24) - 1
        log_volume = np.log1p(self.volume)
        self.features = np.column_stack(
            (
                np.log1p(self.roc4) / (2 * s),
                np.log1p(self.roc24) / (np.sqrt(24) * s),
                np.log(s),
                log_volume - rolling(log_volume, 24, np.mean),
            )
        )

    def _stops(self, indices, limits):
        return np.clip(2 * self.atr[indices] / self.close[indices], limits.min_stop, limits.max_stop)

    def realized_returns(self, indices, *, spread, tick, limits, entry_floor_gap=None):
        """Endpoint labels for scoring. Callers fitting at t must restrict j+5 <= t.

        Conditional on a spot fill at the next open. A return is per unit cost basis after both fees.
        """
        indices = np.asarray(indices, dtype=np.int64).reshape(-1)
        result = np.full(len(indices), np.nan)
        if not math.isfinite(tick) or tick <= 0 or not math.isfinite(spread) or not 0 <= spread < 1:
            raise ValueError("invalid tick or spread")
        valid = (indices >= WARMUP) & (indices + HORIZON + 1 < len(self.ts))
        j = indices[valid]
        if not len(j):
            return result
        entry_mid = self.o[j + 1]
        if entry_floor_gap is not None:
            if not math.isfinite(entry_floor_gap) or entry_floor_gap <= -1:
                raise ValueError("invalid quoted entry gap")
            # Charge the dislocation already visible at today's quote; a favorable quote
            # cannot manufacture extra profits in the historical comparison.
            entry_mid = np.maximum(entry_mid, self.close[j] * (1 + entry_floor_gap))
        ask = entry_mid * (1 + spread / 2)
        entry = _round_fills(ask, tick, limits.slippage, True)
        stop_bid = entry * (1 - self._stops(j, limits))
        exit_bid = self.o[j + HORIZON + 1] * (1 - spread / 2)
        stopped = np.zeros(len(j), dtype=bool)
        for offset in range(1, HORIZON + 1):
            hit = ~stopped & (self.low[j + offset] * (1 - spread / 2) <= stop_bid)
            open_bid = self.o[j + offset] * (1 - spread / 2)
            exit_bid = np.where(hit, np.minimum(stop_bid, open_bid), exit_bid)
            stopped |= hit
        exit_fill = _round_fills(exit_bid, tick, limits.slippage, False)
        pnl = exit_fill * (1 - limits.fee_rate) / (entry * (1 + limits.fee_rate)) - 1
        tradable = (np.abs(ask / self.close[j] - 1) <= limits.max_gap) & (self.volume[j] > 0)
        for offset in range(1, HORIZON + 2):
            tradable &= self.volume[j + offset] > 0
        result[valid] = np.where(tradable & (exit_fill > 0), pnl, np.nan)
        return result

    def setup(self, index, *, spread, tick, limits, entry_gap=0.0, market_spread=None):
        """Original v1 probability-threshold rule for replay and already recorded decisions."""
        return self._estimate(index, spread, tick, limits, entry_gap, market_spread, use_expectancy=False)

    def expectancy_setup(self, index, *, spread, tick, limits, entry_gap=0.0, market_spread=None):
        """Rank supported setups by mean net return minus one sample standard error."""
        return self._estimate(index, spread, tick, limits, entry_gap, market_spread, use_expectancy=True)

    def _estimate(self, index, spread, tick, limits, entry_gap, market_spread, *, use_expectancy):
        if not 0 <= index < len(self.ts):
            raise IndexError("candle index outside history")
        stop = float(self._stops(index, limits)) if index >= WARMUP else limits.min_stop
        result = dict(
            action="NO_TRADE",
            reason="insufficient comparable completed setups",
            profit_probability=None,
            sample_size=0,
            wins=0,
            expected_net_return=0.0,
            uncertainty=0.0,
            stop_fraction=stop,
        )
        if use_expectancy:
            result.update(
                net_edge=None,
                win_fraction=None,
                loss_fraction=None,
                flat_fraction=None,
                mean_win_return=None,
                mean_loss_return=None,
            )
        if index < WARMUP or self.volume[index] <= 0:
            return result
        book_spread = spread if market_spread is None else market_spread
        if (
            not math.isfinite(spread)
            or not 0 <= spread < 1
            or not math.isfinite(book_spread)
            or not 0 <= book_spread <= limits.max_spread
        ):
            result["reason"] = "spread exceeds model or risk limits"
            return result
        # Work backwards in five-bar strides. Each four-hour outcome has fully settled and
        # endpoints are disjoint. The earliest feature can only read bars inside the live window.
        first = max(0, index + 1 - HISTORY) + WARMUP
        j = np.arange(index - HORIZON - 1, first - 1, -(HORIZON + 1), dtype=int)
        distances = np.linalg.norm(self.features[j] - self.features[index], axis=1)
        comparable = distances <= MAX_DISTANCE
        j = j[comparable][np.argsort(distances[comparable], kind="stable")][:NEIGHBOURS]
        outcomes = self.realized_returns(j, spread=spread, tick=tick, limits=limits, entry_floor_gap=entry_gap)
        returns = outcomes[np.isfinite(outcomes)]
        n = len(returns)
        wins = int(np.count_nonzero(returns > 0.0))
        result.update(sample_size=n, wins=wins)
        if n < NEIGHBOURS:
            return result
        probability = (wins + 1) / (n + 2)
        net = float(returns.mean())
        margin = float(returns.std(ddof=1) / np.sqrt(n))
        result.update(profit_probability=probability, expected_net_return=net, uncertainty=margin)
        if use_expectancy:
            win_returns = returns[returns > 0.0]
            loss_returns = returns[returns < 0.0]
            result.update(
                net_edge=net - margin,
                win_fraction=wins / n,
                loss_fraction=len(loss_returns) / n,
                flat_fraction=(n - wins - len(loss_returns)) / n,
                mean_win_return=float(win_returns.mean()) if wins else None,
                mean_loss_return=float(loss_returns.mean()) if len(loss_returns) else None,
            )
        if not use_expectancy and probability <= PROBABILITY_THRESHOLD:
            result["reason"] = "net profit probability at or below threshold"
        elif net <= margin:
            result["reason"] = "estimated net gain does not exceed uncertainty"
        elif use_expectancy:
            result.update(action="BUY", reason="positive net expectancy above uncertainty")
        else:
            result.update(action="BUY", reason="net profit probability above threshold")
        return result


def probability_signal(
    candles, quote, rules, *, now, limits: RiskLimits, in_position=False, entry_ts=None, market_spread=None
):
    return _signal(
        candles, quote, rules, now, limits, in_position, entry_ts, market_spread, STRATEGY, MODEL_VERSION
    )


def expectancy_signal(
    candles, quote, rules, *, now, limits: RiskLimits, in_position=False, entry_ts=None, market_spread=None
):
    return _signal(
        candles, quote, rules, now, limits, in_position, entry_ts, market_spread, EDGE_STRATEGY, EDGE_MODEL_VERSION
    )


def _signal(candles, quote, rules, now, limits, in_position, entry_ts, market_spread, strategy, model):
    signal = dict(
        action="HOLD" if in_position else "NO_TRADE",
        reason="probability estimate unavailable",
        strategy_id=strategy,
        strategy_version=strategy,
        model_version=model,
        confidence=0.0,
        expected_net_return=0.0,
        estimated_risk=0.0,
        stop_fraction=limits.min_stop,
        stop_loss=None,
        take_profit=None,
        regime="unknown",
        expires_at=now,
        uncertainty=0.0,
        profit_probability=None,
        sample_size=0,
        wins=0,
        forecast=None,
        indicators={},
        evidence_status="PAPER_EXPERIMENT",
    )
    if strategy == EDGE_STRATEGY:
        signal.update(
            net_edge=None,
            win_fraction=None,
            loss_fraction=None,
            flat_fraction=None,
            mean_win_return=None,
            mean_loss_return=None,
        )
    try:
        history = ProfitHistory(candles[-HISTORY:])
        candle = candles[-1]
        closed = candle.ts + HOUR
        check_candle(candle, quote, now)
        bid, ask, bid_qty, ask_qty = quote_values(quote, now, limits)
        market_rules(rules)
        spread = float(2 * (ask - bid) / (ask + bid))
        tick = float(rules.tick_size)
        gap = float((bid + ask) / 2) / candle.close - 1
        setup = history.expectancy_setup if strategy == EDGE_STRATEGY else history.setup
        result = setup(
            len(history.ts) - 1,
            spread=spread,
            tick=tick,
            limits=limits,
            entry_gap=gap,
            market_spread=market_spread,
        )
        signal.update(result)
        probability = result["profit_probability"]
        signal.update(
            confidence=probability if probability is not None else 0.0,
            estimated_risk=result["stop_fraction"],
            expires_at=closed + HOUR,
        )
        if len(history.ts) > WARMUP:
            signal["regime"] = "bull" if history.roc24[-1] > 0 else "bear" if history.roc24[-1] < 0 else "sideways"
            signal["indicators"] = {
                "roc4": float(history.roc4[-1]),
                "roc24": float(history.roc24[-1]),
                "atr14": float(history.atr[-1]),
                "spread": spread,
            }
        if probability is not None:
            signal["forecast"] = dict(
                profit_probability=probability,
                horizon_bars=HORIZON,
                asof=closed,
                expires_at=closed + HOUR,
                model_version=model,
                status="PAPER_ESTIMATE",
            )
            if strategy == EDGE_STRATEGY:
                signal["forecast"].update(
                    expected_net_return=result["expected_net_return"],
                    uncertainty=result["uncertainty"],
                    net_edge=result["net_edge"],
                )
        if in_position:
            expired = entry_ts is None or now >= entry_ts + HORIZON * HOUR
            signal.update(
                action="SELL" if expired else "HOLD",
                reason="holding horizon reached" if expired else "within holding horizon",
            )
        elif signal["action"] == "BUY":
            if now > closed + 90:
                signal.update(action="NO_TRADE", reason="next-open entry window passed")
            elif ask_qty <= 0 or bid_qty <= 0 or abs(float(ask) / candle.close - 1) > limits.max_gap:
                signal.update(action="NO_TRADE", reason="current quote fails liquidity or gap check")
            else:
                fill = float(_round_fills(float(ask), tick, limits.slippage, True))
                signal.update(stop_loss=fill * (1 - result["stop_fraction"]), expires_at=closed + 91)
    except (ValueError, ArithmeticError, IndexError, TypeError, AttributeError) as error:
        signal.update(
            action="HOLD" if in_position else "NO_TRADE",
            profit_probability=None,
            confidence=0.0,
            reason=str(error)[:160],
        )
    return signal
