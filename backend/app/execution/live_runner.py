"""Explicit operator entry point for a single capped Binance Kazakhstan spot allocation."""

import argparse
import json
import logging
import sqlite3
import sys
import time
import tomllib
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from ..data.market import MarketRules, PublicMarket, Quote
from ..research.profit_probability import HORIZON, HISTORY, EDGE_MODEL_VERSION, EDGE_STRATEGY, expectancy_signal
from ..risk.policy import D, ZERO, ONE, RiskLimits, entry_size, floor_step, number
from .live_readiness import get_live_readiness

BUDGET_LIMIT = D("20")
ROOT = Path(__file__).resolve().parents[3]
REQUIRED_GATES = {"coverage", "sample", "regimes", "net_expectancy", "independent_oos", "venue", "execution"}
log = logging.getLogger("live_kz")


def qualified(report):
    checks = {item["id"]: item["passed"] is True for item in report["gates"]}
    if not all(checks.get(name, False) for name in REQUIRED_GATES):
        return set()
    return set(report["facts"]["forward"].get("eligible_symbols", ()))


class Allocation:
    def __init__(self, state, budget):
        self.budget = number(budget)
        if not ZERO < self.budget <= BUDGET_LIMIT:
            raise ValueError("Капитал должен быть положительным и не превышать 20 USDT.")
        self.path = state / "live-session.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS allocation(
                id INTEGER PRIMARY KEY CHECK(id=1), budget TEXT, peak TEXT, day TEXT, day_base TEXT,
                week TEXT, week_base TEXT, paused INTEGER, reason TEXT, last_equity TEXT)""")
            db.execute(
                "INSERT OR IGNORE INTO allocation VALUES(1,?,?,NULL,?,NULL,?,0,'',?)", (str(self.budget),) * 5
            )
            if number(db.execute("SELECT budget FROM allocation").fetchone()[0]) != self.budget:
                raise ValueError("Размер ранее выделенного капитала отличается. Изменение лимита запрещено.")

    def mark(self, equity, now, limits):
        date = datetime.fromtimestamp(now, UTC).date()
        day, week = date.isoformat(), date.isocalendar()[:2]
        week = f"{week[0]}-{week[1]:02d}"
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            peak, old_day, day_base, old_week, week_base, paused, reason, last_equity = db.execute(
                "SELECT peak,day,day_base,week,week_base,paused,reason,last_equity FROM allocation"
            ).fetchone()
            peak = max(number(peak), equity)
            day_base = number(last_equity if old_day != day else day_base)
            week_base = number(last_equity if old_week != week else week_base)
            if equity <= peak * (ONE - number(limits.drawdown)):
                paused, reason = 1, "MAX_DRAWDOWN"
            db.execute(
                "UPDATE allocation SET peak=?,day=?,day_base=?,week=?,week_base=?,paused=?,reason=?,last_equity=? WHERE id=1",
                (str(peak), day, str(day_base), week, str(week_base), paused, reason, str(equity)),
            )
        if paused:
            return reason
        if equity <= day_base * (ONE - number(limits.daily_loss)):
            return "DAILY_LOSS"
        if equity <= week_base * (ONE - number(limits.weekly_loss)):
            return "WEEKLY_LOSS"
        return ""


def stop_entries(state):
    path = state / "live-session.sqlite"
    if path.is_file():
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE allocation SET paused=1,reason='OPERATOR_STOP' WHERE id=1 AND paused=0")


def recent_losses(closed, now, limits):
    rows = sorted(closed, key=lambda row: row["closed_at"], reverse=True)
    recent = rows[: limits.consecutive_losses]
    return (
        len(recent) == limits.consecutive_losses
        and now < recent[0]["closed_at"] + limits.cooldown_seconds
        and all(number(row["net_pnl_usdt"]) < ZERO for row in recent)
    )


def scan_snapshot(state):
    path = state / "observations.sqlite"
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT payload FROM spot_scan WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {}


def trade_plan(symbol, bars, market, equity, limits, now):
    # The exchange-specific fee can only make the calibrated estimate more conservative.
    fee = max(number(limits.fee_rate), number(market["buy_fee_rate"]), number(market["sell_fee_rate"]))
    cfg = replace(limits, fee_rate=float(fee))
    quote = Quote(
        symbol, float(market["bid"]), float(market["ask"]), float(market["bid_qty"]), float(market["ask_qty"]), now
    )
    rules = MarketRules(
        float(market["min_qty"]), float(market["step"]), float(market["min_notional"]), float(market["tick"])
    )
    signal = expectancy_signal(bars, quote, rules, limits=cfg, now=now)
    if (
        signal["action"] != "BUY"
        or signal["strategy_version"] != EDGE_STRATEGY
        or signal["model_version"] != EDGE_MODEL_VERSION
        or not ZERO <= number(signal["profit_probability"]) <= ONE
        or number(signal["uncertainty"]) < ZERO
        or number(signal["expected_net_return"]) <= number(signal["uncertainty"])
    ):
        return None
    price, qty = entry_size(
        equity,
        min(equity, number(market["free_usdt"])),
        number(market["bid"]),
        number(market["ask"]),
        number(signal["stop_fraction"]),
        cfg,
        number(bars[-1].close),
        number(market["tick"]),
    )
    qty = floor_step(min(qty, number(market["ask_qty"]), number(market["bid_qty"])), number(market["step"]))
    if qty < number(market["min_qty"]) or price * qty < number(market["min_notional"]):
        return None
    return dict(
        symbol=symbol,
        decision_id=f"{EDGE_MODEL_VERSION}-{now // 3600}",
        max_usdt=qty * price * (ONE + fee),
        max_base_qty=qty,
        limit_price=price,
        stop_fraction=signal["stop_fraction"],
        exit_at=now + HORIZON * 3600,
        entry_deadline=signal["expires_at"],
        max_fee_rate=fee,
        max_spread=cfg.max_spread,
    )


class Worker:
    def __init__(self, state, capital, adapter, market, limits, *, clock=time.time):
        self.state, self.adapter, self.market, self.limits = state, adapter, market, limits
        self.allocation = Allocation(state, capital)
        self.clock = clock

    def cycle(self):
        now = int(self.clock())
        status = self.adapter.maintain()
        if status["pending_orders"]:
            return "RECONCILING"
        closed = status["closed_positions"]
        positions = status["open_positions"]
        reason = ""
        stopped = self._paused()
        if stopped:
            reason = "OPERATOR_OR_RISK_STOP"
        elif not status["pnl_verified"]:
            reason = "UNVALUED_COMMISSION"
        if not reason:
            equity = self.allocation.budget + sum(number(row["net_pnl_usdt"]) for row in closed)
            for position in positions:
                quote = self.market.quote(position["symbol"])
                if not 0 <= int(self.clock()) - quote.ts <= self.limits.quote_age_seconds:
                    raise ValueError("STALE_POSITION_QUOTE")
                equity += (
                    number(position["qty"]) * number(quote.bid) * (ONE - number(self.limits.fee_rate))
                    + number(position["proceeds"])
                    - number(position["spent"])
                )
            reason = self.allocation.mark(equity, now, self.limits)
            if not reason and recent_losses(closed, now, self.limits):
                reason = "LOSS_COOLDOWN"
        if reason:
            if positions:
                self.adapter.maintain(force_exit=True)
            return reason
        if positions:
            return "MANAGING_POSITION"
        if now % 3600 > 90:
            return "AWAITING_NEXT_OPEN"
        allowed = qualified(get_live_readiness(self.state))
        if not allowed:
            return "INSUFFICIENT_EVIDENCE"
        scan = scan_snapshot(self.state)
        if (
            scan.get("state") != "OK"
            or scan.get("model") != EDGE_MODEL_VERSION
            or scan.get("strategy") != EDGE_STRATEGY
            or scan.get("hour") != now // 3600 * 3600
            or not 0 <= now - scan.get("ts", 0) <= 90
        ):
            return "WAITING_FOR_SCAN"
        for symbol in scan.get("direct_candidates", ()):
            if int(self.clock()) >= scan["hour"] + 91:
                return "NEXT_OPEN_WINDOW_PASSED"
            if symbol not in allowed or not symbol.endswith("USDT"):
                continue
            try:
                bars = self.market.candles(symbol, "1h", limit=HISTORY)
                book = self.adapter.preflight(symbol)
                plan = trade_plan(
                    symbol, bars, book, min(equity, self.allocation.budget), self.limits, int(self.clock())
                )
            except (ValueError, RuntimeError, OSError, KeyError, ArithmeticError) as exc:
                log.warning("Предторговая проверка %s приостановлена (%s).", symbol, type(exc).__name__)
                continue
            if plan and not self._paused() and symbol in qualified(get_live_readiness(self.state)):
                self.adapter.buy(**plan, entry_guard=lambda: not self._paused())
                return "ORDER_RECORDED"
        return "NO_TRADE"

    def _paused(self):
        with closing(sqlite3.connect(self.allocation.path)) as db:
            return bool(db.execute("SELECT paused FROM allocation WHERE id=1").fetchone()[0])


def main():
    from .binance_kz import BinanceKZ, read_live_status

    p = argparse.ArgumentParser(description="Отдельный исполнитель Binance Kazakhstan")
    p.add_argument("--state", type=Path, default=Path("var"))
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="запустить исполнение с указанным владельцем капиталом")
    run.add_argument("--capital-usdt", required=True)
    sub.add_parser("stop", help="запретить входы и поручить запущенному исполнителю закрыть свою позицию")
    sub.add_parser("status", help="проверить допуск и локальный журнал")
    sub.add_parser("resume", help="снять ранее установленную владельцем паузу после проверки допуска")
    a = p.parse_args()
    state = a.state.resolve()
    if a.command == "stop":
        stop_entries(state)
        print("Входы остановлены. Проверяйте остаток позиции и сверку заявок через status.")
        return 0
    ready = get_live_readiness(state)
    current = read_live_status(state)
    if a.command == "resume":
        if not qualified(ready) or current["pending_orders"] or current["open_positions"]:
            print("Возобновление требует пройденного допуска и завершённой сверки.")
            return 2
        path = state / "live-session.sqlite"
        if path.is_file():
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE allocation SET paused=0,reason='' WHERE id=1 AND reason='OPERATOR_STOP'")
        print("Операторская пауза снята. Для запуска нужна отдельная команда run.")
        return 0
    if a.command == "status":
        print(json.dumps({"readiness": ready, "execution": current}, ensure_ascii=True))
        return 0
    manage_only = bool(current["open_positions"] or current["pending_orders"])
    if not qualified(ready) and not manage_only:
        print("NOT_READY_FOR_LIVE_TRADING")
        for g in ready["gates"]:
            if not g["passed"]:
                print(g["label"], "—", g["detail"])
        return 2
    # Recovery and liquidation of an owned position remain available when new entries are blocked.
    with (ROOT / "configs/risk.toml").open("rb") as f:
        limits = RiskLimits(**tomllib.load(f)["risk"])
    adapter = BinanceKZ.from_env(state)
    worker = Worker(state, a.capital_usdt, adapter, PublicMarket(), limits)
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            result = worker.cycle()
            if result == "OPERATOR_OR_RISK_STOP":
                ledger = adapter.snapshot()
                if not ledger["pending_orders"] and not ledger["open_positions"]:
                    return 0
            time.sleep(4)
        except KeyboardInterrupt:
            stop_entries(state)
            print("Остановка запрошена. Завершаю сверку принадлежащей боту позиции.")
        except (ArithmeticError, ValueError, OSError, KeyError, RuntimeError, sqlite3.Error) as exc:
            log.warning("Проверка приостановлена (%s).", type(exc).__name__)
            time.sleep(6)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
