"""Deterministic spot-market policy. This module has no model, network or storage dependencies."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any

D = Decimal
ZERO = D("0")
ONE = D("1")
PROFIT_PROBABILITY_FLOOR = D("0.90")
LEGACY_PROBABILITY_VERSION = ("paper-net-profit-90-v1", "closed-analog-48-v1")
EXPECTED_VALUE_VERSION = ("paper-net-expectancy-v2", "closed-analog-net-ev-48-v2")
SYMBOLS = frozenset({"BTCUSDT", "ETHUSDT"})
INTERVALS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def number(value: Any) -> Decimal:
    try:
        result = D(str(value))
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise ValueError("INVALID_NUMBER") from exc
    if not result.is_finite() or (result and abs(result.adjusted()) > 25):
        raise ValueError("INVALID_NUMBER")
    return result


@dataclass(frozen=True)
class RiskLimits:
    risk_per_trade: float = 0.005
    max_exposure: float = 0.50
    daily_loss: float = 0.02
    weekly_loss: float = 0.04
    drawdown: float = 0.08
    consecutive_losses: int = 3
    cooldown_seconds: int = 86400
    quote_age_seconds: int = 15
    failure_limit: int = 3
    failure_pause_seconds: int = 300
    max_spread: float = 0.003
    max_gap: float = 0.02
    fee_rate: float = 0.001
    slippage: float = 0.0005
    min_stop: float = 0.01
    max_stop: float = 0.05

    def __post_init__(self):
        for attr in (
            "risk_per_trade",
            "max_exposure",
            "daily_loss",
            "weekly_loss",
            "drawdown",
            "max_spread",
            "max_gap",
            "min_stop",
            "max_stop",
        ):
            if not ZERO < number(getattr(self, attr)) <= ONE:
                raise ValueError("INVALID_RISK_LIMIT")
        for attr in (
            "consecutive_losses",
            "cooldown_seconds",
            "quote_age_seconds",
            "failure_limit",
            "failure_pause_seconds",
        ):
            val = getattr(self, attr)
            if type(val) is not int or val < 1:
                raise ValueError("INVALID_RISK_LIMIT")
        if (
            number(self.risk_per_trade) > D("0.01")
            or self.min_stop > self.max_stop
            or not ZERO <= number(self.fee_rate) < D("0.1")
            or not ZERO <= number(self.slippage) < D("0.1")
        ):
            raise ValueError("INVALID_RISK_LIMIT")


@dataclass(frozen=True)
class Intent:
    action: str = "NO_TRADE"
    reason: str = ""
    strategy_version: str = ""
    model_version: str = ""
    confidence: float = 0.0
    expected_net_return: float = 0.0
    uncertainty: float = 0.0
    stop_fraction: float = 0.02
    expires_at: int = 0
    limit_price: float | None = None
    take_profit: float | None = None
    profit_probability: float | None = None
    entry_regime: str | None = None


def probability(value: Any) -> Decimal | None:
    """Return a finite, unit-scale numeric probability suitable for an exact threshold check."""
    if type(value) not in (float, int, Decimal):
        return None
    result = D(str(value)) if type(value) is float else D(value)
    return result if result.is_finite() and ZERO <= result <= ONE else None


def net_return_margin(expected: Any, uncertainty: Any) -> Decimal:
    if any(type(v) not in (int, float, Decimal) for v in (expected, uncertainty)):
        raise ValueError("INVALID_NET_FORECAST")
    expected, uncertainty = number(expected), number(uncertainty)
    if uncertainty < ZERO:
        raise ValueError("INVALID_NET_FORECAST")
    return expected - uncertainty


def valid_symbol(symbol: Any) -> bool:
    return isinstance(symbol, str) and 2 <= len(symbol) <= 80 and symbol.isalnum()


def quote_values(quote: Any, now: int, limits: RiskLimits) -> tuple:
    if not valid_symbol(getattr(quote, "symbol", None)):
        raise ValueError("UNKNOWN_SYMBOL")
    bid, ask, bid_qty, ask_qty = (number(getattr(quote, k, None)) for k in ("bid", "ask", "bid_qty", "ask_qty"))
    ts = number(getattr(quote, "ts", None))
    if bid <= 0 or ask < bid or min(bid_qty, ask_qty) < 0:
        raise ValueError("INVALID_QUOTE")
    if ts > now or now - ts > limits.quote_age_seconds:
        raise ValueError("STALE_QUOTE")
    return bid, ask, bid_qty, ask_qty


def market_rules(rules: Any) -> tuple:
    minimum, step, notional = (number(getattr(rules, k, None)) for k in ("min_qty", "step_size", "min_notional"))
    if step <= 0 or minimum <= 0 or notional <= 0:
        raise ValueError("INVALID_MARKET_RULES")
    return minimum, step, notional


def floor_step(amount: Decimal, step: Decimal) -> Decimal:
    return (amount / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_step(amount: Decimal, step: Decimal) -> Decimal:
    return (amount / step).to_integral_value(rounding=ROUND_CEILING) * step


def sell_without_dust(held: Decimal, offered: Decimal, minimum: Decimal, step: Decimal) -> Decimal:
    """Cap a partial sale so a valid lot remains at the current executable price."""
    tradable = floor_step(held, step)
    if offered == tradable or offered <= ZERO:
        return offered
    if tradable - offered >= minimum:
        return offered
    adjusted = tradable - minimum
    if adjusted < minimum:
        raise ValueError("PARTIAL_EXIT_WOULD_LEAVE_DUST")
    return adjusted


def cap_order_size(qty: Decimal, price: Decimal, rules: Any) -> Decimal:
    for field in ("max_qty", "max_notional"):
        value = getattr(rules, field, None)
        if value is not None:
            limit = number(value)
            if limit <= ZERO:
                raise ValueError("INVALID_MARKET_RULES")
            qty = min(qty, limit if field == "max_qty" else limit / price)
    return qty


def execution_price(book: Decimal, slip: Decimal, tick: Decimal, buy: bool) -> Decimal:
    raw = book * (ONE + slip if buy else ONE - slip)
    if tick < ZERO:
        raise ValueError("INVALID_MARKET_RULES")
    if tick:
        raw = (raw / tick).to_integral_value(rounding=ROUND_CEILING if buy else ROUND_FLOOR) * tick
    if raw <= ZERO:
        raise ValueError("INVALID_EXECUTION_PRICE")
    return raw


def check_candle(candle: Any, quote: Any, now: int) -> None:
    if candle.symbol != quote.symbol or candle.interval not in INTERVALS:
        raise ValueError("CANDLE_MISMATCH")
    ts = number(candle.ts)
    duration = INTERVALS[candle.interval]
    if ts % duration or not ts + duration <= quote.ts <= now < ts + 2 * duration:
        raise ValueError("STALE_OR_UNCLOSED_CANDLE")
    low, high, op, close, volume = map(number, (candle.low, candle.high, candle.open, candle.close, candle.volume))
    if low <= 0 or high < max(op, close) or low > min(op, close) or volume < 0:
        raise ValueError("INVALID_CANDLE")


def check_intent(intent: Intent, candle: Any, now: int) -> None:
    values = tuple(
        map(number, (intent.confidence, intent.expected_net_return, intent.uncertainty, intent.expires_at))
    )
    confidence, expected, uncertainty, expires = values
    if not ZERO <= confidence <= ONE or uncertainty < 0:
        raise ValueError("INVALID_FORECAST")
    if not now < expires <= candle.ts + 2 * INTERVALS[candle.interval]:
        raise ValueError("SIGNAL_EXPIRED")
    if intent.action == "BUY" and expected <= uncertainty:
        raise ValueError("INSUFFICIENT_NET_EDGE")


def entry_size(
    equity: Decimal,
    cash: Decimal,
    bid: Decimal,
    ask: Decimal,
    stop: Decimal,
    limit: RiskLimits,
    reference_close: Decimal,
    tick: Decimal = ZERO,
) -> tuple:
    fee, slip = number(limit.fee_rate), number(limit.slippage)
    spread = (ask - bid) / ((ask + bid) / 2)
    if spread > number(limit.max_spread):
        raise ValueError("EXCESSIVE_SPREAD")
    if abs(ask / reference_close - ONE) > number(limit.max_gap):
        raise ValueError("PRICE_GAP")
    if not number(limit.min_stop) <= stop <= number(limit.max_stop):
        raise ValueError("INVALID_STOP")
    price = execution_price(ask, slip, tick, True)
    cost = (price / ask - ONE) + (ONE - execution_price(bid, slip, tick, False) / bid)
    loss_per_unit = ask * (stop + 2 * fee + cost + spread)
    exposure = number(limit.max_exposure)
    # Exposure is measured on equity marked to the executable bid after entry fees.
    post_fill_denominator = bid + exposure * (price * (ONE + fee) - bid)
    qty = min(
        equity * number(limit.risk_per_trade) / loss_per_unit,
        equity * exposure / max(price, post_fill_denominator),
        cash / (price * (ONE + fee)),
    )
    return price, qty
