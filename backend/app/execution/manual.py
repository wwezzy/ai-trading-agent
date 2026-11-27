"""Owner-confirmed native-USDT spot orders. The public terminal cannot construct this service."""

import re
import secrets
import sqlite3
import time
from collections import defaultdict
from decimal import ROUND_CEILING
from pathlib import Path

from .binance_kz import DB_NAME, TERMINAL, ZERO, ExchangeError, LiveError, _db, fmt, number, snap


TTL = 60


def _owner_decimal(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,18}(?:\.[0-9]{1,16})?|\.[0-9]{1,16})", value):
        raise LiveError("enter a positive decimal amount using a decimal point")
    return number(value, positive=True)


def _view(db, row, now):
    qty, px, fee = number(row["qty"]), number(row["limit_px"]), number(row["fee_rate"])
    state = row["state"]
    if state == "PREVIEW" and not row["created_at"] <= now < row["expires_at"]:
        state = "EXPIRED"
    fees = defaultdict(lambda: ZERO)
    for fill in db.execute("SELECT fee,fee_asset FROM manual_trades WHERE client_id=?", (row["client_id"],)):
        fees[fill["fee_asset"]] += number(fill["fee"])
    return {
        "preview_id": row["preview_id"],
        "client_id": row["client_id"],
        "symbol": row["symbol"],
        "side": row["side"],
        "amount": row["amount"],
        "quantity": row["qty"],
        "limit_price": row["limit_px"],
        "notional_usdt": fmt(qty * px),
        "fee_rate": row["fee_rate"],
        "estimated_fee_usdt": fmt(qty * px * fee),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "state": state,
        "venue_status": row["venue_status"],
        "filled_qty": row["filled_qty"],
        "filled_usdt": row["filled_usdt"],
        "fees": [{"asset": asset, "amount": fmt(value)} for asset, value in sorted(fees.items())],
        "note": row["note"],
    }


def read_manual_status(state):
    path = Path(state) / DB_NAME
    if not path.is_file():
        return {"orders": [], "ledger_status": "EMPTY"}
    try:
        with _db(path, True) as db:
            db.execute("BEGIN")
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_tickets'"
            ).fetchone():
                return {"orders": [], "ledger_status": "EMPTY"}
            rows = db.execute(
                "SELECT * FROM manual_tickets ORDER BY (state='PENDING') DESC, rowid DESC LIMIT 50"
            ).fetchall()
            now = int(time.time())
            return {"orders": [_view(db, row, now) for row in rows], "ledger_status": "AVAILABLE"}
    except (sqlite3.Error, LiveError):
        return {"orders": [], "ledger_status": "UNREADABLE"}


class ManualTrading:
    def __init__(self, adapter):
        self.adapter = adapter
        self.path = adapter.db_path

    def _ticket(self, db, preview_id):
        if not isinstance(preview_id, str) or not re.fullmatch("[0-9a-f]{32}", preview_id):
            raise LiveError("invalid manual preview identifier")
        row = db.execute("SELECT * FROM manual_tickets WHERE preview_id=?", (preview_id,)).fetchone()
        if row is None:
            raise LiveError("manual preview not found in this account ledger")
        return row

    def status(self, preview_id):
        with _db(self.path, True) as db:
            db.execute("BEGIN")
            return _view(db, self._ticket(db, preview_id), self.adapter.clock())

    @staticmethod
    def _available(db):
        if db.execute("SELECT 1 FROM positions WHERE status NOT IN ('EMPTY','CLOSED')").fetchone():
            raise LiveError("automatic position is still open")
        if db.execute("SELECT 1 FROM orders WHERE state='PENDING'").fetchone():
            raise LiveError("automatic order is awaiting reconciliation")
        if db.execute("SELECT 1 FROM manual_tickets WHERE state='PENDING'").fetchone():
            raise LiveError("manual order is awaiting reconciliation")

    def _validate(self, market, side, qty, price, fee_rate, amount):
        rate = number(market["buy_fee_rate" if side == "BUY" else "sell_fee_rate"])
        if rate > fee_rate:
            raise LiveError("exchange commission increased; request a new preview")
        if (
            not self.adapter._valid(market, qty, price)
            or self.adapter._quantity(market, qty, price) != qty
            or snap(price, number(market["tick"], positive=True)) != price
        ):
            raise LiveError("order outside exchange price, lot or notional limits")
        if side == "BUY":
            if price < number(market["ask"]) or qty * price * (1 + rate) > min(
                amount, number(market["free_usdt"])
            ):
                raise LiveError("purchase exceeds free balance or quoted price limit")
        elif price > number(market["bid"]) or qty * (1 + number(market["sell_base_fee_rate"])) > min(
            amount, number(market["free_base"])
        ):
            raise LiveError("sale exceeds free base balance or quoted price limit")

    def preview(self, symbol, side, amount, limit_price=None):
        if (
            side not in ("BUY", "SELL")
            or not isinstance(symbol, str)
            or not re.fullmatch("[A-Z0-9]{1,24}USDT", symbol)
        ):
            raise LiveError("choose BUY or SELL on a native USDT spot symbol")
        amount = _owner_decimal(amount)
        explicit_price = None if limit_price is None else _owner_decimal(limit_price)
        with _db(self.path) as db:
            self._available(db)
        market = self.adapter.preflight(symbol)
        buy = side == "BUY"
        rate = number(market["buy_fee_rate" if buy else "sell_fee_rate"])
        price = explicit_price or number(market["ask" if buy else "bid"])
        tick = number(market["tick"], positive=True)
        price = snap(price, tick) if buy else snap(price, tick, ROUND_CEILING)
        if not price:
            raise LiveError("price is below the minimum tick")
        unit_cost = price * (1 + rate) if buy else 1 + number(market["sell_base_fee_rate"])
        qty = snap(amount / unit_cost, number(market["step"], positive=True))
        self._validate(market, side, qty, price, rate, amount)
        now = int(self.adapter.clock())
        preview_id = secrets.token_hex(16)
        with _db(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._available(db)
            db.execute(
                """INSERT INTO manual_tickets
                (preview_id,client_id,symbol,side,amount,qty,limit_px,fee_rate,created_at,expires_at,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,'PREVIEW')""",
                (
                    preview_id,
                    "m" + preview_id,
                    symbol,
                    side,
                    fmt(amount),
                    fmt(qty),
                    fmt(price),
                    fmt(rate),
                    now,
                    now + TTL,
                ),
            )
        return self.status(preview_id)

    def confirm(self, preview_id):
        ticket = self.status(preview_id)
        if ticket["state"] != "PREVIEW":
            return ticket
        api = self.adapter.transport.call
        try:
            with _db(self.path) as db:
                self._available(db)
            market = self.adapter.preflight(ticket["symbol"])
            qty, price = number(ticket["quantity"]), number(ticket["limit_price"])
            self._validate(
                market, ticket["side"], qty, price, number(ticket["fee_rate"]), number(ticket["amount"])
            )
            args = self.adapter._params(ticket["symbol"], ticket["side"], ticket["client_id"], qty, price)
            api("POST", "/api/v3/order/test", args)
        except LiveError:
            latest = self.status(preview_id)
            if latest["state"] != "PREVIEW":
                return latest
            raise
        with _db(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._ticket(db, preview_id)
            now = self.adapter.clock()
            if row["state"] != "PREVIEW" or not row["created_at"] <= now < row["expires_at"]:
                return _view(db, row, now)
            self._available(db)
            db.execute("UPDATE manual_tickets SET state='PENDING' WHERE preview_id=?", (preview_id,))
        if self.adapter.clock() >= ticket["expires_at"]:
            self._update(preview_id, "EXPIRED", "LOCAL_EXPIRED")
            return self.status(preview_id)
        try:
            result = api("POST", "/api/v3/order", args)
        except ExchangeError as exc:
            if exc.status == 400 and exc.code in {-1013, -1021, -1022, -1100, -1102, -1111}:
                self._update(preview_id, "DONE", "REJECTED", str(exc))
            else:
                self._update(preview_id, note=str(exc))
        except (LiveError, OSError):
            self._update(preview_id, note="Submission outcome unknown; reconcile this client ID")
        else:
            self._settle(preview_id, result)
        return self.status(preview_id)

    def _update(self, preview_id, state="PENDING", venue_status=None, note=None):
        with _db(self.path) as db, db:
            db.execute(
                """UPDATE manual_tickets SET state=?,venue_status=coalesce(?,venue_status),note=?
                   WHERE preview_id=? AND state='PENDING'""",
                (state, venue_status, note, preview_id),
            )

    def reconcile(self, preview_id):
        ticket = self.status(preview_id)
        if ticket["state"] != "PENDING":
            return ticket
        self.adapter._account(for_trade=False)
        try:
            result = self.adapter.transport.call(
                "GET", "/api/v3/order", {"symbol": ticket["symbol"], "origClientOrderId": ticket["client_id"]}
            )
        except LiveError:
            self._update(preview_id, note="Order not yet verified by the exchange")
        else:
            self._settle(preview_id, result)
        return self.status(preview_id)

    def _settle(self, preview_id, result):
        with _db(self.path) as db:
            row = self._ticket(db, preview_id)
        if row["state"] != "PENDING":
            return
        try:
            venue_id, status, filled, total = self.adapter.validate_order(row, row["symbol"], result)
            evidence = (
                self.adapter.verified_trades(row, row["symbol"], venue_id, filled, total)
                if status in TERMINAL
                else None
            )
        except (LiveError, KeyError, ValueError, OSError, TypeError, ArithmeticError):
            self._update(preview_id, note="Exchange order or fills could not be verified")
            return
        with _db(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._ticket(db, preview_id)
            if current["state"] != "PENDING" or not self.adapter._consistent_progress(
                current, venue_id, filled, total
            ):
                return
            if evidence is not None:
                db.executemany("INSERT INTO manual_trades VALUES(?,?,?,?,?,?,?,?)", evidence[0])
            db.execute(
                """UPDATE manual_tickets SET venue_status=?,venue_id=?,filled_qty=?,filled_usdt=?,state=?,note=?
                   WHERE preview_id=?""",
                (
                    status,
                    venue_id,
                    fmt(filled),
                    fmt(total),
                    "DONE" if evidence is not None else "PENDING",
                    "Awaiting complete exchange fills" if status in TERMINAL and evidence is None else None,
                    preview_id,
                ),
            )
