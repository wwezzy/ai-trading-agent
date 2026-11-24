"""Read-only qualification evidence for the paper-net-profit policy; never an execution authorization."""

import json
import math
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from ..research.backtest import bootstrap
from ..research.forward_gate import forward_gate
from ..research.profit_probability import EDGE_MODEL_VERSION, EDGE_STRATEGY, HORIZON

HOUR = 3600
DAY = 24 * HOUR
MIN_DAYS = 30
MIN_POSITIONS = 30
ROOT = Path(__file__).resolve().parents[3]


def _connect(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0))


def _coverage(path, now):
    today = now // DAY
    facts = {
        "source": "UNAVAILABLE",
        "consecutive_days": 0,
        "covered_hours_last_30_days": 0,
        "missing_hours_last_30_days": MIN_DAYS * 24,
        "latest_scan_ts": None,
        "recent_scan": False,
    }
    try:
        with _connect(path) as db:
            rows = db.execute(
                """
                SELECT hour, first_ts, last_ts FROM probability_hours
                WHERE strategy=? AND model=? AND hour BETWEEN ? AND ?
                ORDER BY hour""",
                (EDGE_STRATEGY, EDGE_MODEL_VERSION, (today - MIN_DAYS) * 24, now // HOUR),
            ).fetchall()
    except sqlite3.Error:
        return facts
    hours = {}
    for hour, first, last in rows:
        if (
            any(type(x) is not int for x in (hour, first, last))
            or not hour * HOUR <= first <= last <= now
            or last >= (hour + 1) * HOUR
        ):
            facts["source"] = "INVALID"
            return facts
        hours[hour] = last
    recent_days = sum(hour < today * 24 for hour in hours)
    latest = max(hours.values(), default=None)
    full = 0
    for day in range(today - 1, today - MIN_DAYS - 1, -1):
        if not all(h in hours for h in range(day * 24, (day + 1) * 24)):
            break
        full += 1
    facts.update(
        source="AVAILABLE",
        consecutive_days=full,
        covered_hours_last_30_days=recent_days,
        missing_hours_last_30_days=MIN_DAYS * 24 - recent_days,
        latest_scan_ts=latest,
        recent_scan=latest is not None and now - latest <= HOUR,
    )
    return facts


def _entry_evidence(fill):
    values = [fill.get(k) for k in ("profit_probability", "expected_net_return", "uncertainty", "net_edge")]
    if not all(type(x) in (float, int) and math.isfinite(x) for x in values):
        return False
    chance, expected, uncertainty, edge = values
    return (
        0 <= chance <= 1
        and expected > uncertainty >= 0
        and edge > 0
        and math.isclose(expected - uncertainty, edge, rel_tol=1e-9, abs_tol=1e-14)
    )


def _account(path, now):
    facts = {
        "source": "UNAVAILABLE",
        "completed_positions": 0,
        "disjoint_positions": 0,
        "unclosed_positions": 0,
        "inconsistent_positions": 0,
        "regimes": [],
        "symbols": [],
        "expectancy_usdt": None,
        "expectancy_ci95_usdt": None,
        "profit_factor": None,
        "gross_profit_usdt": 0.0,
        "gross_loss_usdt": 0.0,
    }
    try:
        with _connect(path) as db:
            rows = db.execute(
                """
                SELECT ts, data FROM paper_fills WHERE ts <= ? AND json_extract(data,'$.mode')='PAPER'
                AND json_extract(data,'$.strategy_version')=? AND json_extract(data,'$.model_version')=?
                ORDER BY ts,rowid""",
                (now, EDGE_STRATEGY, EDGE_MODEL_VERSION),
            ).fetchall()
        groups = {}
        for ts, raw in rows:
            fill = json.loads(raw)
            pid = fill["position_id"]
            if not isinstance(pid, str) or not pid or type(ts) is not int or ts <= 0 or fill["timestamp"] != ts:
                raise ValueError("Malformed paper position identity")
            groups.setdefault(pid, []).append(fill)
        completed = []
        for fills in groups.values():
            entry = fills[0]
            if (
                entry["action"] != "BUY"
                or any(f["action"] != "SELL" for f in fills[1:])
                or any(f["symbol"] != entry["symbol"] for f in fills)
                or any(not math.isfinite(f["qty"]) or f["qty"] <= 0 for f in fills)
                or not _entry_evidence(entry)
            ):
                facts["inconsistent_positions"] += 1
                continue
            closures = [f for f in fills if f["position_pnl"] is not None]
            sell_qty = sum(f["qty"] for f in fills[1:])
            bought = entry["qty"]
            if not closures and sell_qty < bought:
                facts["unclosed_positions"] += 1
                continue
            if (
                len(closures) != 1
                or closures[0] is not fills[-1]
                or len(fills) < 2
                or not math.isclose(sell_qty, bought, rel_tol=1e-10, abs_tol=1e-16)
            ):
                facts["inconsistent_positions"] += 1
                continue
            pnl = fills[-1]["position_pnl"]
            if not math.isfinite(pnl) or not math.isclose(
                sum(f["realized_pnl"] for f in fills[1:]), pnl, rel_tol=1e-10, abs_tol=1e-12
            ):
                facts["inconsistent_positions"] += 1
                continue
            completed.append(
                (entry["timestamp"], fills[-1]["timestamp"], entry["symbol"], entry.get("entry_regime"), pnl)
            )
    except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError):
        return facts
    last_end = 0
    results, regimes, symbols = [], set(), set()
    for start, close, symbol, regime, pnl in sorted(completed, key=lambda p: p[0]):
        if start < last_end:
            continue
        last_end = max(close, start + HORIZON * HOUR)
        results.append(pnl)
        if regime in {"bull", "bear", "sideways"}:
            regimes.add(regime)
        symbols.add(symbol)
    gains = sum(max(x, 0) for x in results)
    losses = sum(max(-x, 0) for x in results)
    facts.update(
        source="AVAILABLE",
        completed_positions=len(completed),
        disjoint_positions=len(results),
        regimes=sorted(regimes),
        symbols=sorted(symbols),
        gross_profit_usdt=gains,
        gross_loss_usdt=losses,
        profit_factor=gains / losses if losses else None,
        expectancy_usdt=sum(results) / len(results) if results else None,
        expectancy_ci95_usdt=bootstrap(results) if len(results) >= MIN_POSITIONS else None,
    )
    return facts


def _historical():
    data = {
        "source": "UNAVAILABLE",
        "symbols": [],
        "candidate_signals": None,
        "economic_ci95_usdt": None,
        "portfolio_simulated": False,
    }
    try:
        report = json.loads(
            (ROOT / "artifacts/research/net_expectancy_portfolio.json").read_text(encoding="utf-8")
        )
        if (
            report["strategy"] != EDGE_STRATEGY
            or report["model"] != EDGE_MODEL_VERSION
            or report["mode"] != "RETROSPECTIVE_JOINT_PAPER_PORTFOLIO"
        ):
            return data
        base = report["scenarios"]["base"]
        assets = base["assets"]
        if set(assets) != {"BTCUSDT", "ETHUSDT"}:
            return data
        for name in assets:
            manifest = json.loads(
                (ROOT / "artifacts/data" / (name + "-1h.manifest.json")).read_text(encoding="utf-8")
            )
            if report["source_sha256"][name] != manifest["sha256"]:
                return data
        rows = base["portfolios"]
        summary = {
            name: {
                k: row[k]
                for k in (
                    "initial_usdt",
                    "closed_positions",
                    "wins",
                    "losses",
                    "net_pnl_vs_cash_usdt",
                    "max_marked_drawdown_fraction",
                    "total_costs_usdt",
                    "profit_factor",
                )
            }
            for name, row in rows.items()
        }
        data.update(
            source=report["mode"],
            symbols=sorted(assets),
            candidate_signals=sum(item["online_candidates"] for item in assets.values()),
            start_utc=report["start_utc"],
            end_exclusive_utc=report["end_exclusive_utc"],
            portfolio_simulated=True,
            portfolios=summary,
            economic_ci95_usdt=rows["20"]["rough_block_mean_ci95_usdt"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return data


def _recent_account_check(state, now):
    from .binance_kz import DB_NAME

    facts = {"verified": False, "checked_at": None, "symbol": None}
    try:
        with _connect(state / DB_NAME) as db:
            row = db.execute("""SELECT e.checked_at,e.symbol FROM access_evidence e JOIN identity i
                                ON i.id=e.id AND i.uid_hash=e.uid_hash WHERE i.id=1""").fetchone()
        if row and type(row[0]) is int and isinstance(row[1], str):
            facts.update(verified=0 <= now - row[0] < 300, checked_at=row[0], symbol=row[1])
    except sqlite3.Error:
        pass
    return facts


def _report(state, now):
    coverage = _coverage(state / "observations.sqlite", now)
    accounts = {name: _account(state / (name + ".sqlite"), now) for name in ("primary", "scale")}
    account = accounts["primary"]
    count = account["disjoint_positions"]
    historical = _historical()
    access = _recent_account_check(state, now)
    forward = forward_gate(state, now)
    interval = account["expectancy_ci95_usdt"]
    enough = count >= MIN_POSITIONS and account["inconsistent_positions"] == 0
    pf = account["profit_factor"]
    pf_pass = (pf is not None and pf > 1.2) or (
        account["gross_loss_usdt"] == 0 and account["gross_profit_usdt"] > 0
    )
    days = coverage["consecutive_days"]

    def gate(name, label, passed, detail):
        return {"id": name, "label": label, "passed": bool(passed), "detail": detail}

    gates = [
        gate(
            "coverage",
            "Наблюдение 30 дней",
            days >= MIN_DAYS and coverage["recent_scan"],
            f"Полных последовательных дней UTC: {days} из {MIN_DAYS}.",
        ),
        gate(
            "sample",
            "Закрытые позиции новой стратегии",
            enough,
            f"Основной счёт: {count} непересекающихся окон из {MIN_POSITIONS}.",
        ),
        gate(
            "regimes",
            "Проверенные рыночные режимы",
            len(account["regimes"]) >= 2,
            "Режимы входа: " + (", ".join(account["regimes"]) or "нет наблюдений") + ".",
        ),
        gate(
            "net_expectancy",
            "Чистое ожидание на форвардных сделках",
            enough and interval is not None and interval[0] > 0 and pf_pass,
            "Требуются положительная нижняя граница 95%-интервала и profit factor выше 1,2.",
        ),
        gate(
            "independent_oos",
            "Независимый экономический тест",
            forward["passed"],
            forward["reason"],
        ),
        gate(
            "venue",
            "Выбор площадки и запись в реестре",
            True,
            "Binance Kazakhstan, BN KZ Technologies Limited. В реестре AFSA на 24.11.2026 статус лицензии AFSA-A-LA-2024-0028 — active.",
        ),
        gate(
            "account_access",
            "Доступ счёта к операциям",
            access["verified"],
            (
                f"Проверены UID, права и условия рынка {access['symbol']}. Для каждой заявки проводится отдельная проверка."
                if access["verified"]
                else "Ожидается свежая проверка UID, торговых прав и условий пары через приватный API."
            ),
        ),
        gate(
            "execution",
            "Адаптер реального счёта",
            True,
            "Реализован отдельный исполнитель подписанных спотовых LIMIT IOC для прямых пар к USDT. Журнал хранит подтверждённые исполнения и комиссии.",
        ),
    ]
    status = "NOT_READY_FOR_LIVE_TRADING"
    if all(g["passed"] for g in gates if g["id"] != "account_access"):
        status = "QUALIFIED_AWAITING_OPERATOR" if access["verified"] else "QUALIFIED_AWAITING_ACCOUNT_CHECK"
    return {
        "status": status,
        "as_of_utc_epoch": now,
        "paper_days": days,
        "closed_positions": count,
        "gates": gates,
        "facts": {
            "strategy": EDGE_STRATEGY,
            "model": EDGE_MODEL_VERSION,
            "accounts": accounts,
            "coverage": coverage,
            "historical": historical,
            "forward": forward,
            "venue": "Binance Kazakhstan",
            "legal_entity": "BN KZ Technologies Limited",
            "regulator_record": {
                "licence": "AFSA-A-LA-2024-0028",
                "status_at_check": "active",
                "checked_on": "2026-11-24",
                "source": "https://publicreg.myafsa.com/licence_details/AFSA-A-LA-2024-0028/",
            },
            "adapter_available": True,
            "account_access": access,
            "funding_supported": False,
        },
    }


@lru_cache(maxsize=16)
def _cached(path, period):
    return json.dumps(_report(Path(path), int(time.time())), allow_nan=False)


def get_live_readiness(state: Path) -> dict:
    """Returns an independent JSON-ready value; database reads are cached up to 15 seconds."""
    return json.loads(_cached(str(Path(state).resolve()), int(time.time()) // 15))
