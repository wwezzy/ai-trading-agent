"""Closed spot candles from the public WebSocket, with REST gap repair."""
from __future__ import annotations

import argparse
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import asdict
from threading import Event
from typing import Any

from .market import (
    INTERVALS, SYMBOLS, Candle, DataError, MarketUnavailable, PublicMarket,
    checked_series, parse_kline, verify_symbol,
)

log = logging.getLogger(__name__)


def closed_event(message: str | bytes, symbol: str, interval: str, now: float) -> Candle | None:
    data = json.loads(message)
    if data["e"] != "kline" or data["s"] != symbol:
        raise DataError("unexpected stream or symbol")
    if not -2 <= now - int(data["E"]) / 1000 <= 15:
        raise DataError("stale stream event")
    k = data["k"]
    if k["s"] != symbol or k["i"] != interval or type(k["x"]) is not bool:
        raise DataError("inconsistent stream metadata")
    if not k["x"]:
        return None
    bar = parse_kline(symbol, interval, [k[x] for x in ("t", "o", "h", "l", "c", "v", "T")])
    if not 0 <= now - bar.ts - INTERVALS[interval] <= 30:
        raise DataError("closed stream candle outside freshness window")
    return bar


def repair_gap(previous: Candle | None, current: Candle, market: PublicMarket) -> list[Candle]:
    if previous is None:
        return [current]
    if current.ts <= previous.ts:
        if current == previous:
            return []
        raise DataError("stream candle moved backwards or changed")
    duration = INTERVALS[current.interval]
    missing = (current.ts - previous.ts) // duration - 1
    if missing <= 0:
        return checked_series((previous, current))[1:]
    # Bootstrap afresh for longer outages. Never silently skip history.
    limit = int((time.time() - previous.ts) // duration)
    if limit > 999:
        raise DataError("gap beyond REST repair window; reload historical data")
    snapshot = market.candles(current.symbol, current.interval, max(limit, missing + 1))
    middle = [bar for bar in snapshot if previous.ts < bar.ts < current.ts]
    if current not in snapshot:
        raise DataError("stream/REST candle mismatch")
    return checked_series([previous, *middle, current])[1:]


def _connect(url: str) -> Any:
    try:
        from websockets.sync.client import connect
        from websockets.exceptions import WebSocketException
    except ImportError as exc:
        raise RuntimeError("Install websockets==17.4 to use the public stream") from exc
    try:
        return connect(url, open_timeout=8, close_timeout=2, max_size=64 * 1024, max_queue=4)
    except WebSocketException as exc:
        raise ConnectionError("WebSocket connection failed") from exc


def closed_candles(symbol: str, interval: str, *, stop: Event | None = None,
                   market: PublicMarket | None = None) -> Iterator[Candle]:
    verify_symbol(symbol)
    if interval not in INTERVALS:
        raise DataError("invalid stream interval")
    stop = stop or Event()
    market = market or PublicMarket()
    url = f"wss://data-stream.binance.vision:443/ws/{symbol.lower()}@kline_{interval}"
    previous = None
    delay = 1
    while not stop.is_set():
        try:
            with _connect(url) as ws:
                while not stop.is_set():
                    try:
                        raw = ws.recv(timeout=10)
                    except Exception as exc:
                        # ConnectionClosed, network timeout and socket failures require reconnect.
                        raise ConnectionError("WebSocket receive failed") from exc
                    bar = closed_event(raw, symbol, interval, time.time())
                    if bar is None:
                        continue
                    for recovered in repair_gap(previous, bar, market):
                        previous = recovered
                        yield recovered
                    delay = 1
        except (ConnectionError, OSError, MarketUnavailable) as exc:
            log.warning("Public stream disconnected (%s); retry in %ss", type(exc).__name__, delay)
            stop.wait(delay)
            delay = min(60, delay * 2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", choices=SYMBOLS, default="BTCUSDT")
    parser.add_argument("--interval", choices=INTERVALS, default="1m")
    parser.add_argument("--count", type=int, default=1)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    for i, bar in enumerate(closed_candles(args.symbol, args.interval), start=1):
        print(json.dumps(asdict(bar)), flush=True)
        if i >= args.count:
            break


if __name__ == "__main__":
    main()
