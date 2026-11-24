import json
from queue import Empty, Queue
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.data import hourly_feed
from backend.app.data.market import DataError


OPEN = 1770001200
assert OPEN % 3600 == 0


def event(symbol="BTCUSDT", ts=OPEN):
    k = dict(
        s=symbol, i="1h", t=ts * 1000, T=(ts + 3600) * 1000 - 1, x=True, o="100", h="120", l="90", c="109", v="45"
    )
    return {
        "stream": symbol.lower() + "@kline_1h",
        "data": {"e": "kline", "s": symbol, "E": (ts + 3600) * 1000, "k": k},
    }


def test_exact_stream_event_and_close_window():
    symbol = "测试USDT"
    message = event(symbol)
    subs = {message["stream"]: symbol}
    accepted = hourly_feed._closed(json.dumps(message), subs, OPEN + 3600)
    assert (accepted.symbol, accepted.ts, accepted.close) == (symbol, OPEN, 109)
    for field, value in (("i", "1m"), ("x", False), ("x", 1), ("s", "BTCUSDT"), ("t", OPEN * 1000 + 1), ("T", 0)):
        wrong = event(symbol)
        wrong["data"]["k"][field] = value
        assert hourly_feed._closed(json.dumps(wrong), subs, OPEN + 3600) is None
    assert hourly_feed._closed(json.dumps(message), {}, OPEN + 3600) is None
    for clock in (OPEN + 3599.9, OPEN + 3632):
        assert hourly_feed._closed(json.dumps(message), subs, clock) is None
    wrong = event(symbol)
    wrong["data"]["k"]["l"] = "NaN"
    with pytest.raises(DataError):
        hourly_feed._closed(json.dumps(wrong), subs, OPEN + 3600)


class Socket:
    def __init__(self):
        self.received = Queue()
        self.waiting = Event()
        self.subscriptions = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def send(self, raw):
        self.subscriptions = json.loads(raw)["params"]

    def recv(self, timeout):
        try:
            return self.received.get(timeout=0.01)
        except Empty:
            self.waiting.set()
            raise TimeoutError from None


def test_shards_preserve_subscriptions_and_keep_two_closes(monkeypatch):
    a, b = Socket(), Socket()
    now = OPEN + 3600
    monkeypatch.setattr(hourly_feed, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    with patch.object(hourly_feed, "connect", side_effect=[a, b]) as connect:
        feed = hourly_feed.HourlyFeed()
        try:
            names = ["S%04dUSDT" % n for n in range(201)]
            feed.update_symbols(names)
            assert a.waiting.wait(1) and b.waiting.wait(1)
            assert sorted([len(a.subscriptions), len(b.subscriptions)]) == [1, 200]
            assert all(call.args[0] == hourly_feed.URL for call in connect.call_args_list)
            feed.update_symbols(names[::-1])
            assert connect.call_count == 2
            market = a.subscriptions[0].split("@")[0].upper()
            for hour in range(3):
                ts = OPEN + hour * 3600
                now = ts + 3600
                a.waiting.clear()
                a.received.put(json.dumps(event(market, ts)))
                assert a.waiting.wait(1)
                assert feed.completed(market, ts).ts == ts
            assert feed.completed(market, OPEN) is None
            # A conflicting duplicate permanently invalidates that timestamp until REST repair.
            conflict = event(market, ts)
            conflict["data"]["k"]["v"] = "50"
            a.waiting.clear()
            a.received.put(json.dumps(conflict))
            assert a.waiting.wait(1)
            assert feed.completed(market, ts) is None
            feed.update_symbols([])
            assert feed.completed(market, ts - 3600) is None
        finally:
            feed.close()


def test_optional_dependency_falls_back_without_starting_threads(monkeypatch):
    monkeypatch.setattr(hourly_feed, "connect", None)
    feed = hourly_feed.HourlyFeed()
    feed.update_symbols(["BTCUSDT", "invalid/path", None])
    assert feed.completed("BTCUSDT", OPEN) is None
    assert not feed._workers
    feed.close()
