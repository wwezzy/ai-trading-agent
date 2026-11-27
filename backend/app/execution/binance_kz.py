"""Direct-USDT Spot IOC execution. Trading policy and operator activation belong to the caller."""

import hashlib
import hmac
import http.client
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from urllib.parse import urlencode

HOST = "api.binance.com"
DB_NAME = "live_binance_kz.sqlite"
ZERO = Decimal(0)
TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
PUBLIC = {"/api/v3/time", "/api/v3/exchangeInfo", "/api/v3/ticker/bookTicker"}
SIGNED_GET = {
    "/sapi/v1/account/apiRestrictions",
    "/api/v3/account",
    "/api/v3/myFilters",
    "/api/v3/openOrders",
    "/api/v3/order",
    "/api/v3/myTrades",
    "/api/v3/account/commission",
}
RISK_PERMISSIONS = (
    "enableWithdrawals",
    "enableInternalTransfer",
    "permitsUniversalTransfer",
    "enableMargin",
    "enableFutures",
    "enablePortfolioMarginTrading",
    "enableVanillaOptions",
)


class LiveError(RuntimeError):
    """A sanitized, operator-facing refusal or unresolved exchange state."""


class ExchangeError(LiveError):
    def __init__(self, status, code):
        super().__init__(f"Binance HTTP {status}, code {code}")
        self.status = status
        self.code = code


def number(value, *, positive=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise LiveError("invalid decimal value") from None
    if not result.is_finite() or result < 0 or (positive and result == 0):
        raise LiveError("invalid nonnegative exchange quantity/price")
    return result


def fmt(value):
    return format(value, "f")


def snap(value, step, rounding=ROUND_FLOOR):
    return (value / step).to_integral_value(rounding=rounding) * step


class SpotTransport:
    """No automatic POST retries, redirects, alternate hosts, proxies or endpoint overrides."""

    def __init__(self, key, secret):
        if not key or not secret or not key.isascii() or not secret.isascii():
            raise LiveError("local Binance KZ trade credentials required")
        self._key = key
        self._secret = secret.encode()
        self._sync_at = float("-inf")
        self._server_ms = 0
        self._backoff_until = 0.0

    def call(self, method, path, params=None):
        if time.monotonic() < self._backoff_until:
            raise LiveError("exchange rate-limit backoff in progress")
        params = dict(params or {})
        public = method == "GET" and path in PUBLIC
        signed = (method == "GET" and path in SIGNED_GET) or (
            method == "POST" and path in {"/api/v3/order", "/api/v3/order/test"}
        )
        if not (public or signed):
            raise LiveError("endpoint outside Spot allowlist")
        headers = {}
        if signed:
            if time.monotonic() - self._sync_at >= 30:
                started = time.monotonic()
                stamp = self.call("GET", "/api/v3/time")["serverTime"]
                if type(stamp) is not int or time.monotonic() - started > 2:
                    raise LiveError("server time unavailable or stale")
                self._sync_at = started
                self._server_ms = stamp
            params["recvWindow"] = 5000
            params["timestamp"] = self._server_ms + int(1000 * (time.monotonic() - self._sync_at))
            headers["X-MBX-APIKEY"] = self._key
        query = urlencode(params)
        if signed:
            query += "&signature=" + hmac.new(self._secret, query.encode(), hashlib.sha256).hexdigest()
        body = None
        if method == "GET" and query:
            path += "?" + query
        elif method == "POST":
            body = query
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn = http.client.HTTPSConnection(HOST, timeout=8)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise LiveError("oversized exchange response")
            if response.status != 200:
                if response.status in (418, 429):
                    wait = response.getheader("Retry-After", "60")
                    self._backoff_until = time.monotonic() + (max(1, int(wait)) if wait.isdecimal() else 60)
                try:
                    code = json.loads(data)["code"]
                    if type(code) is not int:
                        code = None
                except (ValueError, KeyError, TypeError):
                    code = None
                raise ExchangeError(response.status, code)
            return json.loads(data)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise LiveError("exchange response unavailable: " + type(exc).__name__) from None
        finally:
            conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), uid_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS access_evidence (
    id INTEGER PRIMARY KEY CHECK(id=1), uid_hash TEXT NOT NULL, symbol TEXT NOT NULL, checked_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, status TEXT NOT NULL, qty TEXT NOT NULL DEFAULT '0',
    spent TEXT NOT NULL DEFAULT '0', proceeds TEXT NOT NULL DEFAULT '0', entry_price TEXT,
    stop_fraction TEXT NOT NULL, exit_at INTEGER NOT NULL, exit_reason TEXT, closed_at INTEGER,
    priced INTEGER NOT NULL DEFAULT 1, dust TEXT NOT NULL DEFAULT '0'
);
CREATE TABLE IF NOT EXISTS orders (
    client_id TEXT PRIMARY KEY, pos TEXT NOT NULL REFERENCES positions(id), side TEXT NOT NULL,
    qty TEXT NOT NULL, limit_px TEXT NOT NULL, created_at INTEGER NOT NULL, state TEXT NOT NULL,
    venue_status TEXT, venue_id INTEGER, filled_qty TEXT, filled_usdt TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    client_id TEXT NOT NULL REFERENCES orders(client_id), trade_id INTEGER NOT NULL,
    price TEXT NOT NULL, qty TEXT NOT NULL, quote_qty TEXT NOT NULL, fee TEXT NOT NULL,
    fee_asset TEXT NOT NULL, time_ms INTEGER NOT NULL, PRIMARY KEY(client_id, trade_id)
);
CREATE TABLE IF NOT EXISTS manual_tickets (
    preview_id TEXT PRIMARY KEY, client_id TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, side TEXT NOT NULL,
    amount TEXT NOT NULL, qty TEXT NOT NULL, limit_px TEXT NOT NULL, fee_rate TEXT NOT NULL,
    created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, state TEXT NOT NULL,
    venue_status TEXT, venue_id INTEGER, filled_qty TEXT, filled_usdt TEXT, note TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS manual_one_pending ON manual_tickets(state) WHERE state='PENDING';
CREATE TABLE IF NOT EXISTS manual_trades (
    client_id TEXT NOT NULL REFERENCES manual_tickets(client_id), trade_id INTEGER NOT NULL,
    price TEXT NOT NULL, qty TEXT NOT NULL, quote_qty TEXT NOT NULL, fee TEXT NOT NULL,
    fee_asset TEXT NOT NULL, time_ms INTEGER NOT NULL, PRIMARY KEY(client_id, trade_id)
);
"""


def _db(path, readonly=False):
    target = path.resolve().as_uri() + "?mode=ro" if readonly else str(path)
    db = sqlite3.connect(target, uri=readonly, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return closing(db)


def read_live_status(state: Path) -> dict:
    path = Path(state) / DB_NAME
    facts = {
        "pending_orders": [],
        "open_positions": [],
        "closed_positions": [],
        "recent_orders": [],
        "pnl_verified": True,
        "realized_net_usdt": "0",
        "ledger_status": "EMPTY",
    }
    if not path.exists():
        return facts
    try:
        with _db(path, True) as db:
            db.execute("BEGIN")
            realized = ZERO
            closed_priced = True
            for p in db.execute("SELECT * FROM positions ORDER BY rowid"):
                if p["status"] == "EMPTY":
                    continue
                if p["status"] == "CLOSED":
                    net = number(p["proceeds"]) - number(p["spent"])
                    realized += net
                    closed_priced = closed_priced and bool(p["priced"])
                    facts["closed_positions"].append(
                        {
                            "symbol": p["symbol"],
                            "position_id": p["id"],
                            "closed_at": p["closed_at"],
                            "net_pnl_usdt": fmt(net) if p["priced"] else None,
                            "dust_base_written_off": p["dust"],
                        }
                    )
                else:
                    facts["open_positions"].append(dict(p))
                if not p["priced"]:
                    facts["pnl_verified"] = False
            for row in db.execute("SELECT * FROM orders WHERE state='PENDING' ORDER BY created_at"):
                facts["pending_orders"].append(dict(row))
            for row in db.execute("SELECT * FROM orders ORDER BY rowid DESC LIMIT 25"):
                facts["recent_orders"].append(dict(row))
            facts["ledger_status"] = "AVAILABLE"
            facts["realized_net_usdt"] = fmt(realized) if closed_priced else None
    except (sqlite3.Error, LiveError):
        facts["ledger_status"] = "UNREADABLE"
        facts["pnl_verified"] = False
        facts["realized_net_usdt"] = None
    return facts


class BinanceKZ:
    def __init__(self, state, transport, expected_uid, clock=time.time):
        if not re.fullmatch(r"[1-9][0-9]{0,20}", str(expected_uid)):
            raise LiveError("verified Binance Kazakhstan account UID required")
        self.state = Path(state)
        self.db_path = self.state / DB_NAME
        self.transport = transport
        self.clock = clock
        self.uid_hash = hashlib.sha256(str(expected_uid).encode()).hexdigest()
        self.state.mkdir(parents=True, exist_ok=True)
        with _db(self.db_path) as db:
            db.executescript(SCHEMA)
            with db:
                db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (self.uid_hash,))
                if db.execute("SELECT uid_hash FROM identity WHERE id=1").fetchone()[0] != self.uid_hash:
                    raise LiveError("ledger bound to a different account")

    @classmethod
    def from_env(cls, state):
        api = SpotTransport(os.getenv("BINANCE_KZ_TRADE_KEY"), os.getenv("BINANCE_KZ_TRADE_SECRET"))
        # A downgraded key can still reconcile submitted orders. Every submission checks trade rights.
        return cls.connect_verified(state, api, os.getenv("BINANCE_KZ_ACCOUNT_UID"), for_trade=False)[0]

    @classmethod
    def connect_verified(cls, state, transport, expected_uid, *, for_trade=True):
        if not re.fullmatch(r"[1-9][0-9]{0,20}", str(expected_uid)):
            raise LiveError("verified Binance Kazakhstan account UID required")
        uid_hash = hashlib.sha256(str(expected_uid).encode()).hexdigest()
        account = cls._verified_account(transport, uid_hash, for_trade=for_trade)
        return cls(state, transport, expected_uid), account

    def account_snapshot(self):
        account = self._account(for_trade=False)
        return {
            "as_of": int(self.clock()),
            "balances": [
                {"asset": row["asset"], "free": fmt(number(row["free"])), "locked": fmt(number(row["locked"]))}
                for row in account["balances"]
            ],
        }

    def snapshot(self):
        return read_live_status(self.state)

    def _account(self, *, for_trade=True):
        return self._verified_account(self.transport, self.uid_hash, for_trade=for_trade)

    @staticmethod
    def _verified_account(transport, uid_hash, *, for_trade):
        api = transport.call
        if for_trade:
            perms = api("GET", "/sapi/v1/account/apiRestrictions")
            if (
                perms.get("enableReading") is not True
                or perms.get("enableSpotAndMarginTrading") is not True
                or any(perms.get(name) is not False for name in RISK_PERMISSIONS)
                or perms.get("enableFixApiTrade", False) is not False
            ):
                raise LiveError("trade-only API permissions could not be established")
        account = api("GET", "/api/v3/account", {"omitZeroBalances": "true"})
        uid = hashlib.sha256(str(account.get("uid")).encode()).hexdigest()
        if (
            uid != uid_hash
            or account.get("accountType") != "SPOT"
            or (for_trade and account.get("canTrade") is not True)
        ):
            raise LiveError("owner UID or spot trading permission mismatch")
        return account

    def preflight(self, symbol):
        if not re.fullmatch(r"[A-Z0-9]{1,24}USDT", symbol):
            raise LiveError("native USDT Spot pair required")
        account = self._account()
        api = self.transport.call
        arg = {"symbol": symbol}
        result = api("GET", "/api/v3/exchangeInfo", arg)["symbols"]
        if len(result) != 1:
            raise LiveError("missing symbol metadata")
        pair = result[0]
        if (
            pair["symbol"] != symbol
            or pair["quoteAsset"] != "USDT"
            or pair["baseAsset"] + "USDT" != symbol
            or pair["status"] != "TRADING"
            or pair["isSpotTradingAllowed"] is not True
            or "LIMIT" not in pair["orderTypes"]
        ):
            raise LiveError("symbol unavailable for Spot LIMIT trading")
        permissions = set(account.get("permissions", []))
        groups = pair.get("permissionSets", [])
        if groups and any(not permissions.intersection(group) for group in groups):
            raise LiveError("account permission sets exclude the symbol")
        if api("GET", "/api/v3/openOrders", arg) != []:
            raise LiveError("open exchange orders on this symbol")
        private = api("GET", "/api/v3/myFilters", arg)
        filters = {f["filterType"]: f for f in pair["filters"] + private["symbolFilters"]}
        price, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
        lower = max(
            (number(filters[t]["minNotional"]) for t in ("NOTIONAL", "MIN_NOTIONAL") if t in filters), default=ZERO
        )
        upper = number(filters.get("NOTIONAL", {}).get("maxNotional", 0))
        max_qty = number(lot["maxQty"], positive=True)
        for f in private["assetFilters"]:
            if f["filterType"] != "MAX_ASSET":
                raise LiveError("unsupported account asset filter")
            cap = number(f["limit"], positive=True)
            if f["asset"] == pair["baseAsset"]:
                max_qty = min(max_qty, cap)
            if f["asset"] == "USDT":
                upper = min(cap, upper) if upper else cap
        commission = api("GET", "/api/v3/account/commission", arg)
        book = api("GET", "/api/v3/ticker/bookTicker", arg)
        if symbol != commission["symbol"] or symbol != book["symbol"]:
            raise LiveError("mismatched symbol in account data")
        rates = {}
        for side in ("buyer", "seller"):
            rates[side] = sum(
                number(commission[k]["taker"]) + number(commission[k][side])
                for k in ("standardCommission", "specialCommission", "taxCommission")
            )
        balances = {f["asset"]: fmt(number(f["free"])) for f in account["balances"]}
        discount = commission.get("discount", {})
        fee_in_base = (
            discount.get("discountAsset") == pair["baseAsset"]
            and discount.get("enabledForAccount") is True
            and discount.get("enabledForSymbol") is True
        )
        bid, ask = number(book["bidPrice"], positive=True), number(book["askPrice"], positive=True)
        if ask < bid or max(rates.values()) >= 1:
            raise LiveError("invalid order book or commission")
        preflight = {
            "symbol": symbol,
            "base": pair["baseAsset"],
            "free_usdt": balances.get("USDT", "0"),
            "free_base": balances.get(pair["baseAsset"], "0"),
            "bid": fmt(bid),
            "ask": fmt(ask),
            "bid_qty": fmt(number(book["bidQty"], positive=True)),
            "ask_qty": fmt(number(book["askQty"], positive=True)),
            "buy_fee_rate": fmt(rates["buyer"]),
            "sell_fee_rate": fmt(rates["seller"]),
            "sell_base_fee_rate": fmt(rates["seller"] if fee_in_base else ZERO),
            "tick": fmt(number(price["tickSize"], positive=True)),
            "step": fmt(number(lot["stepSize"], positive=True)),
            "min_qty": fmt(number(lot["minQty"])),
            "max_qty": fmt(max_qty),
            "min_price": fmt(number(price["minPrice"])),
            "max_price": fmt(number(price["maxPrice"])),
            "min_notional": fmt(lower),
            "max_notional": fmt(upper),
        }
        with _db(self.db_path) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO access_evidence VALUES(1,?,?,?)",
                (self.uid_hash, symbol, int(self.clock())),
            )
        return preflight

    @staticmethod
    def _quantity(market, target, price):
        qty = min(target, number(market["max_qty"]))
        cap = number(market["max_notional"])
        if cap:
            qty = min(qty, cap / price)
        return snap(qty, number(market["step"], positive=True))

    @staticmethod
    def _valid(market, qty, price):
        upper = number(market["max_price"])
        return (
            number(market["min_price"]) <= price
            and (not upper or price <= upper)
            and qty > 0
            and qty >= number(market["min_qty"])
            and qty * price >= number(market["min_notional"])
        )

    @staticmethod
    def _client_id(identity):
        return "qkz" + hashlib.sha256(identity.encode()).hexdigest()[:32]

    def buy(
        self,
        *,
        decision_id,
        symbol,
        max_usdt,
        limit_price,
        stop_fraction,
        exit_at,
        entry_deadline,
        max_base_qty,
        max_spread="0.003",
        max_fee_rate=None,
        entry_guard=None,
    ):
        if not isinstance(decision_id, str) or not 0 < len(decision_id) <= 512:
            raise LiveError("invalid decision identity")
        pos = self._client_id("buy|" + decision_id)
        with _db(self.db_path) as db:
            if db.execute("SELECT 1 FROM positions WHERE id=?", (pos,)).fetchone():
                return self.snapshot()
        risk = number(stop_fraction, positive=True)
        if (
            risk >= 1
            or type(exit_at) is not int
            or type(entry_deadline) is not int
            or self.clock() >= min(entry_deadline, exit_at)
        ):
            raise LiveError("invalid protection window")
        market = self.preflight(symbol)
        if max_fee_rate is not None and max(
            number(market["buy_fee_rate"]), number(market["sell_fee_rate"])
        ) > number(max_fee_rate):
            raise LiveError("current commission exceeds signal assumptions")
        budget = min(number(max_usdt, positive=True), number(market["free_usdt"]))
        price = snap(number(limit_price, positive=True), number(market["tick"]))
        spread_cap = number(max_spread)
        bid, ask = number(market["bid"]), number(market["ask"])
        if price < ask or 2 * (ask - bid) > (ask + bid) * spread_cap:
            raise LiveError("ask or spread exceeds authorized purchase limit")
        qty = self._quantity(
            market,
            min(
                number(market["ask_qty"]),
                number(max_base_qty, positive=True),
                budget / (price * (1 + number(market["buy_fee_rate"]))),
            ),
            price,
        )
        if not self._valid(market, qty, price):
            raise LiveError("purchase below executable size or outside price bounds")
        args = self._params(symbol, "BUY", pos, qty, price)
        self.transport.call("POST", "/api/v3/order/test", args)
        fresh = self.transport.call("GET", "/api/v3/ticker/bookTicker", {"symbol": symbol})
        bid, ask = number(fresh["bidPrice"], positive=True), number(fresh["askPrice"], positive=True)
        if (
            fresh["symbol"] != symbol
            or not bid <= ask <= price
            or qty > number(fresh["askQty"])
            or 2 * (ask - bid) > (ask + bid) * spread_cap
        ):
            raise LiveError("executable quote changed before submission")
        with _db(self.db_path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM positions WHERE id=?", (pos,)).fetchone():
                return self.snapshot()
            busy = db.execute(
                "SELECT 1 FROM positions WHERE status NOT IN ('EMPTY','CLOSED') OR priced=0"
            ).fetchone()
            if busy or db.execute("SELECT 1 FROM orders WHERE state='PENDING'").fetchone():
                raise LiveError("existing strategy exposure or unresolved fills")
            if db.execute("SELECT 1 FROM manual_tickets WHERE state='PENDING'").fetchone():
                raise LiveError("manual order is awaiting reconciliation")
            if self.clock() >= min(entry_deadline, exit_at):
                raise LiveError("entry expired before submission")
            db.execute(
                "INSERT INTO positions(id,symbol,status,stop_fraction,exit_at) VALUES(?,?,'OPENING',?,?)",
                (pos, symbol, fmt(risk), exit_at),
            )
            self._reserve(db, pos, pos, "BUY", qty, price)
        self._submit(args, entry_deadline=min(entry_deadline, exit_at), entry_guard=entry_guard)
        return self.snapshot()

    @staticmethod
    def _params(symbol, side, cid, qty, price):
        return {
            "symbol": symbol,
            "side": side,
            "type": "LIMIT",
            "timeInForce": "IOC",
            "quantity": fmt(qty),
            "price": fmt(price),
            "newClientOrderId": cid,
            "newOrderRespType": "RESULT",
        }

    def _reserve(self, db, cid, pos, side, qty, price):
        db.execute(
            """INSERT INTO orders(client_id,pos,side,qty,limit_px,created_at,state)
                      VALUES(?,?,?,?,?,?,'PENDING')""",
            (cid, pos, side, fmt(qty), fmt(price), int(self.clock())),
        )

    def _submit(self, args, entry_deadline=None, entry_guard=None):
        cid = args["newClientOrderId"]
        guard_ok = True
        if entry_guard is not None:
            try:
                guard_ok = entry_guard() is True
            except Exception:
                guard_ok = False
        if not guard_ok or (entry_deadline is not None and self.clock() >= entry_deadline):
            with _db(self.db_path) as db, db:
                db.execute(
                    "UPDATE orders SET state='DONE',venue_status='LOCAL_ENTRY_BLOCKED' WHERE client_id=?", (cid,)
                )
                db.execute("UPDATE positions SET status='EMPTY' WHERE id=? AND status='OPENING'", (cid,))
            return
        try:
            result = self.transport.call("POST", "/api/v3/order", args)
        except ExchangeError as exc:
            # Only documented definitive rejections release exposure; ambiguous responses stay PENDING.
            if exc.status == 400 and exc.code in {-1013, -1021, -1022, -1100, -1102, -1111, -2010}:
                # -2010 also includes duplicate-id rejections; always reconcile these by the existing id.
                if exc.code != -2010:
                    with _db(self.db_path) as db, db:
                        db.execute(
                            "UPDATE orders SET state='DONE',venue_status='REJECTED',note=? WHERE client_id=? AND state='PENDING'",
                            (str(exc), cid),
                        )
                        db.execute("UPDATE positions SET status='EMPTY' WHERE id=? AND status='OPENING'", (cid,))
                    return
            self._note(cid, str(exc))
            return
        except LiveError as exc:
            self._note(cid, str(exc))
            return
        self._settle(cid, args["symbol"], result)

    def _note(self, cid, message):
        with _db(self.db_path) as db, db:
            db.execute("UPDATE orders SET note=? WHERE client_id=? AND state='PENDING'", (message, cid))

    @staticmethod
    def _consistent_progress(order, venue_id, filled, total):
        return (
            order["venue_id"] in (None, venue_id)
            and (order["filled_qty"] is None or number(order["filled_qty"]) <= filled)
            and (order["filled_usdt"] is None or number(order["filled_usdt"]) <= total)
        )

    @staticmethod
    def validate_order(order, symbol, result):
        if (
            result.get("clientOrderId") != order["client_id"]
            or result.get("symbol") != symbol
            or result.get("side") != order["side"]
            or result.get("type") != "LIMIT"
            or result.get("timeInForce") != "IOC"
            or number(result["origQty"]) != number(order["qty"])
            or number(result["price"]) != number(order["limit_px"])
            or type(result.get("orderId")) is not int
            or result["orderId"] < 0
        ):
            raise LiveError("exchange order identity does not match durable intent")
        venue_id = result["orderId"]
        status = result["status"]
        filled = number(result["executedQty"])
        total = number(result["cummulativeQuoteQty"])
        if filled > number(order["qty"]):
            raise LiveError("exchange fill exceeds authorized quantity")
        if status == "FILLED" and filled != number(order["qty"]):
            raise LiveError("exchange reports FILLED with incomplete quantity")
        if not BinanceKZ._consistent_progress(order, venue_id, filled, total):
            raise LiveError("exchange order ID changed or cumulative fills decreased")
        return venue_id, status, filled, total

    def verified_trades(self, order, symbol, venue_id, filled, total):
        trades = []
        if filled:
            # An IOC may sweep several levels. Never infer an unreported commission from a cumulative total.
            args = {"symbol": symbol, "orderId": venue_id, "fromId": 0, "limit": 1000}
            trades = self.transport.call("GET", "/api/v3/myTrades", args)
            # orderId+fromId is documented; fromId is inclusive.
            while len(trades) % 1000 == 0 and trades and sum(number(t["qty"]) for t in trades) < filled:
                args["fromId"] = trades[-1]["id"] + 1
                page = self.transport.call("GET", "/api/v3/myTrades", args)
                if not page or page[0]["id"] < args["fromId"]:
                    break
                trades += page
        base_fee, quote_fee = ZERO, ZERO
        valued = True
        amounts = []
        buy = order["side"] == "BUY"
        data_qty, data_quote = ZERO, ZERO
        seen = set()
        quote_unit = None
        for trade in trades:
            tid = trade["id"]
            if (
                type(trade["orderId"]) is not int
                or trade["orderId"] != venue_id
                or trade["symbol"] != symbol
                or trade["isBuyer"] is not buy
                or type(tid) is not int
                or tid < 0
                or tid in seen
                or type(trade["time"]) is not int
                or trade["time"] <= 0
            ):
                raise LiveError("invalid fill identity")
            seen.add(tid)
            q = number(trade["qty"], positive=True)
            usd = number(trade["quoteQty"], positive=True)
            px = number(trade["price"], positive=True)
            if (buy and px > number(order["limit_px"])) or (not buy and px < number(order["limit_px"])):
                raise LiveError("fill outside submitted limit")
            if usd != q * px:
                # quoteQty may be rounded to the symbol's quote precision. Fetch it only
                # for non-exact fills, including historical orders without stored metadata.
                if quote_unit is None:
                    pairs = self.transport.call("GET", "/api/v3/exchangeInfo", {"symbol": symbol})["symbols"]
                    if len(pairs) != 1 or pairs[0]["symbol"] != symbol or pairs[0]["quoteAsset"] != "USDT":
                        raise LiveError("quote precision unavailable for this order")
                    digits = pairs[0].get("quoteAssetPrecision")
                    if type(digits) is not int or not 0 <= digits <= 18:
                        raise LiveError("unknown quote asset precision")
                    quote_unit = Decimal(1).scaleb(-digits)
                if abs(usd - q * px) >= quote_unit or snap(usd, quote_unit) != usd:
                    raise LiveError("fill quote amount does not agree with its price and quantity")
            fee = number(trade["commission"])
            asset = trade["commissionAsset"]
            if not isinstance(asset, str) or not asset:
                raise LiveError("missing commission asset")
            if asset == symbol[:-4]:
                base_fee += fee
            elif asset == "USDT":
                quote_fee += fee
            elif fee:
                valued = False
            amounts.append((order["client_id"], tid, fmt(px), fmt(q), fmt(usd), fmt(fee), asset, trade["time"]))
            data_qty += q
            data_quote += usd
        if (data_qty, data_quote) != (filled, total):
            return None
        if base_fee > filled or quote_fee > total:
            raise LiveError("reported fee exceeds filled quantity or quote amount")
        return amounts, base_fee, quote_fee, valued

    def _settle(self, cid, symbol, result):
        with _db(self.db_path) as db:
            order = db.execute("SELECT * FROM orders WHERE client_id=?", (cid,)).fetchone()
        if order["state"] != "PENDING":
            return
        venue_id, status, filled, total = self.validate_order(order, symbol, result)
        if status not in TERMINAL:
            with _db(self.db_path) as db, db:
                db.execute("BEGIN IMMEDIATE")
                latest = db.execute("SELECT * FROM orders WHERE client_id=?", (cid,)).fetchone()
                if latest["state"] != "PENDING" or not self._consistent_progress(latest, venue_id, filled, total):
                    return
                db.execute(
                    """UPDATE orders SET venue_status=?,venue_id=?,filled_qty=?,filled_usdt=?
                              WHERE client_id=? AND state='PENDING'""",
                    (status, venue_id, fmt(filled), fmt(total), cid),
                )
            return
        evidence = self.verified_trades(order, symbol, venue_id, filled, total)
        if evidence is None:
            self._note(cid, "awaiting complete reconciled trade history")
            return
        amounts, base_fee, quote_fee, valued = evidence
        buy = order["side"] == "BUY"
        with _db(self.db_path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT * FROM orders WHERE client_id=?", (cid,)).fetchone()
            if saved["state"] != "PENDING" or not self._consistent_progress(saved, venue_id, filled, total):
                return
            pos = db.execute("SELECT * FROM positions WHERE id=?", (order["pos"],)).fetchone()
            qty = number(pos["qty"]) + (filled if buy else -filled) - base_fee
            if qty < 0 or (buy and filled and not qty) or quote_fee > total:
                raise LiveError("venue debits exceed strategy inventory")
            db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?)", amounts)
            db.execute(
                """UPDATE orders SET state='DONE',venue_status=?,venue_id=?,filled_qty=?,filled_usdt=?,note=NULL
                          WHERE client_id=?""",
                (status, venue_id, fmt(filled), fmt(total), cid),
            )
            if buy:
                db.execute(
                    """UPDATE positions SET qty=?,spent=?,entry_price=?,status=?,priced=? WHERE id=?""",
                    (
                        fmt(qty),
                        fmt(total + quote_fee),
                        fmt(total / filled) if filled else None,
                        "OPEN" if filled else "EMPTY",
                        int(valued),
                        pos["id"],
                    ),
                )
            else:
                proceeds = number(pos["proceeds"]) + total - quote_fee
                stamp = max((t[-1] for t in amounts), default=int(self.clock() * 1000)) // 1000
                db.execute(
                    """UPDATE positions SET qty=?,proceeds=?,status=?,closed_at=?,priced=? WHERE id=?""",
                    (
                        fmt(qty),
                        fmt(proceeds),
                        "OPEN" if qty else "CLOSED",
                        None if qty else stamp,
                        int(bool(pos["priced"]) and valued),
                        pos["id"],
                    ),
                )

    def maintain(self, *, allow_new_exits=True, force_exit=False):
        snapshot = self.snapshot()
        if snapshot["ledger_status"] == "UNREADABLE":
            raise LiveError("live ledger unreadable")
        if not snapshot["open_positions"] and not snapshot["pending_orders"]:
            return snapshot
        # A force request survives loss of connectivity and a still-pending entry.
        if force_exit:
            with _db(self.db_path) as db, db:
                db.execute("UPDATE positions SET exit_reason='FORCE' WHERE status IN ('OPEN','OPENING')")
        if snapshot["pending_orders"]:
            self._account(for_trade=False)
        for pending in snapshot["pending_orders"]:
            with _db(self.db_path) as db:
                symbol = db.execute("SELECT symbol FROM positions WHERE id=?", (pending["pos"],)).fetchone()[0]
            try:
                result = self.transport.call(
                    "GET", "/api/v3/order", {"symbol": symbol, "origClientOrderId": pending["client_id"]}
                )
                self._settle(pending["client_id"], symbol, result)
            except LiveError as exc:
                self._note(pending["client_id"], str(exc))
        snapshot = self.snapshot()
        if snapshot["pending_orders"] or not allow_new_exits:
            return snapshot
        for pos in snapshot["open_positions"]:
            if pos["status"] != "OPEN":
                continue
            symbol = pos["symbol"]
            stop = number(pos["entry_price"]) * (1 - number(pos["stop_fraction"]))
            reason = pos["exit_reason"]
            if not reason and int(self.clock()) >= pos["exit_at"]:
                reason = "HORIZON"
            if not reason:
                book = self.transport.call("GET", "/api/v3/ticker/bookTicker", {"symbol": symbol})
                if book["symbol"] != symbol:
                    raise LiveError("mismatched symbol in protective quote")
                reason = "STOP" if number(book["bidPrice"], positive=True) <= stop else None
            if not reason:
                continue
            with _db(self.db_path) as db, db:
                db.execute(
                    "UPDATE positions SET exit_reason=coalesce(exit_reason,?) WHERE id=?", (reason, pos["id"])
                )
            market = self.preflight(symbol)
            price = snap(number(market["bid"]), number(market["tick"]), ROUND_CEILING)
            owned = number(pos["qty"])
            available = min(owned, number(market["free_base"])) / (1 + number(market["sell_base_fee_rate"]))
            qty = self._quantity(market, min(available, number(market["bid_qty"])), price)
            if not self._valid(market, qty, price):
                # Final below-lot dust after a confirmed sale is segregated, with zero recovery value.
                tradable = snap(owned, number(market["step"]))
                below_lot = not tradable or tradable < number(market["min_qty"])
                if below_lot and number(pos["proceeds"]):
                    with _db(self.db_path) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        last = db.execute(
                            """SELECT max(t.time_ms) FROM trades t JOIN orders o ON o.client_id=t.client_id
                                            WHERE o.pos=? AND o.side='SELL'""",
                            (pos["id"],),
                        ).fetchone()[0]
                        if last and not db.execute("SELECT 1 FROM orders WHERE state='PENDING'").fetchone():
                            db.execute(
                                """UPDATE positions SET status='CLOSED',closed_at=?,dust=qty,qty='0'
                                          WHERE id=? AND status='OPEN' AND qty=?""",
                                (last // 1000, pos["id"], pos["qty"]),
                            )
                    continue
                raise LiveError(
                    "owned exit quantity cannot currently clear exchange size, depth or wallet constraints"
                )
            with _db(self.db_path) as db:
                attempt = db.execute(
                    "SELECT count(*) FROM orders WHERE pos=? AND side='SELL'", (pos["id"],)
                ).fetchone()[0]
            cid = self._client_id(f"exit|{pos['id']}|{attempt}")
            args = self._params(symbol, "SELL", cid, qty, price)
            self.transport.call("POST", "/api/v3/order/test", args)
            with _db(self.db_path) as db, db:
                db.execute("BEGIN IMMEDIATE")
                live = db.execute("SELECT qty,status FROM positions WHERE id=?", (pos["id"],)).fetchone()
                if (
                    live["status"] != "OPEN"
                    or live["qty"] != pos["qty"]
                    or db.execute("SELECT 1 FROM orders WHERE client_id=? OR state='PENDING'", (cid,)).fetchone()
                ):
                    continue
                self._reserve(db, cid, pos["id"], "SELL", qty, price)
            self._submit(args)
        return self.snapshot()
