"""Preregistered prospective qualification of native-USDT primary paper executions."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from ..risk.policy import RiskLimits, valid_symbol
from .profit_probability import EDGE_MODEL_VERSION, EDGE_STRATEGY, HORIZON


PROTOCOL = "primary-native-net-expectancy-forward-v2"
START = 1795500000  # 2026-11-24 06:00 UTC, the first whole hour after preregistration.
N = 30
LIMITS = RiskLimits()
FROZEN = ("paper-net-expectancy-v2", "closed-analog-net-ev-48-v2", 4)
STRESS_MARGIN = 1.5


class IncompleteEvidence(ValueError):
    pass


def require(condition):
    if not condition:
        raise IncompleteEvidence("Неполный или противоречивый реестр исполнений и оценок капитала.")


def finite(value):
    require(not isinstance(value, bool))
    x = float(value)
    require(math.isfinite(x))
    return x


def near(a, b):
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)


@dataclass(frozen=True)
class Trade:
    symbol: str
    regime: str
    opened: int
    closed: int
    expected: float
    uncertainty: float
    pnl: float
    cost: float
    spread_slip: float
    turnover: float


def direct_trade(fills):
    """Recompute net proceeds from both sides and reconcile quantities and allocated costs."""
    entry, last = fills[0], fills[-1]
    symbol, regime = entry["symbol"], entry["entry_regime"]
    require(valid_symbol(symbol) and symbol.endswith("USDT") and len(symbol) > 4)
    require(regime in {"bull", "bear", "sideways"})
    expected, uncertainty, edge = (finite(entry[k]) for k in ("expected_net_return", "uncertainty", "net_edge"))
    require(expected > uncertainty >= 0 and edge > 0 and near(expected - uncertainty, edge))
    size = finite(entry["qty"])
    cash_after_buy = finite(entry["cash_after"])
    require(size > 0 and cash_after_buy >= 0)
    sold = basis = gross_proceeds = fees = spread_slip = turnover = realized = 0.0
    for i, f in enumerate(fills):
        buy = i == 0
        require(f["symbol"] == symbol and f["action"] == ("BUY" if buy else "SELL"))
        require(f["entry_regime"] == regime and f["requires_route"] is False and f["quote_asset"] == "USDT")
        require(not f.get("legs") and f["status"] in {"FILLED", "PARTIAL"})
        require(type(f["quote_ts"]) is int and 0 <= f["timestamp"] - f["quote_ts"] <= LIMITS.quote_age_seconds)
        qty, price, bid, ask = (finite(f[k]) for k in ("qty", "price", "bid", "ask"))
        fee, spread, slip, amount = (finite(f[k]) for k in ("fee", "spread_cost", "slippage_cost", "notional"))
        require(0 < bid <= ask and price > 0 and qty > 0 and (price >= ask if buy else price <= bid))
        require(near(amount, qty * price) and near(fee, amount * LIMITS.fee_rate))
        require(near(spread, qty * (ask - bid) / 2) and near(slip, qty * abs(price - (ask if buy else bid))))
        turnover += amount
        fees += fee
        spread_slip += spread + slip
        if buy:
            basis = amount + fee
        else:
            sold += qty
            gross_proceeds += amount - fee
        require(near(finite(f["cash_after"]), cash_after_buy + gross_proceeds))
        remain = size - sold
        require((remain >= 0 or near(remain, 0)) and near(finite(f["qty_after"]), remain))
        require(near(finite(f["cost_after"]), basis * remain / size))
        realized += finite(f["realized_pnl"])
        if i < len(fills) - 1:
            require(f["position_pnl"] is None)
    pnl = finite(last["position_pnl"])
    require(len(fills) >= 2 and near(sold, size) and near(pnl, realized) and near(pnl, gross_proceeds - basis))
    return Trade(
        symbol,
        regime,
        entry["timestamp"],
        last["timestamp"],
        expected,
        uncertainty,
        pnl,
        fees + spread_slip,
        spread_slip,
        turnover,
    )


def select_trades(db, now):
    rows = db.execute(
        """SELECT id,ts,data FROM paper_fills WHERE ts>=? AND ts<=? ORDER BY ts,rowid""", (START, now)
    )
    chosen, pending = [], []
    last_close = horizon_end = 0
    excluded = Counter()
    for ident, ts, raw in rows:
        fill = json.loads(raw)
        require(fill["id"] == ident and fill["timestamp"] == ts and type(ts) is int)
        versions = fill["strategy_version"], fill["model_version"]
        if versions != FROZEN[:2]:
            require(not pending)
            continue
        require(fill["mode"] == "PAPER" and fill["action"] in {"BUY", "SELL"})
        if fill["action"] == "BUY":
            require(not pending and fill["position_id"] == ident)
        elif not pending:
            original = db.execute("SELECT ts FROM paper_fills WHERE id=?", (fill["position_id"],)).fetchone()
            require(original and original[0] < START)
            continue
        pending.append(fill)
        require(fill["position_id"] == pending[0]["id"])
        if fill["position_pnl"] is None:
            continue
        entry = pending[0]
        # A confirmed conversion is excluded on market structure alone, before examining its return.
        if entry["requires_route"] is True:
            currency = entry["quote_asset"]
            symbol = entry["symbol"]
            require(
                valid_symbol(symbol)
                and isinstance(currency, str)
                and currency != "USDT"
                and symbol.endswith(currency)
            )
            bridges = {currency + "USDT", "USDT" + currency}
            for f in pending:
                require(f["requires_route"] is True and f["symbol"] == symbol and f["quote_asset"] == currency)
                legs = f["legs"]
                require(len(legs) == 2 and all(isinstance(leg, dict) for leg in legs))
                names = {leg["symbol"] for leg in legs}
                require(symbol in names and len(names & bridges) == 1 and len(names) == 2)
            excluded["routed"] += 1
        else:
            trade = direct_trade(pending)
            if trade.opened <= last_close or trade.opened < horizon_end:
                excluded["overlap"] += 1
            else:
                chosen.append(trade)
                expected_marks = {f["timestamp"] for f in pending}
                prior = trade.opened
                marks = db.execute(
                    "SELECT ts,equity,cash FROM paper_equity WHERE ts BETWEEN ? AND ? ORDER BY ts",
                    (trade.opened, trade.closed),
                )
                for stamp, equity, cash in marks:
                    require(type(stamp) is int and 0 <= stamp - prior <= 5400)
                    require(finite(equity) > 0 and 0 <= finite(cash) <= finite(equity))
                    expected_marks.discard(stamp)
                    prior = stamp
                require(not expected_marks)
                last_close, horizon_end = trade.closed, trade.opened + FROZEN[2] * 3600
        pending = []
        if len(chosen) == 2 * N:
            break
    return chosen, dict(excluded)


def economics(pnls):
    gross_profit = math.fsum(x for x in pnls if x > 0)
    gross_loss = -math.fsum(x for x in pnls if x < 0)
    return {
        "net_usdt": math.fsum(pnls),
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "gross_profit_usdt": gross_profit,
        "gross_loss_usdt": gross_loss,
        "passed": bool(pnls) and gross_profit > 1.2 * gross_loss,
    }


def assess(trades):
    pnls = [t.pnl for t in trades]
    raw = economics(pnls)
    # Fixed moving-block bootstrap preserves nearby observations; no search over seeds or block length.
    starts = np.random.default_rng(1955).integers(0, N, size=(4096, N // 3, 1))
    indices = (starts + np.arange(3)) % N
    means = np.asarray(pnls)[indices].mean(axis=(1, 2))
    lower, upper = np.quantile(means, [0.025, 0.975]).tolist()
    counts = Counter(t.symbol for t in trades)
    totals = {s: math.fsum(t.pnl for t in trades if t.symbol == s) for s in counts}
    best_symbol = max(sorted(totals), key=totals.get)
    thirds = [math.fsum(pnls[i : i + 10]) for i in (0, 10, 20)]
    best_third = int(np.argmax(thirds))
    higher = [t.pnl for t in trades if t.expected > STRESS_MARGIN * t.uncertainty]
    scenarios = {
        "double_all_costs": economics([t.pnl - t.cost for t in trades]),
        "stress_execution": economics([t.pnl - t.spread_slip - 0.001 * t.turnover for t in trades]),
        "without_best_symbol": economics([t.pnl for t in trades if t.symbol != best_symbol]),
        "without_best_third": economics([p for i, p in enumerate(pnls) if i // 10 != best_third]),
        "without_best_three_trades": economics(sorted(pnls)[:-3]),
        "higher_uncertainty_margin": economics(higher),
    }
    regimes = sorted({t.regime for t in trades})
    passed = (
        lower > 0
        and raw["passed"]
        and len(counts) >= 2
        and len(regimes) >= 2
        and len(higher) >= 10
        and all(v["passed"] for v in scenarios.values())
    )
    return {
        "passed": passed,
        "n": N,
        "first_entry": trades[0].opened,
        "last_close": trades[-1].closed,
        "symbols": dict(counts),
        "regimes": regimes,
        "ci95_mean_usdt": [lower, upper],
        "economics": raw,
        "cash_baseline_usdt": 0,
        "best_symbol": best_symbol,
        "best_third": best_third + 1,
        "higher_uncertainty_margin_n": len(higher),
        "stress_uncertainty_multiplier": STRESS_MARGIN,
        "scenarios": scenarios,
    }


def forward_gate(state: Path, now: int) -> dict:
    """Read the frozen first 30 + next 30. Report an empty eligible set for every failed gate."""
    facts = {
        "protocol": PROTOCOL,
        "start_utc_epoch": START,
        "strategy": FROZEN[0],
        "model": FROZEN[1],
        "prequalification_n": 0,
        "holdout_n": 0,
        "required_per_cohort": N,
    }
    result = {
        "passed": False,
        "eligible_symbols": [],
        "reason": "Недостаточно закрытий по замороженному протоколу.",
        "facts": facts,
    }
    try:
        require(type(now) is int and now > 0)
        require((EDGE_STRATEGY, EDGE_MODEL_VERSION, HORIZON) == FROZEN)
        path = (Path(state) / "primary.sqlite").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True, timeout=2)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT data FROM paper_state WHERE id=1").fetchone()
            require(row)
            account = json.loads(row[0])
            require(
                account["limits"] == asdict(LIMITS)
                and (account["entry_policy_version"], account["entry_model_version"]) == FROZEN[:2]
            )
            require(0 <= account["last_ts"] <= now)
            reported_dd = finite(account["max_drawdown"])
            require(0 <= reported_dd <= 1)
            selected, excluded = select_trades(db, now)
            facts.update(
                prequalification_n=min(N, len(selected)), holdout_n=max(0, len(selected) - N), excluded=excluded
            )
            if len(selected) >= N:
                facts["prequalification"] = assess(selected[:N])
            if len(selected) < 2 * N:
                return result
            facts["holdout"] = assess(selected[N:])
            first, last = selected[0].opened, selected[-1].closed
            # Intratrade marks, including stops: closed-trade PnL alone misses open-position drawdowns.
            marks = db.execute(
                """WITH m AS (SELECT equity,MAX(equity) OVER (ORDER BY ts) AS peak
                   FROM paper_equity WHERE ts BETWEEN ? AND ?)
                   SELECT MIN(equity),MAX(1.0-1.0*equity/peak) FROM m""",
                (first, last),
            ).fetchone()
            require(marks and finite(marks[0]) > 0)
            observed_dd = max(reported_dd, finite(marks[1]))
        facts["max_marked_drawdown"] = observed_dd
        a, b = facts["prequalification"], facts["holdout"]
        # Membership uses occurrence counts only, never retrospective per-symbol profit rankings.
        symbols = sorted(s for s, n in a["symbols"].items() if n >= 3 and b["symbols"].get(s, 0) >= 3)
        if a["passed"] and b["passed"] and observed_dd < LIMITS.drawdown and len(symbols) >= 2:
            result.update(
                passed=True,
                eligible_symbols=symbols,
                reason="Обе заранее определённые выборки прошли экономические и стресс-проверки.",
            )
        else:
            result["reason"] = (
                "Проверки независимых выборок, концентрации, капитала или состава активов не пройдены."
            )
    except (ValueError, TypeError, KeyError, OSError, OverflowError, sqlite3.Error, ArithmeticError):
        result["reason"] = "Отсутствуют полные согласованные данные основного бумажного портфеля."
    return result
