"""Two spot legs settling a native pair in USDT. Paper fees are paid in each leg's quote currency."""

from dataclasses import dataclass
from decimal import Decimal

from ..risk.policy import (
    ONE,
    ZERO,
    cap_order_size,
    ceil_step,
    execution_price,
    floor_step,
    market_rules,
    number,
    quote_values,
    RiskLimits,
)
from .market import INTERVALS, Candle, MarketRules, Quote, verify_candle


def _currency(native, bridge, inverse):
    if inverse and bridge.startswith("USDT"):
        quote_currency = bridge[4:]
    elif not inverse and bridge.endswith("USDT"):
        quote_currency = bridge[:-4]
    else:
        raise ValueError("CONVERSION_PAIR_MISMATCH")
    if not quote_currency or quote_currency == "USDT" or not native.endswith(quote_currency):
        raise ValueError("CONVERSION_PAIR_MISMATCH")
    base = native[: -len(quote_currency)]
    if not base or base in {"USDT", quote_currency}:
        raise ValueError("CONVERSION_PAIR_LOOP")
    return quote_currency


def normalize_candles(native_bars, bridge_bars, *, inverse):
    """Keep a contiguous common suffix ending at the same final close.

    OHLC endpoints use the two reported opens and closes. The native/FX intrabar
    extrema need not be simultaneous; high and low are conservative envelope values.
    """
    if not native_bars or not bridge_bars:
        raise ValueError("CONVERSION_HISTORY_MISSING")
    _currency(native_bars[-1].symbol, bridge_bars[-1].symbol, inverse)
    interval = native_bars[-1].interval
    if interval != bridge_bars[-1].interval or native_bars[-1].ts != bridge_bars[-1].ts:
        raise ValueError("CONVERSION_HISTORY_MISALIGNED")
    first_ts = max(native_bars[0].ts, bridge_bars[0].ts)
    series = []
    for bars in (native_bars, bridge_bars):
        subset = [bar for bar in bars if bar.ts >= first_ts]
        for i, bar in enumerate(subset):
            verify_candle(bar)
            if (
                bar.symbol != bars[-1].symbol
                or bar.interval != interval
                or (i and bar.ts - subset[i - 1].ts != INTERVALS[interval])
            ):
                raise ValueError("CONVERSION_HISTORY_GAP")
        series.append(subset)
    result = []
    for native, bridge in zip(*series, strict=True):
        if native.ts != bridge.ts:
            raise ValueError("CONVERSION_HISTORY_MISALIGNED")
        if inverse:
            values = (
                native.open / bridge.open,
                native.high / bridge.low,
                native.low / bridge.high,
                native.close / bridge.close,
            )
        else:
            values = (
                native.open * bridge.open,
                native.high * bridge.high,
                native.low * bridge.low,
                native.close * bridge.close,
            )
        # The volume retains native base units; no FX turnover means this routed
        # candle supplies no evidence of two-leg execution.
        volume = native.volume if bridge.volume > 0 else 0.0
        candle = Candle(native.symbol, interval, native.ts, *values, volume)
        verify_candle(candle)
        result.append(candle)
    return result


@dataclass(frozen=True)
class RoutedFill:
    qty: Decimal
    price: Decimal
    fee: Decimal
    bridge_fee_usdt: Decimal
    cash_delta: Decimal
    legs: list
    residue: dict


@dataclass(frozen=True)
class ConversionRoute:
    native: Quote
    native_rules: MarketRules
    bridge: Quote
    bridge_rules: MarketRules
    inverse: bool
    limits: RiskLimits
    currency: str
    quote: Quote
    rules: MarketRules

    def _side(self, buy):
        bridge_buy = not buy if self.inverse else buy
        fee = number(self.limits.fee_rate)
        slip = number(self.limits.slippage)
        native_price = execution_price(
            number(self.native.ask if buy else self.native.bid), slip, number(self.native_rules.tick_size), buy
        )
        bridge_price = execution_price(
            number(self.bridge.ask if bridge_buy else self.bridge.bid),
            slip,
            number(self.bridge_rules.tick_size),
            bridge_buy,
        )
        if self.inverse:
            factor = ONE / (bridge_price * (ONE + fee if bridge_buy else ONE - fee))
        else:
            factor = bridge_price * (ONE + fee if bridge_buy else ONE - fee)
        return native_price, bridge_price, factor, bridge_buy

    def forecast_quote(self, capital, limits):
        """Bound additional FX costs for every native size passing its minimum order.

        The estimator subsequently charges native fees and slippage. Worst-case bridge
        dust is less than one bridge lot in either direction, including inverse legs.
        """
        if self.limits != limits or number(capital) < number(self.rules.min_notional):
            raise ValueError("CONVERSION_CAPITAL_OR_LIMITS")
        projections = []
        for buy in (False, True):
            native_price, _, factor, _ = self._side(buy)
            minimum = max(number(self.native_rules.min_qty), number(self.native_rules.min_notional) / native_price)
            dust_cap = number(self.bridge_rules.step_size) * (ONE if self.inverse else factor)
            raw = number(self.native.ask if buy else self.native.bid) * factor
            projections.append(raw + dust_cap / minimum if buy else raw - dust_cap / minimum)
        bid, ask = projections
        if bid <= ZERO or ask < bid:
            raise ValueError("CONVERSION_COST_EXCEEDS_POSITION")
        return Quote(
            self.quote.symbol, float(bid), float(ask), self.quote.bid_qty, self.quote.ask_qty, self.quote.ts
        )

    def minimum_sell_qty(self):
        """Smallest native sale meeting both legs' minimums after fees and lot rounding."""
        px, bp, factor, _ = self._side(False)
        native_min, step, native_notional = market_rules(self.native_rules)
        bridge_min, bstep, bridge_notional = market_rules(self.bridge_rules)
        bridge_qty = ceil_step(max(bridge_min, bridge_notional / bp), bstep)
        # Inverse routes buy USDT; the bridge lot is then a quantity in USDT.
        native_quote_needed = bridge_qty / factor if self.inverse else bridge_qty
        after_fee_price = px * (ONE - number(self.limits.fee_rate))
        return ceil_step(max(native_min, native_notional / px, native_quote_needed / after_fee_price), step)

    def fill(self, side, qty, *, max_cash=None, consumed=None):
        """Plan both legs all-or-none; concurrently consumed top-of-book is supplied by the broker."""
        if side not in {"BUY", "SELL"}:
            raise ValueError("INVALID_CONVERSION_SIDE")
        buy = side == "BUY"
        px, bp, factor, bridge_buy = self._side(buy)
        native_min, step, min_notional = market_rules(self.native_rules)
        bridge_min, bstep, bnotional = market_rules(self.bridge_rules)
        fee = number(self.limits.fee_rate)
        budget = None if max_cash is None else number(max_cash)
        consumed = {} if consumed is None else consumed
        bridge_side = "BUY" if bridge_buy else "SELL"

        def capacity(book, rules, leg_side, price):
            raw = number(book.ask_qty if leg_side == "BUY" else book.bid_qty)
            used = number(consumed.get((book.symbol, leg_side, book.ts), 0))
            if used < ZERO:
                raise ValueError("INVALID_CONSUMED_DEPTH")
            return cap_order_size(max(ZERO, raw - used), price, rules)

        cap = capacity(self.native, self.native_rules, side, px)
        bridge_cap = capacity(self.bridge, self.bridge_rules, bridge_side, bp)
        desired = floor_step(min(number(qty), cap), step)

        def amounts(base_qty):
            native_notional = base_qty * px
            strike = native_notional * (ONE + fee if buy else ONE - fee)
            ideal_bridge = strike * factor if self.inverse else strike
            bridge_qty = ceil_step(ideal_bridge, bstep) if buy else floor_step(ideal_bridge, bstep)
            usdt = bridge_qty if self.inverse else bridge_qty * factor
            available_q = bridge_qty * bp * (ONE - fee if buy else ONE + fee) if self.inverse else bridge_qty
            residue = available_q - strike if buy else strike - available_q
            return bridge_qty, usdt, residue

        def fits(base_qty):
            bridge_qty, cash, _ = amounts(base_qty)
            return bridge_qty <= bridge_cap and (not buy or budget is None or cash <= budget)

        if desired > ZERO and not fits(desired):
            # Cash debit and bridge quantity are nondecreasing in native lots.
            low, high = 0, int(desired / step)
            while low < high:
                mid = (low + high + 1) // 2
                if fits(mid * step):
                    low = mid
                else:
                    high = mid - 1
            desired = low * step
        bqty, cash, residue = amounts(desired)
        if desired < native_min or desired * px < min_notional or bqty < bridge_min or bqty * bp < bnotional:
            raise ValueError("CONVERSION_MINIMUM_OR_DEPTH")
        if cash <= ZERO or residue < ZERO:
            raise ValueError("INVALID_CONVERSION_SETTLEMENT")

        def leg(book, direction, size, price):
            total = size * price
            return {
                "symbol": book.symbol,
                "side": direction,
                "ts": book.ts,
                "qty": str(size),
                "price": str(price),
                "notional_quote": str(total),
                "fee_quote": str(total * fee),
            }

        nleg = leg(self.native, side, desired, px)
        bleg = leg(self.bridge, bridge_side, bqty, bp)
        native_fee = desired * px * fee * (ONE / bp if self.inverse else bp)
        bridge_fee = bqty * fee * (ONE if self.inverse else bp)
        gross = cash - native_fee if buy else cash + native_fee
        return RoutedFill(
            desired,
            gross / desired,
            native_fee,
            bridge_fee,
            -cash if buy else cash,
            [bleg, nleg] if buy else [nleg, bleg],
            {"currency": self.currency, "amount": str(residue)},
        )


def build_route(native_quote, native_rules, bridge_quote, bridge_rules, *, inverse, limits, now):
    currency = _currency(native_quote.symbol, bridge_quote.symbol, inverse)
    bid, ask, bid_qty, ask_qty = quote_values(native_quote, now, limits)
    bb, ba, bb_qty, ba_qty = quote_values(bridge_quote, now, limits)
    nmin, nstep, nnotional = market_rules(native_rules)
    bmin, _, bnotional = market_rules(bridge_rules)
    ntick, btick = number(native_rules.tick_size), number(bridge_rules.tick_size)
    if min(ntick, btick) <= ZERO:
        raise ValueError("CONVERSION_TICK_MISSING")
    exchange_bid, exchange_ask = (ONE / ba, ONE / bb) if inverse else (bb, ba)
    book_bid, book_ask = bid * exchange_bid, ask * exchange_ask
    if inverse:
        sell_depth, buy_depth = ba_qty * ba / bid, bb_qty * bb / ask
        bridge_usdt_min = max(bmin, bnotional / bb)
    else:
        sell_depth, buy_depth = bb_qty / bid, ba_qty / ask
        bridge_usdt_min = max(bmin * ba, bnotional)
    quote = Quote(
        native_quote.symbol,
        float(book_bid),
        float(book_ask),
        float(min(bid_qty, sell_depth)),
        float(min(ask_qty, buy_depth)),
        min(native_quote.ts, bridge_quote.ts),
    )
    rules = MarketRules(
        float(nmin),
        float(nstep),
        float(max(nnotional * exchange_ask, bridge_usdt_min)),
        float(ntick * exchange_ask),
        max_qty=native_rules.max_qty,
    )
    return ConversionRoute(
        native_quote, native_rules, bridge_quote, bridge_rules, inverse, limits, currency, quote, rules
    )
