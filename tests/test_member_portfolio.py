import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from backend.app.data.market import Quote
from backend.app.members.portfolio import MarketPrices, PortfolioConflict, PortfolioService


class MemoryStore:
    def __init__(self):
        self.records = {"auth:user:" + uid: "{}" for uid in ("alice", "bob", "a")}
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            return self.records.get(key)

    def cas_portfolio(self, uid, expected, value):
        key = "member:portfolio:" + uid
        with self.lock:
            if "auth:user:" + uid not in self.records or self.records.get(key) != expected:
                return False
            self.records[key] = value
            return True


class Prices:
    def __init__(self, **quotes):
        self.quotes = quotes
        self.requests = 0

    def snapshot(self):
        self.requests += 1
        return self.quotes


NOW = 1_800_000_001


def quote(symbol, bid, stamp=NOW):
    return Quote(symbol, bid, bid + 1, 10, 10, stamp)


def position(asset="BTC", quantity="0.25", cost="80", revision=0):
    return {"asset": asset, "quantity": quantity, "average_cost_usdt": cost, "revision": revision}


def test_user_owns_only_their_holdings_and_cost_basis():
    store = MemoryStore()
    quotes = Prices(BTCUSDT=quote("BTCUSDT", 100), ETHUSDT=quote("ETHUSDT", 8))
    service = PortfolioService(store, quotes, clock=lambda: NOW)
    empty = service.view("alice")
    assert not empty["positions"] and empty["totals"]["complete"] and quotes.requests == 0
    a = service.upsert("alice", position())
    assert a["totals"]["pnl_usdt"] == "5" and a["totals"]["return_pct"] == "25"
    b = service.upsert("bob", position(cost="120"))
    assert b["totals"]["pnl_usdt"] == "-5"
    a = service.upsert("alice", position("ETH", "3.125", "9", 1))
    assert a["totals"]["cost_usdt"] == "48.125" and a["totals"]["value_usdt"] == "50"
    assert [p["weight_pct"] for p in a["positions"]] == ["50", "50"]
    assert a["totals"]["pnl_usdt"] == "1.875"
    assert service.view("bob")["positions"][0]["average_cost_usdt"] == "120"
    with pytest.raises(ValueError):
        service.upsert("bob", {**position(revision=1), "user_id": "alice"})
    with pytest.raises(ValueError):
        service.remove("bob", {"asset": "ETH", "revision": 1})
    service.remove("alice", {"asset": "BTC", "revision": 2})
    assert [p["asset"] for p in service.view("alice")["positions"]] == ["ETH"]
    assert service.view("bob") == b


def test_optimistic_lock_rejects_stale_or_concurrent_writes():
    class ConcurrentStore(MemoryStore):
        def __init__(self):
            super().__init__()
            self.barrier = threading.Barrier(2)

        def cas_portfolio(self, uid, expected, value):
            self.barrier.wait(timeout=3)
            return super().cas_portfolio(uid, expected, value)

    service = PortfolioService(ConcurrentStore(), Prices(), clock=lambda: NOW)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(service.upsert, "alice", position(asset)) for asset in ("BTC", "ETH")]
    assert sum(f.exception() is None for f in writers) == 1
    assert sum(isinstance(f.exception(), PortfolioConflict) for f in writers) == 1
    saved = service.view("alice")
    assert len(saved["positions"]) == 1 and saved["revision"] == 1
    with pytest.raises(PortfolioConflict):
        service.remove("alice", {"asset": saved["positions"][0]["asset"], "revision": 0})


def test_first_edit_cannot_recreate_portfolio_during_account_closure():
    class ClosingStore(MemoryStore):
        def cas_portfolio(self, uid, expected, value):
            self.records.pop("auth:user:" + uid)
            return super().cas_portfolio(uid, expected, value)

    store = ClosingStore()
    service = PortfolioService(store, Prices(), clock=lambda: NOW)
    with pytest.raises(PortfolioConflict):
        service.upsert("alice", position())
    assert store.get("member:portfolio:alice") is None


def test_no_stale_price_counts_toward_complete_totals():
    quotes = Prices(BTCUSDT=quote("BTCUSDT", 100, NOW - 121))
    service = PortfolioService(MemoryStore(), quotes, clock=lambda: NOW)
    service.upsert("alice", position("USDT", "10.01", "1"))
    assert quotes.requests == 0
    service.upsert("alice", position(revision=1))
    view = service.upsert("alice", position("OTHER", "1", "0", 2))
    btc, other, cash = view["positions"]
    assert btc["quote_status"] == "stale" and btc["price_usdt"] == "100" and btc["value_usdt"] is None
    assert other["quote_status"] == "unavailable" and other["quote_as_of"] is None
    assert cash["value_usdt"] == "10.01" and cash["weight_pct"] is None
    assert view["totals"] == {
        "cost_usdt": "30.01",
        "value_usdt": None,
        "pnl_usdt": None,
        "return_pct": None,
        "priced_value_usdt": "10.01",
        "priced_positions": 1,
        "total_positions": 3,
        "complete": False,
    }
    quotes.quotes.update(BTCUSDT=quote("BTCUSDT", 101), OTHERUSDT=quote("OTHERUSDT", 1))
    view = service.view("alice")
    assert view["totals"]["complete"] and view["positions"][1]["return_pct"] is None
    assert view["totals"]["value_usdt"] == "36.26"


def test_exact_cost_and_strict_input():
    service = PortfolioService(MemoryStore(), Prices(), clock=lambda: NOW)
    quantity = "123456789012.123456789012"
    avg = "321987654321.123456789012"
    view = service.upsert("a", position("USDT", quantity, avg))
    assert view["totals"]["cost_usdt"] == "39751561904031480261509.145212635749153483936144"
    assert Decimal(view["totals"]["value_usdt"]) == Decimal(quantity)
    for extra in (
        {"quantity": "0"},
        {"quantity": "1e8"},
        {"average_cost_usdt": "-1"},
        {"quantity": 2},
        {"asset": "BTC/USDT"},
        {"revision": True},
        {"average_cost_usdt": "NaN"},
    ):
        with pytest.raises(ValueError):
            service.upsert("a", {**position(revision=1), **extra})
    assert service.view("a") == view


def test_market_snapshot_is_shared_and_bounded():
    class BulkMarket:
        def __init__(self):
            self.calls = 0

        def books(self):
            self.calls += 1
            return {"BTCUSDT": quote("BTCUSDT", 100)}

    market = BulkMarket()
    cache = MarketPrices(market)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: cache.snapshot(), range(6)))
    assert market.calls == 1 and all(s["BTCUSDT"].bid == 100 for s in results)
