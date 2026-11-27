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
from ..risk.policy import D, ZERO, ONE, RiskLimits, entry_size, floor_step, number, valid_symbol
from .live_readiness import get_live_readiness
from .binance_kz import read_live_status

BUDGET_LIMIT = D("20")
LEGACY = "USDT_CAPPED"
KZT_PROFILE = "KZT_RECEIPT"
QUALIFIED = "QUALIFIED"
OWNER_SIGNAL = "OWNER_SIGNAL"
ROOT = Path(__file__).resolve().parents[3]
REQUIRED_GATES = {"coverage", "sample", "regimes", "net_expectancy", "independent_oos", "venue", "execution"}
log = logging.getLogger("live_kz")


def qualified(report):
    checks = {item["id"]: item["passed"] is True for item in report["gates"]}
    if not all(checks.get(name, False) for name in REQUIRED_GATES):
        return set()
    return set(report["facts"]["forward"].get("eligible_symbols", ()))


def allowed_symbols(report, candidates, policy):
    if policy == OWNER_SIGNAL:
        passed = {g["id"] for g in report["gates"] if g["passed"] is True}
        return set(candidates) if {"venue", "execution"} <= passed else set()
    return qualified(report).intersection(candidates)


class Allocation:
    def __init__(self, state, budget, *, funding_kzt=None, daily_ceiling_kzt=None, entry_policy=QUALIFIED):
        self.budget = number(budget)
        if self.budget <= ZERO:
            raise ValueError("Нужен положительный фактически выделенный капитал.")
        self.entry_policy = entry_policy
        funding_profile = KZT_PROFILE if funding_kzt is not None or daily_ceiling_kzt is not None else LEGACY
        if entry_policy not in {QUALIFIED, OWNER_SIGNAL} or (
            entry_policy == OWNER_SIGNAL and funding_profile != KZT_PROFILE
        ):
            raise ValueError("Досрочный запуск требует профиля квитанции с бюджетом и дневным пределом.")
        self.daily_ceiling = None
        if funding_profile == KZT_PROFILE:
            funding_kzt, daily_ceiling_kzt = number(funding_kzt), number(daily_ceiling_kzt)
            if not ZERO < daily_ceiling_kzt <= funding_kzt:
                raise ValueError("Дневной предел должен быть положительным и не выше суммы квитанции в KZT.")
            self.daily_ceiling = self.budget * daily_ceiling_kzt / funding_kzt
        if funding_profile == LEGACY and self.budget > BUDGET_LIMIT:
            raise ValueError("Капитал должен быть положительным и не превышать 20 USDT.")
        self.path = state / "live-session.sqlite"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS allocation(
                id INTEGER PRIMARY KEY CHECK(id=1), budget TEXT, peak TEXT, day TEXT, day_base TEXT,
                week TEXT, week_base TEXT, paused INTEGER, reason TEXT, last_equity TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS worker(
                id INTEGER PRIMARY KEY CHECK(id=1), ts INTEGER NOT NULL, active INTEGER NOT NULL, status TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS allocation_policy(
                id INTEGER PRIMARY KEY CHECK(id=1), profile TEXT NOT NULL, limited_day TEXT,
                funding_kzt TEXT, daily_ceiling_kzt TEXT, entry_policy TEXT NOT NULL)""")
            existed = db.execute("SELECT 1 FROM allocation WHERE id=1").fetchone()
            db.execute(
                "INSERT OR IGNORE INTO allocation_policy(id,profile,funding_kzt,daily_ceiling_kzt,entry_policy) VALUES(1,?,?,?,?)",
                (
                    LEGACY if existed else funding_profile,
                    None if existed or funding_kzt is None else str(funding_kzt),
                    None if existed or daily_ceiling_kzt is None else str(daily_ceiling_kzt),
                    QUALIFIED if existed else entry_policy,
                ),
            )
            profile, payment, daily, previous_policy = db.execute(
                "SELECT profile,funding_kzt,daily_ceiling_kzt,entry_policy FROM allocation_policy WHERE id=1"
            ).fetchone()
            if (
                profile != funding_profile
                or previous_policy != entry_policy
                or (
                    profile == KZT_PROFILE and (number(payment), number(daily)) != (funding_kzt, daily_ceiling_kzt)
                )
            ):
                raise ValueError("Профиль ранее выделенного капитала отличается.")
            db.execute(
                "INSERT OR IGNORE INTO allocation VALUES(1,?,?,NULL,?,NULL,?,0,'',?)", (str(self.budget),) * 5
            )
            if number(db.execute("SELECT budget FROM allocation").fetchone()[0]) != self.budget:
                raise ValueError("Размер ранее выделенного капитала отличается. Изменение лимита запрещено.")

    def heartbeat(self, now, active, status):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO worker VALUES(1,?,?,?)", (now, int(active), status))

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
            if self.entry_policy == OWNER_SIGNAL:
                daily_limit = weekly_limit = drawdown_limit = self.daily_ceiling
            else:
                daily_limit = day_base * number(limits.daily_loss)
                if self.daily_ceiling is not None:
                    daily_limit = min(daily_limit, self.daily_ceiling)
                weekly_limit = week_base * number(limits.weekly_loss)
                drawdown_limit = peak * number(limits.drawdown)
            if equity <= peak - drawdown_limit:
                paused, reason = 1, "MAX_DRAWDOWN"
            previous_stop = db.execute("SELECT limited_day FROM allocation_policy WHERE id=1").fetchone()[0]
            daily_stop = previous_stop == day or equity <= day_base - daily_limit
            if daily_stop and previous_stop != day:
                db.execute("UPDATE allocation_policy SET limited_day=? WHERE id=1", (day,))
            db.execute(
                "UPDATE allocation SET peak=?,day=?,day_base=?,week=?,week_base=?,paused=?,reason=?,last_equity=? WHERE id=1",
                (str(peak), day, str(day_base), week, str(week_base), paused, reason, str(equity)),
            )
        if paused:
            return reason
        if daily_stop:
            return "DAILY_LOSS"
        if equity <= week_base - weekly_limit:
            return "WEEKLY_LOSS"
        return ""


def stop_entries(state):
    path = state / "live-session.sqlite"
    if path.is_file():
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE allocation SET paused=1,reason='OPERATOR_STOP' WHERE id=1 AND paused=0")


def read_auto_session(state, *, now=None, ledger=None):
    state = Path(state)
    now = int(time.time() if now is None else now)
    ledger = read_live_status(state) if ledger is None else ledger
    data = {
        "running": False,
        "last_cycle": None,
        "status": "NOT_STARTED",
        "entry_policy": None,
        "capital_usdt": None,
        "equity_usdt": None,
        "daily_pnl_usdt": None,
        "daily_loss_limit_usdt": None,
        "funding_kzt": None,
        "daily_ceiling_kzt": None,
        "daily_ceiling_usdt": None,
        "realized_net_usdt": ledger["realized_net_usdt"],
    }
    path = state / "live-session.sqlite"
    if not path.is_file():
        return data
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            budget, equity, day, base, paused, reason = db.execute(
                "SELECT budget,last_equity,day,day_base,paused,reason FROM allocation WHERE id=1"
            ).fetchone()
            data.update(capital_usdt=budget, status=reason if paused else "STOPPED", entry_policy=QUALIFIED)
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='allocation_policy'"
            ).fetchone():
                profile, payment, daily, entry_policy = db.execute(
                    "SELECT profile,funding_kzt,daily_ceiling_kzt,entry_policy FROM allocation_policy WHERE id=1"
                ).fetchone()
                data["entry_policy"] = entry_policy
                if profile == KZT_PROFILE:
                    data.update(
                        funding_kzt=payment,
                        daily_ceiling_kzt=daily,
                        daily_ceiling_usdt=str(number(budget) * number(daily) / number(payment)),
                    )
            if day and ledger["pnl_verified"]:
                data["equity_usdt"] = equity
                if day == datetime.fromtimestamp(now, UTC).date().isoformat():
                    data["daily_pnl_usdt"] = str(number(equity) - number(base))
                    if data["entry_policy"] != OWNER_SIGNAL:
                        with (ROOT / "configs/risk.toml").open("rb") as file:
                            fraction = number(tomllib.load(file)["risk"]["daily_loss"])
                        daily_limit = number(base) * fraction
                        if data["daily_ceiling_usdt"] is not None:
                            daily_limit = min(daily_limit, number(data["daily_ceiling_usdt"]))
                        data["daily_loss_limit_usdt"] = str(daily_limit)
            if data["entry_policy"] == OWNER_SIGNAL:
                data["daily_loss_limit_usdt"] = data["daily_ceiling_usdt"]
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker'").fetchone():
                beat = db.execute("SELECT ts,active,status FROM worker WHERE id=1").fetchone()
                if beat:
                    ts, active, status = beat
                    fresh = 0 <= now - ts <= 120
                    data.update(
                        running=bool(active and fresh),
                        last_cycle=ts,
                        status="HEARTBEAT_STALE" if active and not fresh else status,
                    )
    except (sqlite3.Error, TypeError, ValueError):
        data.update(running=False, status="SESSION_UNAVAILABLE", equity_usdt=None, daily_pnl_usdt=None)
    return data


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


def current_scan(scan, now):
    return (
        scan.get("state") == "OK"
        and scan.get("model") == EDGE_MODEL_VERSION
        and scan.get("strategy") == EDGE_STRATEGY
        and scan.get("hour") == now // 3600 * 3600
        and 0 <= now - scan.get("ts", 0) <= 90
    )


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
    def __init__(
        self,
        state,
        capital,
        adapter,
        market,
        limits,
        *,
        clock=time.time,
        funding_kzt=None,
        daily_ceiling_kzt=None,
        entry_policy=QUALIFIED,
    ):
        self.state, self.adapter, self.market, self.limits = state, adapter, market, limits
        self.entry_policy = entry_policy
        self.allocation = Allocation(
            state, capital, funding_kzt=funding_kzt, daily_ceiling_kzt=daily_ceiling_kzt, entry_policy=entry_policy
        )
        self.clock = clock

    def cycle(self):
        now = int(self.clock())
        status = self.adapter.maintain()
        if status["pending_orders"]:
            return "RECONCILING"
        closed = status["closed_positions"]
        positions = status["open_positions"]
        reason = ""
        pause = self.pause_reason()
        if pause:
            reason = "OPERATOR_OR_RISK_STOP" if pause == "OPERATOR_STOP" else pause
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
        readiness = get_live_readiness(self.state)
        if self.entry_policy == QUALIFIED and not qualified(readiness):
            return "INSUFFICIENT_EVIDENCE"
        scan = scan_snapshot(self.state)
        if not current_scan(scan, now):
            return "WAITING_FOR_SCAN"
        candidates = scan.get("direct_candidates", ())
        allowed = allowed_symbols(readiness, candidates, self.entry_policy)
        for symbol in candidates:
            if int(self.clock()) >= scan["hour"] + 91:
                return "NEXT_OPEN_WINDOW_PASSED"
            if symbol not in allowed or not valid_symbol(symbol) or not symbol.endswith("USDT"):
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
            if plan and not self.pause_reason():
                self.adapter.buy(**plan, entry_guard=lambda symbol=symbol: self.entry_open(symbol))
                return "ORDER_RECORDED"
        return "NO_TRADE"

    def entry_open(self, symbol):
        now = int(self.clock())
        if self.pause_reason() or now % 3600 > 90:
            return False
        scan = scan_snapshot(self.state)
        return current_scan(scan, now) and symbol in allowed_symbols(
            get_live_readiness(self.state), scan.get("direct_candidates", ()), self.entry_policy
        )

    def pause_reason(self):
        with closing(sqlite3.connect(self.allocation.path)) as db:
            row = db.execute("SELECT reason FROM allocation WHERE id=1 AND paused=1").fetchone()
            return row[0] if row else ""

    def run(self, *, sleep=time.sleep):
        # A transaction on a dedicated database is a process lock. It releases on a crash and
        # leaves both the order ledger and the stop command free to write their own databases.
        with closing(sqlite3.connect(self.state / "live-worker-lock.sqlite", timeout=0)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                raise RuntimeError("Исполнитель не получил эксклюзивный доступ к рабочему процессу.") from error
            result = "STARTING"
            delay = 0
            try:
                while True:
                    try:
                        sleep(delay)
                        self.allocation.heartbeat(int(self.clock()), True, result)
                        result = self.cycle()
                        delay = 4
                        if result in {"OPERATOR_OR_RISK_STOP", "MAX_DRAWDOWN"}:
                            ledger = self.adapter.snapshot()
                            if not ledger["pending_orders"] and not ledger["open_positions"]:
                                if ledger["pnl_verified"]:
                                    realized = sum(number(p["net_pnl_usdt"]) for p in ledger["closed_positions"])
                                    final = self.allocation.mark(
                                        self.allocation.budget + realized, int(self.clock()), self.limits
                                    )
                                    if final == "MAX_DRAWDOWN":
                                        result = final
                                break
                    except KeyboardInterrupt:
                        stop_entries(self.state)
                        result = "STOP_REQUESTED"
                        delay = 0
                        print("Остановка запрошена. Завершаю сверку принадлежащей боту позиции.")
                    except (
                        ArithmeticError,
                        ValueError,
                        OSError,
                        LookupError,
                        TypeError,
                        RuntimeError,
                        sqlite3.Error,
                    ) as exc:
                        result = "RETRY_" + type(exc).__name__
                        log.warning("Проверка приостановлена (%s).", type(exc).__name__)
                        delay = 6
            finally:
                self.allocation.heartbeat(int(self.clock()), False, result)


def main(argv=None, *, adapter_factory=None):
    from .binance_kz import BinanceKZ

    p = argparse.ArgumentParser(description="Отдельный исполнитель Binance Kazakhstan")
    p.add_argument("--state", type=Path, default=Path("var"))
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="запустить исполнение с указанным владельцем капиталом")
    capital = run.add_mutually_exclusive_group(required=True)
    capital.add_argument("--capital-usdt", help="прежний профиль, максимум 20 USDT")
    capital.add_argument("--funded-usdt", help="фактически полученные USDT по квитанции")
    run.add_argument("--funding-kzt", help="потраченные KZT по той же квитанции")
    run.add_argument("--daily-ceiling-kzt", help="дополнительный дневной предел потерь в KZT")
    activation = run.add_mutually_exclusive_group()
    activation.add_argument(
        "--wait-for-qualification",
        action="store_true",
        help="остаться в режиме наблюдения и разрешить входы после прохождения допуска",
    )
    activation.add_argument(
        "--start-on-signal",
        action="store_true",
        help="разрешение владельца на сигналы до завершения форвардной проверки",
    )
    sub.add_parser("stop", help="запретить входы и поручить запущенному исполнителю закрыть свою позицию")
    sub.add_parser("status", help="проверить допуск и локальный журнал")
    sub.add_parser("resume", help="снять ранее установленную владельцем паузу после проверки допуска")
    a = p.parse_args(argv)
    if a.command == "run":
        supplied = (a.funded_usdt is not None, a.funding_kzt is not None, a.daily_ceiling_kzt is not None)
        if any(supplied) and not all(supplied):
            p.error("Профиль квитанции требует --funded-usdt, --funding-kzt и --daily-ceiling-kzt вместе.")
        if a.start_on_signal and not all(supplied):
            p.error("--start-on-signal требует бюджет по квитанции и дневной предел.")
    state = a.state.resolve()
    if a.command == "stop":
        stop_entries(state)
        print("Входы остановлены. Проверяйте остаток позиции и сверку заявок через status.")
        return 0
    ready = get_live_readiness(state)
    current = read_live_status(state)
    if a.command == "resume":
        session = read_auto_session(state, ledger=current)
        policy = session["entry_policy"]
        allowed = policy == OWNER_SIGNAL or bool(qualified(ready))
        if (
            not allowed
            or current["ledger_status"] == "UNREADABLE"
            or not current["pnl_verified"]
            or current["pending_orders"]
            or current["open_positions"]
        ):
            print("Возобновление требует пройденного допуска и завершённой сверки.")
            return 2
        path = state / "live-session.sqlite"
        if path.is_file():
            with closing(sqlite3.connect(path)) as db, db:
                if not db.execute(
                    "UPDATE allocation SET paused=0,reason='' WHERE id=1 AND reason='OPERATOR_STOP'"
                ).rowcount:
                    print("Активной операторской паузы нет. Действующие ограничения риска сохраняются.")
                    return 2
        else:
            print("Выделенный капитал ещё не задан.")
            return 2
        print("Операторская пауза снята. Для запуска нужна отдельная команда run.")
        return 0
    if a.command == "status":
        print(
            json.dumps(
                {
                    "readiness": ready,
                    "execution": current,
                    "auto_session": read_auto_session(state, ledger=current),
                },
                ensure_ascii=True,
            )
        )
        return 0
    manage_only = bool(current["open_positions"] or current["pending_orders"])
    if not a.start_on_signal and not qualified(ready) and not manage_only:
        print("NOT_READY_FOR_LIVE_TRADING")
        for g in ready["gates"]:
            if not g["passed"]:
                print(g["label"], "—", g["detail"])
        if not a.wait_for_qualification:
            return 2
    # Recovery and liquidation of an owned position remain available when new entries are blocked.
    with (ROOT / "configs/risk.toml").open("rb") as f:
        limits = RiskLimits(**tomllib.load(f)["risk"])
    adapter = (adapter_factory or BinanceKZ.from_env)(state)
    worker = Worker(
        state,
        a.funded_usdt or a.capital_usdt,
        adapter,
        PublicMarket(),
        limits,
        funding_kzt=a.funding_kzt,
        daily_ceiling_kzt=a.daily_ceiling_kzt,
        entry_policy=OWNER_SIGNAL if a.start_on_signal else QUALIFIED,
    )
    logging.basicConfig(level=logging.INFO)
    worker.run()
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
