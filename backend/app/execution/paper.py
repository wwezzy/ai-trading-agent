"""Atomic, local-only paper broker. All fills pass through the risk boundary in this module."""

import hashlib
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from backend.app.risk.policy import (
    D,
    EXPECTED_VALUE_VERSION,
    INTERVALS,
    LEGACY_PROBABILITY_VERSION,
    ONE,
    PROFIT_PROBABILITY_FLOOR,
    SYMBOLS,
    ZERO,
    Intent,
    RiskLimits,
    cap_order_size,
    ceil_step,
    check_candle,
    check_intent,
    entry_size,
    execution_price,
    floor_step,
    market_rules,
    net_return_margin,
    number,
    probability,
    quote_values,
    sell_without_dust,
    valid_symbol,
)


def _timestamp(now):
    return int(time.time()) if now is None else int(now)


def _json(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"), default=str, sort_keys=True)


def _row_id(*items):
    return hashlib.sha256(_json(items).encode()).hexdigest()[:32]


def _calendar(ts):
    date = datetime.fromtimestamp(ts, UTC).date()
    year, week, _ = date.isocalendar()
    return str(date), f"{year}-W{week:02d}"


def _equity(state):
    cash = number(state["cash"])
    p = state["position"]
    return cash + number(p["qty"]) * number(p["mark"]) if p else cash


def _marks(state, now, prior_equity):
    eq = _equity(state)
    day, week = _calendar(now)
    for period, tag in (("day", day), ("week", week)):
        if state[period] != tag:
            state[period], state[period + "_base"] = tag, str(prior_equity)
            state[period + "_lock"] = False
        loss_limit = state["limits"]["daily_loss" if period == "day" else "weekly_loss"]
        if eq <= number(state[period + "_base"]) * (ONE - number(loss_limit)):
            state[period + "_lock"] = True
    peak = max(number(state["peak"]), eq)
    dd = ONE - eq / peak
    state.update(peak=str(peak), drawdown=str(dd), max_drawdown=str(max(number(state["max_drawdown"]), dd)))
    if dd >= number(state["limits"]["drawdown"]):
        state["drawdown_latch"] = True
    state["last_ts"] = now


def _block(state, now, limits):
    eq = _equity(state)
    if state["kill"]:
        return "KILL_SWITCH"
    if state["drawdown_latch"]:
        return "MAX_DRAWDOWN"
    for period, limit in (("day", limits.daily_loss), ("week", limits.weekly_loss)):
        base = number(state[period + "_base"])
        if state.get(period + "_lock") or (base > 0 and ONE - eq / base >= number(limit)):
            return "DAILY_LOSS_LIMIT" if period == "day" else "WEEKLY_LOSS_LIMIT"
    if state["cooldown_until"] > now:
        return "LOSS_STREAK_COOLDOWN"
    if state["circuit_until"] > now:
        return "API_CIRCUIT_OPEN"
    return ""


def _public_position(p):
    if p is None:
        return []
    numeric = {"qty", "entry_price", "cost_basis", "mark", "stop_loss", "take_profit", "realized"}
    obj = {k: float(v) if k in numeric and v is not None else v for k, v in p.items()}
    obj["unrealized_pnl"] = float(number(p["qty"]) * number(p["mark"]) - number(p["cost_basis"]))
    return [obj]


def _safe_float(value):
    try:
        return float(number(value))
    except ValueError:
        return None


class PaperBroker:
    def __init__(
        self,
        db_path,
        capital=20.0,
        *,
        active=frozenset(),
        limits=RiskLimits(),
        minimum_profit_probability=None,
        expected_value_policy=False,
    ):
        amount = number(capital)
        if amount <= ZERO:
            raise ValueError("INVALID_CAPITAL")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        deadlines = dict(active) if isinstance(active, dict) else dict.fromkeys(active)
        self._active = {
            key: (expiry, "USDT" if key[0].endswith("USDT") else None) for key, expiry in deadlines.items()
        }
        self._minimum_profit_probability = probability(minimum_profit_probability)
        if type(expected_value_policy) is not bool or (
            expected_value_policy and minimum_profit_probability is not None
        ):
            raise ValueError("INVALID_ENTRY_POLICY")
        self._expected_value_policy = expected_value_policy
        if minimum_profit_probability is not None and (
            self._minimum_profit_probability is None
            or not PROFIT_PROBABILITY_FLOOR <= self._minimum_profit_probability < ONE
        ):
            raise ValueError("INVALID_PROFIT_PROBABILITY_THRESHOLD")
        self._limits = limits
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS paper_state(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_fills(id TEXT PRIMARY KEY, ts INTEGER NOT NULL, data TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS paper_fills_ts ON paper_fills(ts);
                CREATE TABLE IF NOT EXISTS paper_decisions(id TEXT PRIMARY KEY, ts INTEGER NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_requests(id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_equity(ts INTEGER PRIMARY KEY, equity REAL NOT NULL, cash REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_daily(day INTEGER PRIMARY KEY, ts INTEGER NOT NULL, equity REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_events(id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
            """)
            con.execute("BEGIN IMMEDIATE")
            if not con.execute("SELECT 1 FROM paper_daily LIMIT 1").fetchone():
                con.execute("""
                    INSERT INTO paper_daily(day,ts,equity)
                    SELECT e.ts/86400,e.ts,e.equity FROM paper_equity e
                    JOIN (SELECT MAX(ts) AS ts FROM paper_equity GROUP BY ts/86400) ends
                    ON e.ts=ends.ts""")
            state = {
                "capital": str(amount),
                "cash": str(amount),
                "position": None,
                "peak": str(amount),
                "max_drawdown": "0",
                "drawdown": "0",
                "day": "",
                "week": "",
                "day_base": str(amount),
                "week_base": str(amount),
                "kill": False,
                "drawdown_latch": False,
                "losses": 0,
                "cooldown_until": 0,
                "circuit_until": 0,
                "failures": 0,
                "last_ts": 0,
                "limits": asdict(limits),
                "depth": {},
                "last_quote": {},
            }
            con.execute("INSERT OR IGNORE INTO paper_state VALUES(1,?)", (_json(state),))
            existing = self._state(con)
            if number(existing["capital"]) != amount or existing["limits"] != asdict(limits):
                raise ValueError("PORTFOLIO_CONFIGURATION_MISMATCH")
            prior_floor = self._account_probability_floor(existing)
            installed = self._stored_entry_policy(existing)
            if self._expected_value_policy and not installed:
                existing["entry_policy_version"], existing["entry_model_version"] = EXPECTED_VALUE_VERSION
                con.execute("UPDATE paper_state SET data=? WHERE id=1", (_json(existing),))
                self._event(con, _timestamp(None), "ENTRY_POLICY_INSTALLED", EXPECTED_VALUE_VERSION[0])
            elif (
                not installed
                and self._minimum_profit_probability is not None
                and (prior_floor is None or self._minimum_profit_probability > prior_floor)
            ):
                existing["minimum_profit_probability"] = str(self._minimum_profit_probability)
                con.execute("UPDATE paper_state SET data=? WHERE id=1", (_json(existing),))
            self._reconcile(con, existing)
            con.commit()
        finally:
            con.close()

    def _connect(self):
        return sqlite3.connect(self.db_path, timeout=20, isolation_level=None)

    @staticmethod
    def _account_probability_floor(state):
        if "minimum_profit_probability" not in state:
            return None
        floor = number(state["minimum_profit_probability"])
        if not PROFIT_PROBABILITY_FLOOR <= floor < ONE:
            raise ValueError("INVALID_STORED_PROFIT_PROBABILITY_THRESHOLD")
        return floor

    @staticmethod
    def _stored_entry_policy(state):
        if "entry_policy_version" not in state and "entry_model_version" not in state:
            return None
        version = state.get("entry_policy_version"), state.get("entry_model_version")
        if version != EXPECTED_VALUE_VERSION:
            raise ValueError("UNKNOWN_STORED_ENTRY_POLICY")
        return version

    def set_probability_universe(self, symbols, strategy_version: str, model_version: str):
        """Replace this armed broker's hourly entry permissions from a trusted exchange listing."""
        if self._minimum_profit_probability is None and not self._expected_value_policy:
            raise ValueError("PROFIT_PROBABILITY_POLICY_DISABLED")
        if self._expected_value_policy and (strategy_version, model_version) != EXPECTED_VALUE_VERSION:
            raise ValueError("ENTRY_POLICY_VERSION_MISMATCH")
        if isinstance(symbols, (str, bytes)) or not all(
            isinstance(v, str) and 0 < len(v) <= 140 for v in (strategy_version, model_version)
        ):
            raise ValueError("INVALID_PROFIT_UNIVERSE")
        members = (
            dict(symbols)
            if isinstance(symbols, dict)
            else {
                symbol: "USDT" if valid_symbol(symbol) and symbol.endswith("USDT") else None for symbol in symbols
            }
        )
        if not all(
            valid_symbol(symbol) and (asset is None or isinstance(asset, str) and asset.isalnum())
            for symbol, asset in members.items()
        ):
            raise ValueError("INVALID_PROFIT_UNIVERSE")
        self._active = {
            (symbol, "1h", strategy_version, model_version): (None, asset) for symbol, asset in members.items()
        }

    @staticmethod
    def _state(con):
        return json.loads(con.execute("SELECT data FROM paper_state WHERE id=1").fetchone()[0])

    @staticmethod
    def _reconcile(con, state):
        last = con.execute("SELECT data FROM paper_fills ORDER BY rowid DESC LIMIT 1").fetchone()
        p = state["position"]
        qty, cost = (number(p["qty"]), number(p["cost_basis"])) if p else (ZERO, ZERO)
        cash = number(state["cash"])
        if last:
            fill = json.loads(last[0])
            correct = (
                number(fill["cash_after"]) == cash
                and number(fill["qty_after"]) == qty
                and number(fill["cost_after"]) == cost
                and (not p or p["symbol"] == fill["symbol"])
            )
        else:
            correct = cash == number(state["capital"]) and not p
        if not correct or min(qty, cost, cash) < ZERO:
            raise ValueError("PORTFOLIO_RECONCILIATION_FAILED")

    @contextmanager
    def _transaction(self):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            state = self._state(con)
            self._reconcile(con, state)
            yield con, state
            con.execute("UPDATE paper_state SET data=? WHERE id=1", (_json(state),))
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    @staticmethod
    def _event(con, now, kind, detail):
        con.execute("INSERT INTO paper_events(ts,kind,detail) VALUES(?,?,?)", (now, kind, detail[:300]))

    def set_kill(self, enabled, now=None):
        if type(enabled) is not bool:
            raise ValueError("INVALID_KILL_SWITCH")
        now = _timestamp(now)
        with self._transaction() as (con, s):
            s["kill"] = enabled
            if enabled and s["position"]:
                s["position"]["exit_reason"] = "KILL_SWITCH"
            self._event(con, now, "KILL_SWITCH", "ON" if enabled else "OFF")

    def record_failure(self, reason, now=None, *, symbol=None):
        now = _timestamp(now)
        with self._transaction() as (con, s):
            if valid_symbol(symbol):
                counts = s.setdefault("symbol_failures", {})
                counts[symbol] = counts.get(symbol, 0) + 1
                failures = counts[symbol]
            else:
                s["failures"] += 1
                failures = s["failures"]
            self._event(con, now, "DATA_FAILURE", str(reason))
            if failures >= self._limits.failure_limit:
                s["circuit_until"] = max(s["circuit_until"], now + self._limits.failure_pause_seconds)
                self._event(con, now, "CIRCUIT_OPEN", "Market data failures")

    def protect(self, quote, rules, now=None, *, route=None):
        """Apply quote-level protection even with no candle, prediction, strategy or fresh signal."""
        return self._tick(None, quote, rules, None, _timestamp(now), None, route)

    def position(self, symbol=None):
        con = self._connect()
        try:
            p = self._state(con)["position"]
            return _public_position(p)[0] if p and (symbol is None or p["symbol"] == symbol) else None
        finally:
            con.close()

    def process(self, *, candle, quote, rules, intent, now=None, cycle_id=None, route=None):
        return self._tick(candle, quote, rules, intent, _timestamp(now), cycle_id, route)

    def _tick(self, candle, quote, rules, intent, now, cycle_id, route):
        symbol = getattr(quote, "symbol", None) or getattr(candle, "symbol", "")
        candle_ts = getattr(candle, "ts", 0)
        interval = getattr(candle, "interval", "")
        is_signal = intent is not None
        intent = intent or Intent()
        request_key = _row_id(symbol, cycle_id) if cycle_id is not None else None
        with self._transaction() as (con, s):
            if request_key:
                old = con.execute("SELECT data FROM paper_requests WHERE id=?", (request_key,)).fetchone()
                if old:
                    return json.loads(old[0])
            ref = _row_id(symbol, interval, candle_ts, intent.action)
            profit_chance = probability(intent.profit_probability)
            installed = self._stored_entry_policy(s)
            versions = intent.strategy_version, intent.model_version
            floor = None if installed else self._account_probability_floor(s)
            if not installed and versions == LEGACY_PROBABILITY_VERSION:
                floor = max(floor or ZERO, PROFIT_PROBABILITY_FLOOR)
            try:
                edge = net_return_margin(intent.expected_net_return, intent.uncertainty)
            except ValueError:
                edge = None
            result = {
                "signal_id": ref,
                "timestamp": now,
                "symbol": symbol,
                "asset": symbol,
                "interval": interval,
                "candle_ts": candle_ts,
                "action": "NO_TRADE",
                "status": "OBSERVED",
                "reason": "",
                "signal_reason": str(intent.reason)[:300],
                "strategy_version": str(intent.strategy_version)[:140],
                "model_version": str(intent.model_version)[:140],
                "confidence": _safe_float(intent.confidence),
                "entry_regime": intent.entry_regime
                if intent.entry_regime in ("bull", "bear", "sideways")
                else None,
                "profit_probability": float(profit_chance) if profit_chance is not None else None,
                "minimum_profit_probability": _safe_float(floor),
                "entry_rule": "positive_net_expectancy" if installed else None,
                "net_edge": _safe_float(edge),
                "expected_net_return": _safe_float(intent.expected_net_return),
                "uncertainty": _safe_float(intent.uncertainty),
                "expires_at": _safe_float(intent.expires_at),
                "proposed_position_size": None,
                "estimated_risk": None,
                "stop_loss": None,
                "take_profit": None,
            }
            if isinstance(intent.profit_probability, D) and profit_chance is not None:
                result["profit_probability_decimal"] = str(profit_chance)
            prior = _equity(s)
            marked = False
            try:
                if now < s["last_ts"]:
                    raise ValueError("OUT_OF_ORDER_TICK")
                bid, ask, bid_qty, ask_qty = quote_values(quote, now, self._limits)
                active = self._active
                p = s["position"]
                if route is not None and (
                    route.quote != quote or route.rules != rules or route.limits != self._limits
                ):
                    raise ValueError("CONVERSION_QUOTE_MISMATCH")
                if p and p["symbol"] == symbol and p.get("requires_route", False) != (route is not None):
                    raise ValueError("POSITION_CONVERSION_ROUTE_MISMATCH")
                if p and p["symbol"] == symbol and route is not None and p.get("quote_asset") != route.currency:
                    raise ValueError("POSITION_CONVERSION_ROUTE_MISMATCH")
                if (
                    self._minimum_profit_probability is None
                    and not self._expected_value_policy
                    and symbol not in SYMBOLS
                    and not (p and p["symbol"] == symbol)
                    and not any(key[0] == symbol for key in active)
                ):
                    raise ValueError("UNKNOWN_SYMBOL")
                if quote.ts < s["last_quote"].get(symbol, 0):
                    raise ValueError("OUT_OF_ORDER_QUOTE")
                s["last_quote"][symbol] = quote.ts
                if p and p["symbol"] == symbol:
                    p["mark"] = str(bid)
                marked = not p or p["symbol"] == symbol
                if marked:
                    _marks(s, now, prior)
                forced = self._exit_reason(s, symbol, bid, now)
                if forced:
                    p["exit_reason"] = forced
                    key = _row_id("protect", p["id"], quote.ts)
                    self._order(con, s, quote, rules, intent, "SELL", key, forced, now, result, route=route)
                elif not is_signal:
                    result.update(action="HOLD" if p else "NO_TRADE", reason="PROTECTION_CHECK")
                elif intent.action in {"HOLD", "NO_TRADE"}:
                    check_candle(candle, quote, now)
                    result.update(
                        action="HOLD" if p and p["symbol"] == symbol else "NO_TRADE",
                        reason=str(intent.reason or intent.action)[:300],
                    )
                    s["failures"] = 0
                    s.setdefault("symbol_failures", {})[symbol] = 0
                elif intent.action in {"BUY", "SELL", "REDUCE_POSITION"}:
                    check_candle(candle, quote, now)
                    check_intent(intent, candle, now)
                    s["failures"] = 0
                    s.setdefault("symbol_failures", {})[symbol] = 0
                    if con.execute("SELECT 1 FROM paper_fills WHERE id=?", (ref,)).fetchone():
                        raise ValueError("DUPLICATE_ORDER")
                    if intent.action == "BUY":
                        reason = _block(s, now, self._limits)
                        if reason:
                            raise ValueError(reason)
                        if installed:
                            if not self._expected_value_policy or versions != installed:
                                raise ValueError("ENTRY_POLICY_VERSION_MISMATCH")
                            if edge is None or edge <= ZERO:
                                raise ValueError("INSUFFICIENT_NET_EDGE")
                        elif versions == EXPECTED_VALUE_VERSION:
                            raise ValueError("EXPECTED_VALUE_POLICY_DISABLED")
                        version = (symbol, interval, intent.strategy_version, intent.model_version)
                        if version not in active:
                            raise ValueError("STRATEGY_NOT_ACTIVE")
                        deadline, quote_asset = active[version]
                        if deadline is not None and now > deadline:
                            raise ValueError("STRATEGY_APPROVAL_EXPIRED")
                        if (quote_asset != "USDT") != (route is not None):
                            raise ValueError(
                                "CONVERSION_ROUTE_REQUIRED" if route is None else "UNEXPECTED_CONVERSION_ROUTE"
                            )
                        if route is not None and quote_asset is not None and route.currency != quote_asset:
                            raise ValueError("CONVERSION_CURRENCY_MISMATCH")
                        if floor is not None:
                            if profit_chance is None:
                                raise ValueError("INVALID_PROFIT_PROBABILITY")
                            if profit_chance <= floor:
                                raise ValueError("PROFIT_PROBABILITY_THRESHOLD")
                        if now > candle.ts + INTERVALS[interval] + 90:
                            raise ValueError("NEXT_OPEN_ENTRY_WINDOW_PASSED")
                        if p:
                            raise ValueError("MAX_POSITIONS")
                        if s.get("last_exit", {}).get(symbol, 0) >= candle.ts + INTERVALS[interval]:
                            raise ValueError("ALREADY_EXITED_THIS_BAR")
                    elif not p or p["symbol"] != symbol:
                        raise ValueError("NO_POSITION")
                    elif (p["strategy_version"], p["model_version"], p["interval"]) != (
                        intent.strategy_version,
                        intent.model_version,
                        interval,
                    ):
                        raise ValueError("POSITION_STRATEGY_MISMATCH")
                    self._order(
                        con,
                        s,
                        quote,
                        rules,
                        intent,
                        intent.action,
                        ref,
                        intent.reason or intent.action,
                        now,
                        result,
                        candle,
                        route=route,
                    )
                else:
                    raise ValueError("INVALID_ACTION")
            except (ValueError, AttributeError, TypeError, ArithmeticError) as exc:
                # The policy path validates everything before writing a fill. Database errors roll back.
                if (
                    str(exc) == "PARTIAL_EXIT_WOULD_LEAVE_DUST"
                    and intent.action == "SELL"
                    and intent.limit_price is None
                    and s["position"]
                    and not s["position"]["exit_reason"]
                ):
                    s["position"]["exit_reason"] = str(intent.reason or "SELL")[:300]
                result.update(
                    status="REJECTED", reason=str(exc)[:300] if isinstance(exc, ValueError) else "INVALID_INPUT"
                )
            if marked:
                _marks(s, now, prior)
                con.execute(
                    "INSERT OR REPLACE INTO paper_equity VALUES(?,?,?)", (now, float(_equity(s)), float(s["cash"]))
                )
                con.execute(
                    "INSERT OR REPLACE INTO paper_daily VALUES(?,?,?)", (now // 86400, now, float(_equity(s)))
                )
            if is_signal or result["reason"] != "PROTECTION_CHECK":
                log_key = _row_id(
                    ref,
                    result["status"],
                    result["reason"],
                    result.get("fill_id"),
                    None if is_signal else getattr(quote, "ts", now),
                )
                con.execute("INSERT OR IGNORE INTO paper_decisions VALUES(?,?,?)", (log_key, now, _json(result)))
            if request_key:
                con.execute("INSERT INTO paper_requests VALUES(?,?)", (request_key, _json(result)))
            return result

    def _exit_reason(self, state, symbol, bid, now):
        p = state["position"]
        if not p or p["symbol"] != symbol:
            return ""
        if p["exit_reason"]:
            return p["exit_reason"]
        block = _block(state, now, self._limits)
        if block and block != "API_CIRCUIT_OPEN":
            return block
        if bid <= number(p["stop_loss"]):
            return "STOP_LOSS"
        if p["take_profit"] is not None and bid >= number(p["take_profit"]):
            return "TAKE_PROFIT"
        if number(p["qty"]) * bid > _equity(state) * number(self._limits.max_exposure):
            return "MAX_EXPOSURE"
        if now >= p["opened_at"] + 4 * INTERVALS[p["interval"]]:
            return "HOLDING_HORIZON"
        return ""

    def _routed_fill(self, route, side, requested, step, state, stop, now, sell_minimum):
        """Price both legs against unconsumed depth and enforce risk on executable net proceeds."""
        consumed = {}
        for name, entry in state["depth"].items():
            if entry["ts"] >= now - self._limits.quote_age_seconds:
                symbol, book_side = name.rsplit("/", 1)
                consumed[(symbol, book_side, entry["ts"])] = number(entry["qty"])
        cash = number(state["cash"])
        equity = _equity(state)
        maximum_exposure = number(self._limits.max_exposure)
        risk_budget = equity * number(self._limits.risk_per_trade)
        desired = requested
        risk = ZERO
        for _ in range(8):
            fill = route.fill(side, desired, max_cash=cash if side == "BUY" else None, consumed=consumed)
            qty, price, fee, delta = map(number, (fill.qty, fill.price, fill.fee, fill.cash_delta))
            if not ZERO < qty <= desired or qty % step or price <= ZERO or fee < ZERO:
                raise ValueError("INVALID_CONVERSION_FILL")
            expected_delta = -(qty * price + fee) if side == "BUY" else qty * price - fee
            if (side == "BUY" and delta >= ZERO) or (side == "SELL" and delta <= ZERO):
                raise ValueError("INVALID_CONVERSION_FILL")
            if abs(delta - expected_delta) > max(D("1e-16"), abs(delta) * D("1e-18")):
                raise ValueError("CONVERSION_CASH_MISMATCH")
            if side == "SELL":
                safe_qty = sell_without_dust(number(state["position"]["qty"]), qty, sell_minimum, step)
                if safe_qty < qty:
                    desired = safe_qty
                    continue
                break
            liquidation = route.fill("SELL", qty, consumed=consumed)
            if liquidation.qty != qty or number(liquidation.cash_delta) <= ZERO:
                raise ValueError("INSUFFICIENT_CONVERSION_EXIT_LIQUIDITY")
            spent = -delta
            if spent > cash:
                raise ValueError("INSUFFICIENT_CASH")
            risk = spent * stop + max(ZERO, spent - liquidation.cash_delta)
            mark = qty * number(route.quote.bid)
            exposure_basis = max(qty * price, (ONE - maximum_exposure) * mark + maximum_exposure * spent)
            ratio = min(risk_budget / risk, equity * maximum_exposure / exposure_basis)
            if ratio >= ONE:
                break
            desired = floor_step(min(qty - step, qty * ratio), step)
            if desired <= ZERO:
                raise ValueError("CONVERSION_RISK_LIMIT")
        else:
            raise ValueError("CONVERSION_RISK_LIMIT")
        updates = {}
        for leg in fill.legs:
            name = leg["symbol"] + "/" + leg["side"]
            ts = leg["ts"]
            previous = updates.get(name, state["depth"].get(name, {}))
            if ts < previous.get("ts", 0) or not now - self._limits.quote_age_seconds <= ts <= now:
                raise ValueError("STALE_CONVERSION_LEG")
            used = number(previous["qty"]) if ts == previous.get("ts") else ZERO
            updates[name] = {"ts": ts, "qty": str(used + number(leg["qty"]))}
        return fill, updates, risk

    def _order(self, con, s, quote, rules, intent, action, key, reason, now, result, candle=None, *, route=None):
        if con.execute("SELECT 1 FROM paper_fills WHERE id=?", (key,)).fetchone():
            raise ValueError("DUPLICATE_ORDER")
        minimum, step, min_notional = market_rules(rules)
        bid, ask, bid_qty, ask_qty = quote_values(quote, now, self._limits)
        fee, slip = number(self._limits.fee_rate), number(self._limits.slippage)
        tick = number(getattr(rules, "tick_size", 0))
        buy = action == "BUY"
        side = "BUY" if buy else "SELL"
        depth_key = quote.symbol + "/" + side
        old_depth = s["depth"].get(depth_key, {})
        if route is None and old_depth.get("ts", 0) > quote.ts:
            raise ValueError("OUT_OF_ORDER_QUOTE")
        consumed = number(old_depth["qty"]) if old_depth.get("ts") == quote.ts else ZERO
        remaining_depth = max(ZERO, (ask_qty if buy else bid_qty) - (consumed if route is None else ZERO))
        p = s["position"]
        cash = number(s["cash"])
        if buy:
            stop = number(intent.stop_fraction)
            price, target = entry_size(_equity(s), cash, bid, ask, stop, self._limits, number(candle.close), tick)
            spread = (ask - bid) / ((ask + bid) / 2)
            impact = (price / ask - ONE) + (ONE - execution_price(bid, slip, tick, False) / bid)
            revised_net = number(intent.expected_net_return)
            if self._minimum_profit_probability is None and not self._expected_value_policy:
                # Legacy research models use a fixed 32 bps; the profit forecast uses this quote's costs.
                revised_net -= max(ZERO, spread + 2 * fee + impact - D("0.0032"))
            result["expected_net_return"] = float(revised_net)
            if revised_net <= number(intent.uncertainty):
                raise ValueError("INSUFFICIENT_NET_EDGE_AT_QUOTE")
            result["net_edge"] = float(revised_net - number(intent.uncertainty))
            stop_loss = price * (ONE - stop)
            profit = None if intent.take_profit is None else number(intent.take_profit)
            if profit is not None and profit <= price:
                raise ValueError("INVALID_TAKE_PROFIT")
        else:
            price = execution_price(bid, slip, tick, False)
            target = number(p["qty"]) / (2 if action == "REDUCE_POSITION" else 1)
        target = floor_step(target, step)
        qty = floor_step(cap_order_size(min(remaining_depth, target), price, rules), step)
        result["proposed_position_size"] = float(target)
        if buy:
            result.update(
                stop_loss=float(stop_loss),
                estimated_risk=float(target * ask * (stop + 2 * fee + impact + spread)),
                take_profit=float(profit) if profit is not None else None,
            )
        if target < minimum or target * price < min_notional:
            raise ValueError("MINIMUM_ORDER")
        if qty <= 0 or qty < minimum or qty * price < min_notional:
            raise ValueError("INSUFFICIENT_LIQUIDITY")
        sell_minimum = None
        if not buy:
            sell_minimum = ceil_step(max(minimum, min_notional / price), step)
            if route is None:
                qty = sell_without_dust(number(p["qty"]), qty, sell_minimum, step)
            else:
                sell_minimum = max(sell_minimum, route.minimum_sell_qty())
        notional = price * qty
        commission = notional * fee
        cash_delta = -(notional + commission) if buy else notional - commission
        legs, residue, bridge_fee = [], None, ZERO
        depth_updates = {depth_key: {"ts": quote.ts, "qty": str(consumed + qty)}}
        if route is not None:
            routed, depth_updates, risk = self._routed_fill(
                route, side, qty, step, s, stop if buy else None, now, sell_minimum
            )
            qty, price, commission, cash_delta = routed.qty, routed.price, routed.fee, routed.cash_delta
            notional = price * qty
            legs, residue = routed.legs, routed.residue
            bridge_fee = number(routed.bridge_fee_usdt)
            if buy:
                stop_loss = price * (ONE - stop)
                if profit is not None and profit <= price:
                    raise ValueError("INVALID_TAKE_PROFIT")
                result.update(stop_loss=float(stop_loss), estimated_risk=float(risk))
        # Marketable IOC limits take liquidity at the modeled executable price, with no queue assumptions.
        order_limit = intent.limit_price if candle is not None else None
        if order_limit is not None:
            cap = number(order_limit)
            if cap <= ZERO or (tick > ZERO and cap % tick):
                raise ValueError("INVALID_LIMIT_PRICE")
            if (buy and price > cap) or (not buy and price < cap):
                raise ValueError("LIMIT_NOT_MARKETABLE")
        realized = ZERO
        closed = False
        outcome = None
        if buy:
            spent = -cash_delta
            if spent > cash:
                raise ValueError("INSUFFICIENT_CASH")
            cash -= spent
            p = {
                "id": key,
                "symbol": quote.symbol,
                "qty": str(qty),
                "entry_price": str(price),
                "mark": str(bid),
                "cost_basis": str(spent),
                "stop_loss": str(stop_loss),
                "take_profit": str(profit) if profit is not None else None,
                "opened_at": now,
                "strategy_version": intent.strategy_version,
                "model_version": intent.model_version,
                "interval": candle.interval,
                "requires_route": route is not None,
                "quote_asset": route.currency if route is not None else "USDT",
                "bridge_symbol": route.bridge.symbol if route is not None else None,
                "bridge_inverse": route.inverse if route is not None else False,
                "entry_regime": result["entry_regime"],
                "expected_net_return": result["expected_net_return"],
                "uncertainty": result["uncertainty"],
                "net_edge": result["net_edge"],
                "realized": "0",
                "exit_reason": "",
            }
        else:
            old_qty, old_cost = number(p["qty"]), number(p["cost_basis"])
            sold_cost = old_cost if qty == old_qty else old_cost * qty / old_qty
            proceeds = cash_delta
            realized = proceeds - sold_cost
            cash += proceeds
            rest, rest_cost = old_qty - qty, old_cost - sold_cost
            closed = not rest
            total_pnl = realized + number(p["realized"])
            p.update(qty=str(rest), cost_basis=str(rest_cost), realized=str(total_pnl))
            if action == "SELL" and not closed:
                p["exit_reason"] = str(reason)[:300]
            if closed:
                s.setdefault("last_exit", {})[quote.symbol] = now
                outcome = float(total_pnl)
                if total_pnl < 0:
                    s["losses"] += 1
                    if s["losses"] >= self._limits.consecutive_losses:
                        s["cooldown_until"] = now + self._limits.cooldown_seconds
                        s["losses"] = 0
                else:
                    s["losses"] = 0
        fill = {
            "id": key,
            "mode": "PAPER",
            "timestamp": now,
            "symbol": quote.symbol,
            "action": side,
            "profit_probability": result["profit_probability"] if buy else None,
            "status": "PARTIAL" if qty < target or (action == "SELL" and not closed) else "FILLED",
            "qty": float(qty),
            "requested_qty": float(target),
            "price": float(price),
            "fee": float(commission + bridge_fee),
            "slippage_cost": float(max(ZERO, qty * abs(price - (ask if buy else bid)) - bridge_fee)),
            "spread_cost": float(qty * (ask - bid) / 2),
            "notional": float(notional),
            "realized_pnl": float(realized),
            "position_pnl": outcome,
            "position_id": p["id"],
            "strategy_version": p["strategy_version"],
            "entry_regime": p.get("entry_regime"),
            "expected_net_return": p.get("expected_net_return"),
            "uncertainty": p.get("uncertainty"),
            "net_edge": p.get("net_edge"),
            "model_version": p["model_version"],
            "requires_route": p.get("requires_route", False),
            "quote_asset": p.get("quote_asset", "USDT"),
            "order_type": "LIMIT_IOC" if order_limit is not None else "MARKET_IOC",
            "reason": str(reason)[:300],
            "bid": float(bid),
            "ask": float(ask),
            "quote_ts": quote.ts,
            "qty_after": "0" if closed else p["qty"],
            "cost_after": "0" if closed else p["cost_basis"],
            "cash_after": str(cash),
        }
        if route is not None:
            fill.update(legs=legs, conversion_residue=residue, cash_delta=str(cash_delta))
        s.update(position=None if closed else p, cash=str(cash))
        s["depth"].update(depth_updates)
        con.execute("INSERT INTO paper_fills VALUES(?,?,?)", (key, now, _json(fill)))
        result.update(
            action="EMERGENCY_STOP" if reason == "KILL_SWITCH" else action,
            status=fill["status"],
            reason=fill["reason"],
            fill_id=key,
            strategy_version=p["strategy_version"],
            model_version=p["model_version"],
            stop_loss=float(p["stop_loss"]),
            fill_price=float(price),
            filled_qty=float(qty),
        )
        self._event(con, now, "FILL", f"{side} {quote.symbol} {qty} @ {price}")

    def snapshot(self, now=None):
        now = _timestamp(now)
        con = self._connect()
        try:
            con.execute("BEGIN")
            s = self._state(con)
            self._reconcile(con, s)
            eq = _equity(s)
            cap = number(s["capital"])
            pos = _public_position(s["position"])

            def latest(table):
                return [
                    json.loads(r[0])
                    for r in con.execute("SELECT data FROM " + table + " ORDER BY rowid DESC LIMIT 150")
                ]

            trades = latest("paper_fills")
            decisions = latest("paper_decisions")
            events = [
                dict(timestamp=a, kind=b, detail=c)
                for a, b, c in con.execute("SELECT ts,kind,detail FROM paper_events ORDER BY id DESC LIMIT 150")
            ]
            history = [
                dict(timestamp=a, equity=b, cash=c)
                for a, b, c in reversed(
                    con.execute("SELECT ts,equity,cash FROM paper_equity ORDER BY ts DESC LIMIT 500").fetchall()
                )
            ]
            aggregates = con.execute("""
                SELECT COUNT(*), COUNT(json_extract(data,'$.position_pnl')),
                       SUM(CASE WHEN json_extract(data,'$.position_pnl')>0 THEN 1 ELSE 0 END),
                       SUM(MAX(0,COALESCE(json_extract(data,'$.position_pnl'),0))),
                       SUM(MAX(0,-COALESCE(json_extract(data,'$.position_pnl'),0))),
                       SUM(json_extract(data,'$.fee')),SUM(json_extract(data,'$.slippage_cost')),
                       SUM(json_extract(data,'$.realized_pnl')),SUM(json_extract(data,'$.notional')),
                       SUM(json_extract(data,'$.spread_cost')) FROM paper_fills""").fetchone()
            fills, closed, wins, gains, losses, fees, slippage, realized, turnover, spread = aggregates
            day, week = _calendar(now)
            day_base = number(s["day_base"]) if s["day"] == day else eq
            week_base = number(s["week_base"]) if s["week"] == week else eq
            pnl = eq - cap
            exposure = (eq - number(s["cash"])) / eq if eq else ZERO
            return {
                "mode": "PAPER",
                "initial_capital": float(cap),
                "cash": float(s["cash"]),
                "equity": float(eq),
                "total_pnl": float(pnl),
                "total_return": float(pnl / cap),
                "daily_pnl": float(eq - day_base),
                "weekly_pnl": float(eq - week_base),
                "daily_risk_consumption": max(0, float((day_base - eq) / day_base) / self._limits.daily_loss)
                if day_base
                else None,
                "exposure": float(exposure),
                "drawdown": float(s["drawdown"]),
                "max_drawdown": float(s["max_drawdown"]),
                "kill_switch": s["kill"],
                "drawdown_latch": s["drawdown_latch"],
                "cooldown_until": s["cooldown_until"],
                "circuit_until": s["circuit_until"],
                "consecutive_losses": s["losses"],
                "limits": s["limits"],
                "minimum_profit_probability": None
                if self._stored_entry_policy(s)
                else _safe_float(self._account_probability_floor(s)),
                "entry_policy_version": s.get("entry_policy_version"),
                "entry_model_version": s.get("entry_model_version"),
                "entry_rule": "positive_net_expectancy" if self._stored_entry_policy(s) else None,
                "positions": pos,
                "decisions": decisions,
                "trades": trades,
                "events": events,
                "equity_history": history,
                "last_update": s["last_ts"] or None,
                "fill_count": fills,
                "closed_trades": closed,
                "win_rate": wins / closed if closed else None,
                "profit_factor": gains / losses if losses else None,
                "expectancy": ((gains or 0) - (losses or 0)) / closed if closed else None,
                "realized_pnl": realized or 0.0,
                "total_fees": fees or 0.0,
                "total_slippage": slippage or 0.0,
                "total_spread_cost": spread or 0.0,
                "turnover_notional": turnover or 0.0,
                "gross_pnl_before_estimated_costs": float(pnl) + (fees or 0) + (slippage or 0) + (spread or 0),
                "sharpe_ratio": self._sharpe(con, now),
                "mark_timestamps": s["last_quote"],
            }
        finally:
            con.close()

    @staticmethod
    def _sharpe(con, now):
        # Require 30 complete, consecutive UTC day-end observation pairs.
        daily = con.execute(
            "SELECT day,equity FROM paper_daily WHERE day < ? ORDER BY day", (now // 86400,)
        ).fetchall()
        if len(daily) < 31 or any(b[0] != a[0] + 1 or a[1] <= 0 for a, b in zip(daily, daily[1:])):
            return None
        returns = [b[1] / a[1] - 1 for a, b in zip(daily, daily[1:])]
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        return mean / math.sqrt(var) * math.sqrt(365) if var > 0 else None
