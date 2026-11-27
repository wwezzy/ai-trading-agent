"""Private, user-entered holdings valued with a shared cache of public spot bids."""

from __future__ import annotations

import json
import re
import threading
import time
from decimal import Decimal, localcontext

from backend.app.data.market import PublicMarket


MAX_POSITIONS = 100
MAX_QUOTE_AGE = 120
ASSET = re.compile(r"[A-Z0-9]{1,24}")
DECIMAL_INPUT = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
ZERO = Decimal(0)


class PortfolioConflict(Exception):
    """The user edited a different version of this portfolio."""


class MarketPrices:
    """One bulk request per minute shared by every account. Only symbols and prices are public."""

    def __init__(self, market=None):
        self.market = market if market is not None else PublicMarket(timeout=1.5)
        self._books = {}
        self._next = 0.0
        self._lock = threading.Lock()
        self._fetch = None

    def _refresh(self, event):
        try:
            books = self.market.books()
            with self._lock:
                self._books = books
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            # Keep the last observed prices and timestamps for an accurate stale label.
            pass
        finally:
            with self._lock:
                self._fetch = None
                event.set()

    def snapshot(self):
        with self._lock:
            now = time.monotonic()
            if now >= self._next and self._fetch is None:
                self._next = now + 60
                self._fetch = threading.Event()
                threading.Thread(target=self._refresh, args=(self._fetch,), daemon=True).start()
            if self._books or self._fetch is None:
                return self._books
            first = self._fetch
        first.wait(0.45)
        with self._lock:
            return self._books


def _decimal_input(value, *, allow_zero):
    if not isinstance(value, str) or not DECIMAL_INPUT.fullmatch(value):
        raise ValueError("Введите десятичное число: до 12 знаков до точки и после неё.")
    amount = Decimal(value)
    if not allow_zero and amount == ZERO:
        raise ValueError("Количество должно быть больше нуля.")
    return format(amount, "f")


def _asset(value):
    if not isinstance(value, str) or not ASSET.fullmatch(value.upper()) or not value.isascii():
        raise ValueError("Тикер актива должен содержать от 1 до 24 латинских букв или цифр.")
    return value.upper()


def _formatted(value):
    if value is None:
        return None
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _percent(part, whole):
    if not whole:
        return None
    rounded = format(part * 100 / whole, ".6f").rstrip("0").rstrip(".")
    return "0" if rounded == "-0" else rounded


class PortfolioService:
    def __init__(self, store, quotes=None, *, clock=time.time):
        self.store = store
        self.quotes = MarketPrices() if quotes is None else quotes
        self.clock = clock

    def _load(self, user_id):
        if not isinstance(user_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", user_id):
            raise ValueError("Недействительная сессия.")
        key = f"member:portfolio:{user_id}"
        raw = self.store.get(key)
        data = {"revision": 0, "positions": {}} if raw is None else json.loads(raw)
        return raw, data

    def view(self, user_id):
        _, data = self._load(user_id)
        return self._value(data)

    def upsert(self, user_id, payload):
        return self._edit(user_id, payload, remove=False)

    def remove(self, user_id, payload):
        return self._edit(user_id, payload, remove=True)

    def _edit(self, user_id, payload, *, remove):
        fields = {"revision", "asset"} if remove else {"revision", "asset", "quantity", "average_cost_usdt"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ValueError("Проверьте поля позиции.")
        revision = payload["revision"]
        if type(revision) is not int or not 0 <= revision < 2**53:
            raise ValueError("Требуется версия портфеля.")
        asset = _asset(payload["asset"])
        raw, data = self._load(user_id)
        if data["revision"] != revision:
            raise PortfolioConflict("Портфель уже изменился. Обновите позиции.")
        holdings = data["positions"]
        if remove:
            if asset not in holdings:
                raise ValueError("Позиция не найдена.")
            del holdings[asset]
        else:
            if asset not in holdings and len(holdings) >= MAX_POSITIONS:
                raise ValueError("В портфеле может быть до 100 активов.")
            holdings[asset] = {
                "quantity": _decimal_input(payload["quantity"], allow_zero=False),
                "average_cost_usdt": _decimal_input(payload["average_cost_usdt"], allow_zero=True),
            }
        data["revision"] = revision + 1
        new = json.dumps(data, separators=(",", ":"), sort_keys=True)
        if not self.store.cas_portfolio(user_id, raw, new):
            raise PortfolioConflict("Портфель уже изменился. Обновите позиции.")
        return self._value(data)

    def _value(self, data):
        holdings = data["positions"]
        books = self.quotes.snapshot() if holdings.keys() - {"USDT"} else {}
        now = int(self.clock())
        positions = []
        cost_total = priced_value = ZERO
        priced_count = 0
        # Two 24-digit user inputs can yield a 48-digit cost. Preserve all submitted decimals.
        with localcontext() as ctx:
            ctx.prec = 90
            for asset, holding in sorted(holdings.items()):
                quantity = Decimal(holding["quantity"])
                cost = quantity * Decimal(holding["average_cost_usdt"])
                stamp = None
                price = None
                status = "unavailable"
                if asset == "USDT":
                    status, price = "fresh", Decimal(1)
                elif book := books.get(asset + "USDT"):
                    if book.ts <= now:
                        stamp = book.ts
                        price = Decimal(str(book.bid))
                        status = "fresh" if now - stamp <= MAX_QUOTE_AGE else "stale"
                value = quantity * price if status == "fresh" else None
                pnl = value - cost if value is not None else None
                cost_total += cost
                if value is not None:
                    priced_value += value
                    priced_count += 1
                positions.append(
                    {
                        "asset": asset,
                        **holding,
                        "cost_usdt": _formatted(cost),
                        "quote_status": status,
                        "quote_as_of": stamp,
                        "price_usdt": _formatted(price),
                        "value_usdt": _formatted(value),
                        "pnl_usdt": _formatted(pnl),
                        "return_pct": _percent(pnl, cost) if pnl is not None else None,
                        "weight_pct": None,
                    }
                )
            complete = priced_count == len(positions)
            if complete and priced_value:
                for row in positions:
                    row["weight_pct"] = _percent(Decimal(row["value_usdt"]), priced_value)
            net = priced_value - cost_total if complete else None
            return {
                "revision": data["revision"],
                "as_of": now,
                "positions": positions,
                "totals": {
                    "cost_usdt": _formatted(cost_total),
                    "value_usdt": _formatted(priced_value) if complete else None,
                    "pnl_usdt": _formatted(net),
                    "return_pct": _percent(net, cost_total) if complete else None,
                    "priced_value_usdt": _formatted(priced_value),
                    "priced_positions": priced_count,
                    "total_positions": len(positions),
                    "complete": complete,
                },
            }
