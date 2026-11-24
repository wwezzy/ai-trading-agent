"""Offline exchange fixtures. No keys, network or actual exchange orders."""

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from urllib.parse import parse_qs

import pytest

from backend.app.execution.binance_kz import (
    BinanceKZ,
    ExchangeError,
    LiveError,
    RISK_PERMISSIONS,
    SpotTransport,
    read_live_status,
)


class Venue:
    def __init__(self):
        self.now = 2_000_000_000
        self.uid = 12345
        self.orders = {}
        self.fills = {}
        self.posts = []
        self.test_count = 0
        self.unknown = False
        self.venue_down = False
        self.hide_fills = False
        self.test_delay = 0
        self.after_test = None
        self.commission = "USDT"
        self.allow = True
        self.open_orders = []
        self.permission_sets = [["SPOT"]]
        self.bid = "9.99"
        self.bid_qty = "50"
        self.ask = "10"
        self.portion = Decimal(1)

    def call(self, method, path, params=None):
        params = params or {}
        if self.venue_down:
            raise LiveError("offline")
        if path.endswith("apiRestrictions"):
            return {k: False for k in RISK_PERMISSIONS} | {
                "enableReading": True,
                "enableSpotAndMarginTrading": True,
                "enableWithdrawals": not self.allow,
            }
        if path.endswith("/account"):
            return {
                "uid": self.uid,
                "accountType": "SPOT",
                "canTrade": True,
                "permissions": ["SPOT"],
                "balances": [{"asset": "USDT", "free": "80"}, {"asset": "ABC", "free": "100"}],
            }
        if path.endswith("/exchangeInfo"):
            return {
                "symbols": [
                    {
                        "symbol": "ABCUSDT",
                        "quoteAsset": "USDT",
                        "baseAsset": "ABC",
                        "status": "TRADING",
                        "orderTypes": ["LIMIT"],
                        "isSpotTradingAllowed": True,
                        "permissionSets": self.permission_sets,
                        "filters": [
                            {"filterType": "LOT_SIZE", "minQty": ".01", "maxQty": "100", "stepSize": ".01"},
                            {
                                "filterType": "PRICE_FILTER",
                                "minPrice": ".01",
                                "maxPrice": "100",
                                "tickSize": ".01",
                            },
                            {"filterType": "NOTIONAL", "minNotional": "1", "maxNotional": "1000"},
                        ],
                    }
                ]
            }
        if path.endswith("/myFilters"):
            return {
                "assetFilters": [{"filterType": "MAX_ASSET", "asset": "USDT", "limit": "300"}],
                "symbolFilters": [],
            }
        if path.endswith("/openOrders"):
            return self.open_orders
        if path.endswith("/commission"):

            def rates(taker):
                return {"taker": taker, "buyer": "0", "seller": "0"}

            return {
                "symbol": "ABCUSDT",
                "standardCommission": rates(".001"),
                "specialCommission": rates("0"),
                "taxCommission": rates("0"),
            }
        if path.endswith("/bookTicker"):
            return {
                "symbol": "ABCUSDT",
                "bidPrice": self.bid,
                "askPrice": self.ask,
                "bidQty": self.bid_qty,
                "askQty": "100",
            }
        if path.endswith("/test"):
            self.test_count += 1
            self.now += self.test_delay
            if self.after_test:
                self.after_test()
            return {}
        if path.endswith("/order") and method == "POST":
            client = params["newClientOrderId"]
            assert client not in self.orders
            self.posts.append(params.copy())
            order_id = len(self.posts)
            qty, px = Decimal(params["quantity"]), Decimal(params["price"])
            fill = qty * self.portion
            self.orders[client] = {
                "clientOrderId": client,
                "symbol": params["symbol"],
                "side": params["side"],
                "timeInForce": "IOC",
                "type": "LIMIT",
                "price": str(px),
                "origQty": str(qty),
                "orderId": order_id,
                "status": "FILLED" if fill == qty else "EXPIRED",
                "executedQty": str(fill),
                "cummulativeQuoteQty": str(fill * px),
            }
            fee = fill * (1 if self.commission == "ABC" else px) / 1000
            self.fills[order_id] = (
                [
                    {
                        "orderId": order_id,
                        "symbol": params["symbol"],
                        "id": order_id,
                        "time": self.now * 1000,
                        "isBuyer": params["side"] == "BUY",
                        "qty": str(fill),
                        "quoteQty": str(fill * px),
                        "price": str(px),
                        "commission": str(fee),
                        "commissionAsset": self.commission,
                    }
                ]
                if fill
                else []
            )
            if self.unknown:
                raise LiveError("ambiguous network break")
            return self.orders[client]
        if path.endswith("/order") and method == "GET":
            if self.unknown:
                raise ExchangeError(400, -2013)
            return self.orders[params["origClientOrderId"]]
        if path.endswith("/myTrades"):
            return [] if self.hide_fills else self.fills[params["orderId"]]
        raise AssertionError(path)


def broker(tmp_path, venue):
    return BinanceKZ(tmp_path, venue, 12345, clock=lambda: venue.now)


def buy(instance, **changes):
    args = {
        "decision_id": "hour-52",
        "symbol": "ABCUSDT",
        "max_usdt": "61",
        "limit_price": "10",
        "stop_fraction": ".02",
        "exit_at": 2_000_014_400,
        "entry_deadline": 2_000_000_060,
        "max_base_qty": "6",
    }
    return instance.buy(**(args | changes))


def test_lifecycle_budget_partial_stop_restart_and_realized_fees(tmp_path):
    v = Venue()
    b = broker(tmp_path, v)
    v.portion = Decimal(".5")
    snap = buy(b)
    assert v.posts[0]["quantity"] == "6"
    assert snap["open_positions"][0]["qty"] == "3.0"
    assert Decimal(snap["open_positions"][0]["spent"]) == Decimal("30.03")
    assert len(buy(b)["recent_orders"]) == 1
    assert len(b.maintain()["recent_orders"]) == 1
    v.bid = "9.70"
    v.portion = Decimal(1)
    v.bid_qty = "2"
    snap = broker(tmp_path, v).maintain()
    assert Decimal(snap["open_positions"][0]["qty"]) == 1
    assert snap["open_positions"][0]["exit_reason"] == "STOP"
    v.bid = "10.50"
    v.ask = "10.51"
    snap = broker(tmp_path, v).maintain()
    assert not snap["open_positions"]
    assert snap["closed_positions"][0]["closed_at"] == v.now
    assert Decimal(snap["closed_positions"][0]["net_pnl_usdt"]) == Decimal("19.4") * Decimal(".999") + Decimal(
        "10.5"
    ) * Decimal(".999") - Decimal("30.03")
    assert snap["pnl_verified"]
    assert sum(Decimal(r["quantity"]) for r in v.posts if r["side"] == "SELL") == 3


def test_uncertain_ioc_never_submitted_twice_and_fill_visibility(tmp_path):
    v = Venue()
    b = broker(tmp_path, v)
    v.unknown = True
    assert buy(b)["pending_orders"]
    b = broker(tmp_path, v)
    assert b.maintain()["pending_orders"]
    assert buy(b)["pending_orders"]
    assert len(v.posts) == 1
    v.unknown = False
    v.hide_fills = True
    assert b.maintain(force_exit=True)["pending_orders"]
    v.hide_fills = False
    snap = b.maintain(allow_new_exits=False)
    assert snap["open_positions"][0]["qty"] == "6"
    assert snap["open_positions"][0]["exit_reason"] == "FORCE"
    assert b.maintain()["closed_positions"]
    assert len(v.posts) == 2


def test_net_inventory_dust_and_unpriced_fee(tmp_path):
    v = Venue()
    b = broker(tmp_path, v)
    v.commission = "ABC"
    assert Decimal(buy(b)["open_positions"][0]["qty"]) == Decimal("5.994")
    v.commission = "BNB"
    snap = b.maintain(force_exit=True)
    assert snap["open_positions"] and not snap["pnl_verified"]
    snap = b.maintain()
    closed = snap["closed_positions"][0]
    assert closed["net_pnl_usdt"] is None
    assert Decimal(closed["dust_base_written_off"]) == Decimal(".004")
    with pytest.raises(LiveError, match="unresolved"):
        buy(b, decision_id="other")
    assert len(v.posts) == 2


def test_signed_permissions_identity_limits_no_open_order_interference_and_deadline(tmp_path):
    v = Venue()
    b = broker(tmp_path, v)
    v.allow = False
    with pytest.raises(LiveError, match="trade-only"):
        buy(b)
    v.allow = True
    v.uid += 1
    with pytest.raises(LiveError, match="UID"):
        buy(b)
    with pytest.raises(LiveError, match="different account"):
        BinanceKZ(tmp_path, v, v.uid)
    v.uid -= 1
    v.permission_sets = [["SPOT"], ["TRD_GRP_028"]]
    with pytest.raises(LiveError, match="exclude"):
        buy(b)
    v.permission_sets = [["SPOT"]]
    v.open_orders = [{"orderId": 50}]
    with pytest.raises(LiveError, match="open exchange orders"):
        buy(b)
    v.open_orders = []
    with pytest.raises(LiveError, match="below"):
        buy(b, max_usdt=".5")
    v.test_delay = 120
    with pytest.raises(LiveError, match="expired"):
        buy(b)
    assert not v.posts


def test_quote_after_preflight_and_depth_cap(tmp_path):
    v = Venue()
    b = broker(tmp_path, v)
    v.after_test = lambda: setattr(v, "ask", "10.2")
    with pytest.raises(LiveError, match="quote changed"):
        buy(b)
    assert not v.posts
    v.after_test = None
    v.ask = "10"
    snap = buy(b, max_usdt="2", max_base_qty="20")
    assert Decimal(snap["open_positions"][0]["spent"]) <= 2
    v.now += 15_000
    assert b.maintain()["closed_positions"]


def test_missing_status_and_transport_signing_fixed_host(monkeypatch, tmp_path):
    assert read_live_status(tmp_path)["ledger_status"] == "EMPTY"
    assert not list(tmp_path.iterdir())
    calls = []

    class Conn:
        def __init__(self, host, timeout):
            assert host == "api.binance.com"

        def request(self, method, path, body, headers):
            calls.append((method, path, body, headers))

        def getresponse(self):
            self.status = 200
            return self

        def read(self, size):
            return json.dumps({"serverTime": 2000000000000} if calls[-1][1].endswith("/time") else {}).encode()

        def close(self):
            pass

    monkeypatch.setattr("backend.app.execution.binance_kz.http.client.HTTPSConnection", Conn)
    transport = SpotTransport("fixture", "dummy")
    transport.call("POST", "/api/v3/order/test", {"symbol": "ABCUSDT"})
    method, path, body, headers = calls[-1]
    assert method == "POST" and path == "/api/v3/order/test"
    assert calls[0][3] == {} and headers["X-MBX-APIKEY"] == "fixture"
    raw, sig = body.split("&signature=")
    assert hmac.new(b"dummy", raw.encode(), hashlib.sha256).hexdigest() == sig
    assert parse_qs(raw)["recvWindow"] == ["5000"]
    with pytest.raises(LiveError, match="allowlist"):
        transport.call("POST", "/sapi/v1/asset/transfer")


def test_simultaneous_workers_claim_one_order_and_operator_stop(tmp_path):
    v = Venue()
    a, b = broker(tmp_path, v), broker(tmp_path, v)
    barrier = Barrier(2)
    v.after_test = lambda: barrier.wait(5)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = [pool.submit(buy, x) for x in (a, b)]
        assert all(f.result(timeout=10) for f in responses)
    assert len(v.posts) == 1
    v.after_test = None
    a.maintain(force_exit=True)
    with pytest.raises(LiveError, match="commission"):
        buy(a, decision_id="next", max_fee_rate=".0005")
    snap = buy(a, decision_id="next", entry_guard=lambda: False)
    assert not snap["open_positions"] and not snap["pending_orders"]
    assert snap["recent_orders"][0]["venue_status"] == "LOCAL_ENTRY_BLOCKED"
    assert len(v.posts) == 2


def test_cached_account_access_evidence_is_uid_bound_and_expires(tmp_path):
    from backend.app.execution.live_readiness import _recent_account_check

    v = Venue()
    b = broker(tmp_path, v)
    assert not _recent_account_check(tmp_path, v.now)["verified"]
    b.preflight("ABCUSDT")
    assert _recent_account_check(tmp_path, v.now) == {"verified": True, "checked_at": v.now, "symbol": "ABCUSDT"}
    assert not _recent_account_check(tmp_path, v.now + 300)["verified"]
    assert not _recent_account_check(tmp_path, v.now - 1)["verified"]
