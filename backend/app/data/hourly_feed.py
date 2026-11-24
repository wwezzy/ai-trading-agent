"""Recent closed UTC spot candles from Binance's market-data-only WebSocket.

Stream format: https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md
"""

from __future__ import annotations

import json
import logging
import threading
import time

from .market import Candle, DataError, parse_kline, verify_symbol

try:
    from websockets.sync.client import connect
except ImportError:
    connect = None

URL = "wss://data-stream.binance.vision:443/stream"
SHARD_SIZE = 200
log = logging.getLogger(__name__)


def _closed(raw, subscriptions, now):
    """A combined stream name, outer symbol and inner candle must name the same subscribed market."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        return None
    if "code" in data or data.get("stream") == "!serverShutdown":
        raise ConnectionError("public stream requested reconnection or rejected the subscription")
    symbol = subscriptions.get(data.get("stream"))
    event = data.get("data")
    if not symbol or not isinstance(event, dict) or event.get("e") != "kline" or event.get("s") != symbol:
        return None
    k = event.get("k")
    if not isinstance(k, dict) or k.get("x") is not True or k.get("s") != symbol or k.get("i") != "1h":
        return None
    if any(type(value) is not int for value in (event.get("E"), k.get("t"), k.get("T"))):
        return None
    # The public stream uses milliseconds. Accept only an aligned hour whose close is observable now.
    now_ms = int(now * 1000)
    if not (
        k["t"] > 0
        and k["t"] % 3600000 == 0
        and k["T"] + 1 == k["t"] + 3600000
        and 0 <= now_ms - (k["T"] + 1) <= 30000
        and k["T"] <= event["E"] <= now_ms + 2000
        and now_ms - event["E"] <= 15000
    ):
        return None
    if any(not isinstance(k.get(field), str) for field in ("o", "h", "l", "c", "v")):
        return None
    return parse_kline(symbol, "1h", [k[field] for field in ("t", "o", "h", "l", "c", "v", "T")])


class HourlyFeed:
    """A nonblocking, two-close cache. An empty result lets the caller fall back to REST."""

    def __init__(self):
        self._lock = threading.Lock()
        self._workers = {}
        self._bars = {}
        self._symbols = set()
        self._closed = False

    def update_symbols(self, symbols):
        requested = set()
        for symbol in symbols:
            try:
                verify_symbol(symbol)
            except DataError:
                continue
            requested.add(symbol)
        with self._lock:
            if self._closed or requested == self._symbols:
                return
            self._symbols = requested
            self._bars = {symbol: rows for symbol, rows in self._bars.items() if symbol in requested}
            if connect is None:
                return
            # Keep unchanged subscriptions stable as individual listings appear and disappear.
            retained = [set(group) & requested for group in self._workers]
            retained = [group for group in retained if group]
            newcomers = sorted(requested.difference(*retained))
            for group in retained:
                size = min(SHARD_SIZE - len(group), len(newcomers))
                group.update(newcomers[:size])
                del newcomers[:size]
            groups = [frozenset(group) for group in retained]
            groups.extend(frozenset(newcomers[i : i + SHARD_SIZE]) for i in range(0, len(newcomers), SHARD_SIZE))
            for group in set(self._workers) - set(groups):
                stop, _ = self._workers.pop(group)
                stop.set()
            for group in groups:
                if group in self._workers:
                    continue
                stop = threading.Event()
                worker = threading.Thread(target=self._run, args=(group, stop), name="binance-hourly", daemon=True)
                self._workers[group] = stop, worker
                worker.start()

    def completed(self, symbol, opened_ts) -> Candle | None:
        with self._lock:
            return self._bars.get(symbol, {}).get(opened_ts)

    def _remember(self, bar, stop):
        with self._lock:
            if self._closed or stop.is_set() or bar.symbol not in self._symbols:
                return
            rows = self._bars.setdefault(bar.symbol, {})
            # A changed duplicate is unusable. REST must resolve it.
            rows[bar.ts] = bar if rows.get(bar.ts, bar) == bar else None
            if len(rows) > 2:
                del rows[min(rows)]

    def _run(self, symbols, stop):
        subscriptions = {symbol.lower() + "@kline_1h": symbol for symbol in symbols}
        subscribe = json.dumps(
            {"method": "SUBSCRIBE", "params": sorted(subscriptions), "id": 1}, ensure_ascii=False
        )
        delay = 2
        while not stop.is_set():
            try:
                with connect(
                    URL, open_timeout=6, close_timeout=1, max_size=65536, max_queue=512, ping_interval=None
                ) as ws:
                    if stop.is_set():
                        return
                    ws.send(subscribe)
                    last_message = time.monotonic()
                    while not stop.is_set():
                        try:
                            raw = ws.recv(timeout=1)
                        except TimeoutError:
                            if time.monotonic() - last_message > 45:
                                raise ConnectionError("inactive market stream") from None
                            continue
                        last_message = time.monotonic()
                        try:
                            bar = _closed(raw, subscriptions, time.time())
                        except (ValueError, TypeError, KeyError):
                            continue
                        if bar is not None:
                            self._remember(bar, stop)
                            delay = 2
            except Exception as exc:
                if not stop.is_set():
                    log.info("Hourly public stream disconnected (%s); retry in %ss", type(exc).__name__, delay)
                    stop.wait(delay)
                    delay = min(60, delay * 2)

    def close(self):
        with self._lock:
            self._closed = True
            workers = list(self._workers.values())
            self._workers.clear()
            self._bars.clear()
            self._symbols.clear()
        for stop, _ in workers:
            stop.set()
        deadline = time.monotonic() + 2
        for _, thread in workers:
            thread.join(max(0.0, deadline - time.monotonic()))
