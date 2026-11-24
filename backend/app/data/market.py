"""Keyless Binance spot data. Times throughout this module are UTC Unix seconds."""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


INTERVALS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
SYMBOLS = ("BTCUSDT", "ETHUSDT")
FIELDS = ("symbol", "interval", "ts", "open", "high", "low", "close", "volume")


class DataError(ValueError):
    """Incomplete, stale or internally inconsistent market observation."""


class MarketUnavailable(RuntimeError):
    """The public venue could not return reliable data."""


class RateLimited(MarketUnavailable):
    """The venue requires backoff."""


@dataclass(frozen=True, slots=True)
class Candle:
    symbol: str
    interval: str
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    bid_qty: float
    ask_qty: float
    ts: int


@dataclass(frozen=True, slots=True)
class MarketRules:
    min_qty: float
    step_size: float
    min_notional: float
    tick_size: float = 0.0
    max_qty: float | None = None
    max_notional: float | None = None


def verify_symbol(symbol: str) -> None:
    if (
        not isinstance(symbol, str)
        or not 4 <= len(symbol) <= 56
        or not symbol.isalnum()
        or symbol != symbol.upper()
    ):
        raise DataError("unsupported spot symbol")


def verify_candle(candle: Candle) -> None:
    verify_symbol(candle.symbol)
    period = INTERVALS.get(candle.interval)
    if not period or type(candle.ts) is not int or candle.ts <= 0 or candle.ts % period:
        raise DataError("invalid interval or unaligned candle time")
    prices = (candle.open, candle.high, candle.low, candle.close)
    if not all(math.isfinite(p) and p > 0 for p in prices):
        raise DataError("non-positive or non-finite price")
    if not (candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high):
        raise DataError("OHLC ordering")
    if not math.isfinite(candle.volume) or candle.volume < 0:
        raise DataError("invalid volume")


def checked_series(candles: Iterable[Candle]) -> list[Candle]:
    """Collapse identical repeats. Reject bad order, conflicts, mixed series and gaps."""
    out: list[Candle] = []
    for bar in candles:
        verify_candle(bar)
        if out:
            prev = out[-1]
            if bar == prev:
                continue
            if (bar.symbol, bar.interval) != (prev.symbol, prev.interval):
                raise DataError("mixed series")
            if bar.ts != prev.ts + INTERVALS[bar.interval]:
                raise DataError(f"gap, overlap or conflicting duplicate at {bar.ts}")
        out.append(bar)
    if not out:
        raise DataError("missing market data")
    return out


def parse_kline(symbol: str, interval: str, row: list[Any]) -> Candle:
    """Binance REST uses ms; spot bulk files from January 2025 use microseconds."""
    try:
        start, end = int(row[0]), int(row[6])
        scale = 1_000_000 if start >= 100_000_000_000_000 else 1_000
        if start % scale or end + 1 != start + INTERVALS[interval] * scale:
            raise DataError("invalid raw candle boundaries")
        bar = Candle(symbol, interval, start // scale, *(float(x) for x in row[1:6]))
        verify_candle(bar)
        return bar
    except (IndexError, TypeError, KeyError, OverflowError, ValueError) as exc:
        raise DataError("malformed kline") from exc


def verify_quote(quote: Quote) -> None:
    verify_symbol(quote.symbol)
    values = (quote.bid, quote.ask, quote.bid_qty, quote.ask_qty, quote.ts)
    if not all(math.isfinite(v) and v > 0 for v in values) or quote.ask <= quote.bid:
        raise DataError("invalid top of book")


class PublicMarket:
    """Read-only REST adapter with fixed paths, no credentials and per-instance throttling."""

    REST = "https://data-api.binance.vision/api/v3/"

    def __init__(self, *, timeout: float = 8.0, min_request_interval: float = 0.35) -> None:
        self.timeout = timeout
        self.spacing = min_request_interval
        self._lock = threading.Lock()
        self._next = 0.0

    def _request(self, path: str, **params: str | int) -> Any:
        url = self.REST + path + "?" + urlencode(params)
        cap = 20_000_000 if path == "exchangeInfo" and "symbol" not in params else 3_000_000
        request = Request(url, headers={"User-Agent": "ai-trading-agent/1", "Cache-Control": "no-cache"})
        for attempt in range(3):
            with self._lock:
                delay = self._next - time.monotonic()
                if delay > 10:
                    raise RateLimited("venue backoff in progress")
                if delay > 0:
                    time.sleep(delay)
                self._next = time.monotonic() + self.spacing
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    date = response.headers.get("Date")
                    if date:
                        age = (datetime.now(UTC) - parsedate_to_datetime(date)).total_seconds()
                        max_age = 5 if path in ("ticker/bookTicker", "depth") else 30
                        if not -5 <= age <= max_age:
                            raise DataError("stale or future HTTP response time")
                    raw = response.read(cap + 1)
                if len(raw) > cap:
                    raise DataError("oversized market response")
                return json.loads(raw)
            except HTTPError as exc:
                if exc.code in (418, 429):
                    try:
                        wait = max(1.0, float(exc.headers.get("Retry-After", 60)))
                    except (ValueError, TypeError):
                        wait = 60.0
                    with self._lock:
                        self._next = max(self._next, time.monotonic() + wait)
                    raise RateLimited(f"venue rate limit {exc.code}") from exc
                if exc.code < 500 or attempt == 2:
                    raise MarketUnavailable(f"venue HTTP {exc.code}") from exc
            except (URLError, OSError, TimeoutError) as exc:
                if attempt == 2:
                    raise MarketUnavailable("venue network failure") from exc
            time.sleep(0.5 * 2**attempt)
        raise MarketUnavailable("venue unavailable")

    def candles(self, symbol: str, interval: str, limit: int = 500) -> list[Candle]:
        verify_symbol(symbol)
        if interval not in INTERVALS or type(limit) is not int or not 1 <= limit <= 999:
            raise DataError("unsupported interval or limit")
        rows = self._request("klines", symbol=symbol, interval=interval, limit=limit + 1)
        now = int(time.time())
        duration = INTERVALS[interval]
        parsed = checked_series(parse_kline(symbol, interval, row) for row in rows)
        closed = [bar for bar in parsed if bar.ts + duration <= now]
        if not closed or now - (closed[-1].ts + duration) >= duration + 10:
            raise DataError("latest closed candle is stale or missing")
        if len(closed) < limit:
            raise DataError("incomplete candle history")
        return closed[-limit:]

    def quote(self, symbol: str) -> Quote:
        verify_symbol(symbol)
        started = time.monotonic()
        row = self._request("ticker/bookTicker", symbol=symbol)
        if time.monotonic() - started > 5:
            raise DataError("top of book response exceeded freshness budget")
        if row["symbol"] != symbol:
            raise DataError("quote symbol mismatch")
        quote = Quote(
            symbol,
            float(row["bidPrice"]),
            float(row["askPrice"]),
            float(row["bidQty"]),
            float(row["askQty"]),
            int(time.time()),
        )
        verify_quote(quote)
        return quote

    def depth(self, symbol: str, limit: int = 5) -> dict[str, Any]:
        verify_symbol(symbol)
        if limit not in (5, 10, 20, 50, 100):
            raise DataError("unsupported depth")
        row = self._request("depth", symbol=symbol, limit=limit)
        bids = [(float(p), float(q)) for p, q in row["bids"]]
        asks = [(float(p), float(q)) for p, q in row["asks"]]
        for side, reverse in ((bids, True), (asks, False)):
            prices = [p for p, q in side]
            if (
                not side
                or any(not math.isfinite(x) or x <= 0 for level in side for x in level)
                or prices != sorted(set(prices), reverse=reverse)
            ):
                raise DataError("invalid book levels")
        if bids[0][0] >= asks[0][0]:
            raise DataError("crossed book")
        return {"update_id": int(row["lastUpdateId"]), "ts": int(time.time()), "bids": bids, "asks": asks}

    def rules(self, symbol: str) -> MarketRules:
        verify_symbol(symbol)
        rows = self._request("exchangeInfo", symbol=symbol)["symbols"]
        if len(rows) != 1:
            raise DataError("unexpected exchange info")
        return self.rules_from_row(symbol, rows[0])

    @staticmethod
    def rules_from_row(symbol: str, row: dict) -> MarketRules:
        if (
            row["symbol"] != symbol
            or row["status"] != "TRADING"
            or not row["isSpotTradingAllowed"]
            or "MARKET" not in row["orderTypes"]
        ):
            raise DataError("spot market unavailable")
        filters = {f["filterType"]: f for f in row["filters"]}
        lot = filters["LOT_SIZE"]
        market_lot = filters.get("MARKET_LOT_SIZE", {})
        notionals = [float(filters[key]["minNotional"]) for key in ("NOTIONAL", "MIN_NOTIONAL") if key in filters]
        if not notionals:
            raise DataError("missing notional rules")
        steps = [float(f.get("stepSize", 0)) for f in (lot, market_lot)]
        # The supported symbols have one effective step. Remain conservative if that changes.
        if min(steps) > 0 and steps[0] != steps[1]:
            raise DataError("incompatible lot steps")
        maxima = [float(f["maxQty"]) for f in (lot, market_lot) if float(f.get("maxQty", 0)) > 0]
        notional_cap = filters.get("NOTIONAL", {})
        maximum = float(notional_cap.get("maxNotional", 0))
        rules = MarketRules(
            max(float(lot["minQty"]), float(market_lot.get("minQty", 0))),
            max(steps),
            max(notionals),
            float(filters["PRICE_FILTER"]["tickSize"]),
            min(maxima, default=None),
            maximum or None,
        )
        if not all(
            math.isfinite(x) and x > 0
            for x in (rules.min_qty, rules.step_size, rules.min_notional, rules.tick_size)
        ):
            raise DataError("invalid lot or notional rules")
        return rules

    def spot_listings(self) -> dict[str, "Listing"]:
        rows = self._request("exchangeInfo", symbolStatus="TRADING", showPermissionSets="false")["symbols"]
        result = {}
        for row in rows:
            try:
                symbol = row["symbol"]
                verify_symbol(symbol)
                base, quote = row["baseAsset"], row["quoteAsset"]
                if base + quote != symbol or not base or not quote:
                    continue
                result[symbol] = Listing(symbol, base, quote, self.rules_from_row(symbol, row))
            except (DataError, KeyError, TypeError, ValueError):
                continue
        if not result:
            raise DataError("no eligible spot instruments")
        return result

    def books(self) -> dict[str, Quote]:
        started = time.monotonic()
        rows = self._request("ticker/bookTicker")
        received = int(time.time())
        if time.monotonic() - started > 5:
            raise DataError("bulk book snapshot is stale")
        result = {}
        for row in rows:
            try:
                q = Quote(
                    row["symbol"],
                    float(row["bidPrice"]),
                    float(row["askPrice"]),
                    float(row["bidQty"]),
                    float(row["askQty"]),
                    received,
                )
                verify_quote(q)
                result[q.symbol] = q
            except (DataError, KeyError, TypeError, ValueError):
                continue
        if not result:
            raise DataError("empty spot book")
        return result


@dataclass(frozen=True, slots=True)
class Listing:
    symbol: str
    base: str
    quote: str
    rules: MarketRules
