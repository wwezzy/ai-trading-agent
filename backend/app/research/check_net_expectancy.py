"""Joint, chronological replay on the bundled BTC/ETH history. No strategy selection or tuning."""

import argparse
import json
import math
import sqlite3
import tempfile
import tomllib
from collections import Counter
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from ..data.archive import ROOT as DATA
from ..data.market import MarketRules, Quote
from ..data.verify import verify_dataset
from ..execution.paper import PaperBroker
from ..risk.policy import Intent, RiskLimits
from .backtest import Assumptions, bootstrap
from .check_profit_threshold import BASE, END, HOUR, START, TICK
from .models import SPREAD
from .profit_probability import EDGE_MODEL_VERSION, EDGE_STRATEGY, HISTORY, ProfitHistory, expectancy_signal
from .run import atomic_json

SYMBOLS = ("BTCUSDT", "ETHUSDT")
RULES = {s: MarketRules(step, step, 5.0, TICK) for s, step in zip(SYMBOLS, (0.00001, 0.0001), strict=True)}
PARTICIPATION = Assumptions().participation
FIELDS = ("profit_probability", "expected_net_return", "uncertainty", "net_edge", "stop_fraction", "sample_size")


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat()


def book(symbol, mid, depth, spread, ts):
    return Quote(symbol, mid * (1 - spread / 2), mid * (1 + spread / 2), depth, depth, ts)


def scores(bars, histories, indices, limits, spread, *, rules=RULES):
    stats = {
        s: {
            "evaluations": 0,
            "complete_estimates": 0,
            "model_candidates": 0,
            "online_candidates": 0,
            "chronological_crosschecks": 0,
            "max_net_edge": None,
        }
        for s in rules
    }
    ranked, audit = {}, []
    for offset, (ts, i) in enumerate(indices):
        hourly = []
        for symbol in rules:
            series, history = bars[symbol], histories[symbol]
            prior, current = series[i - 1], series[i]
            quote = book(symbol, current.open, prior.volume * PARTICIPATION, spread, ts)
            estimate = history.expectancy_setup(
                i - 1,
                spread=spread,
                tick=rules[symbol].tick_size,
                limits=limits,
                entry_gap=current.open / prior.close - 1,
            )
            a = stats[symbol]
            a["evaluations"] += 1
            if estimate["net_edge"] is not None:
                a["complete_estimates"] += 1
                a["max_net_edge"] = max(
                    estimate["net_edge"], a["max_net_edge"] if a["max_net_edge"] is not None else -math.inf
                )
            candidate = estimate["action"] == "BUY"
            a["model_candidates"] += int(candidate)
            if not candidate and offset % 257 != 0:
                continue
            live = expectancy_signal(series[max(0, i - HISTORY) : i], quote, rules[symbol], limits=limits, now=ts)
            for k in FIELDS:
                if estimate[k] is None and live[k] is None:
                    continue
                if not math.isclose(estimate[k], live[k], abs_tol=1e-10):
                    raise ValueError(f"Online/prefix divergence at {symbol} {ts} {k}")
            a["chronological_crosschecks"] += 1
            if live["action"] == "BUY":
                if not candidate or not live["net_edge"] > 0:
                    raise ValueError("entry gate divergence")
                hourly.append((symbol, live))
                a["online_candidates"] += 1
                audit.append({"symbol": symbol, "decision_utc": iso(ts), **{k: live[k] for k in FIELDS}})
        if hourly:
            ranked[ts] = sorted(
                hourly, key=lambda item: (item[1]["net_edge"], item[1]["expected_net_return"]), reverse=True
            )
    return ranked, stats, audit


def replay(path, capital, bars, indices, ranked, limits, spread, *, rules=RULES):
    broker = PaperBroker(path, capital, expected_value_policy=True, limits=limits)
    broker.set_probability_universe({s: "USDT" for s in rules}, EDGE_STRATEGY, EDGE_MODEL_VERSION)
    decisions, rejected = [], Counter()
    held = None
    for ts, i in indices:

        def quote(symbol, mid, time):
            return book(symbol, mid, bars[symbol][i - 1].volume * PARTICIPATION, spread, time)

        def protect(pos, q):
            broker.protect(q, rules[pos["symbol"]], now=q.ts)
            return broker.position()

        if held:
            symbol = held["symbol"]
            held = protect(held, quote(symbol, bars[symbol][i].open, ts))
        for symbol, sig in ranked.get(ts, ()):
            if held:
                rejected["MAX_POSITIONS"] += 1
                continue
            mid = bars[symbol][i].open
            intent = Intent(
                action="BUY",
                reason=sig["reason"],
                strategy_version=EDGE_STRATEGY,
                model_version=EDGE_MODEL_VERSION,
                confidence=sig["confidence"],
                expected_net_return=sig["expected_net_return"],
                uncertainty=sig["uncertainty"],
                profit_probability=sig["profit_probability"],
                entry_regime=sig["regime"],
                stop_fraction=sig["stop_fraction"],
                expires_at=sig["expires_at"],
            )
            r = broker.process(
                candle=bars[symbol][i - 1],
                quote=quote(symbol, mid, ts),
                rules=rules[symbol],
                intent=intent,
                now=ts,
            )
            decisions.append(dict(utc=iso(ts), symbol=symbol, status=r["status"], reason=r["reason"]))
            if r.get("fill_id"):
                held = broker.position()
            else:
                rejected[r["reason"]] += 1
        if held:
            symbol = held["symbol"]
            bar = bars[symbol][i]
            # The bar's low establishes a crossing. Fill at the stop bid, or the worse open after a gap.
            # Intrabar clock is synthetic and is not used to select new entries.
            low_bid = bar.low * (1 - spread / 2)
            stop = held["stop_loss"]
            if low_bid <= stop:
                # position() exposes a float. Round the trigger down by one representable value so
                # conversion back to the broker's exact decimal cannot move it above the stored stop.
                stop_bid = min(math.nextafter(stop, -math.inf), bar.open * (1 - spread / 2))
                q = Quote(
                    symbol,
                    stop_bid,
                    stop_bid * (1 + spread / 2) / (1 - spread / 2),
                    bars[symbol][i - 1].volume * PARTICIPATION,
                    bars[symbol][i - 1].volume * PARTICIPATION,
                    ts + 1800,
                )
            else:
                q = quote(symbol, bar.low, ts + 1800)
            held = protect(held, q)
            if held:
                held = protect(held, quote(symbol, bar.close, ts + HOUR - 1))
    snap = broker.snapshot(now=indices[-1][0] + HOUR - 1)
    with closing(sqlite3.connect(path)) as db:
        fills = [json.loads(raw) for (raw,) in db.execute("SELECT data FROM paper_fills ORDER BY ts,rowid")]
        stored = json.loads(db.execute("SELECT data FROM paper_state WHERE id=1").fetchone()[0])
    completed = [f for f in fills if f["position_pnl"] is not None]
    entries = [f for f in fills if f["action"] == "BUY"]
    pnl = [f["position_pnl"] for f in completed]
    gains, losses = sum(max(0, p) for p in pnl), sum(max(0, -p) for p in pnl)
    costs = {k: sum(f[k] for f in fills) for k in ("fee", "spread_cost", "slippage_cost")}
    all_costs = sum(costs.values())
    edge = snap["equity"] - capital
    if not held and not math.isclose(edge, sum(pnl), abs_tol=1e-9):
        raise ValueError("portfolio cash and closed positions do not reconcile")
    return {
        "initial_usdt": capital,
        "cash_benchmark_final_usdt": capital,
        "ending_cash_usdt": float(stored["cash"]),
        "ending_equity_marked_bid_usdt": snap["equity"],
        "net_pnl_vs_cash_usdt": edge,
        "net_return_fraction": edge / capital,
        "gross_pnl_before_modeled_costs_usdt": edge + all_costs,
        "direct_costs_usdt": costs,
        "total_costs_usdt": all_costs,
        "turnover_usdt": sum(f["notional"] for f in fills),
        "max_marked_drawdown_fraction": float(stored["max_drawdown"]),
        "buys": len(entries),
        "sell_fills": sum(f["action"] == "SELL" for f in fills),
        "closed_positions": len(completed),
        "wins": sum(p > 0 for p in pnl),
        "losses": sum(p < 0 for p in pnl),
        "gross_profit_usdt": gains,
        "gross_loss_usdt": losses,
        "profit_factor": gains / losses if losses else None,
        "profit_factor_state": "finite"
        if losses
        else "zero_losses"
        if gains
        else "no_positive_or_negative_outcomes",
        "mean_net_pnl_usdt": sum(pnl) / len(pnl) if pnl else None,
        "rough_block_mean_ci95_usdt": bootstrap(pnl),
        "open_position": held,
        "candidate_rejections": dict(rejected),
        "entry_decisions": decisions,
        "fills": [
            {
                k: f[k]
                for k in (
                    "timestamp",
                    "action",
                    "symbol",
                    "price",
                    "qty",
                    "fee",
                    "spread_cost",
                    "slippage_cost",
                    "reason",
                    "position_pnl",
                )
            }
            for f in fills
        ],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", type=Path, default=DATA)
    p.add_argument("--output", type=Path, default=BASE / "artifacts/research/net_expectancy_portfolio.json")
    args = p.parse_args()
    with (BASE / "configs/risk.toml").open("rb") as fh:
        base_limits = RiskLimits(**tomllib.load(fh)["risk"])
    bars = {s: verify_dataset(args.data_dir, s, "1h") for s in SYMBOLS}
    if [b.ts for b in bars[SYMBOLS[0]]] != [b.ts for b in bars[SYMBOLS[1]]]:
        raise ValueError("markets are not time-aligned")
    histories = {s: ProfitHistory(bars[s]) for s in SYMBOLS}
    indices = [(b.ts, i) for i, b in enumerate(bars[SYMBOLS[0]]) if START.timestamp() <= b.ts < END.timestamp()]
    if len(indices) != (END - START).days * 24:
        raise ValueError("incomplete replay window")
    report = dict(
        mode="RETROSPECTIVE_JOINT_PAPER_PORTFOLIO",
        strategy=EDGE_STRATEGY,
        model=EDGE_MODEL_VERSION,
        start_utc=START.isoformat(),
        end_exclusive_utc=END.isoformat(),
        days=(END - START).days,
        model_lookback_hours=HISTORY,
        cash_benchmark_yield=0,
        risk=asdict(base_limits),
        source_sha256={
            s: json.loads((args.data_dir / f"{s}-1h.manifest.json").read_text())["sha256"] for s in SYMBOLS
        },
        market_rule_proxies={s: asdict(r) for s, r in RULES.items()},
        book_depth_fraction_of_last_closed_hour_volume=PARTICIPATION,
        entry_hour_open_and_single_position=True,
        actual_historical_depth_available=False,
        sampled_marks=["open", "low_or_protective_stop", "close"],
        scenarios={},
    )
    with tempfile.TemporaryDirectory() as tmp:
        for name, multiple in (("base", 1), ("double_costs", 2)):
            limits = replace(
                base_limits, fee_rate=base_limits.fee_rate * multiple, slippage=base_limits.slippage * multiple
            )
            spread = SPREAD * multiple
            ranked, stats, audit = scores(bars, histories, indices, limits, spread)
            report["scenarios"][name] = {
                "fee_rate_per_side": limits.fee_rate,
                "slippage_per_side": limits.slippage,
                "full_spread": spread,
                "assets": stats,
                "candidate_hours": len(ranked),
                "candidates": audit,
                "portfolios": {
                    str(n): replay(Path(tmp) / f"{name}-{n}.sqlite", n, bars, indices, ranked, limits, spread)
                    for n in (20, 1000)
                },
            }
    atomic_json(args.output, report)
    for name, scenario in report["scenarios"].items():
        print(
            name,
            "candidates",
            len(scenario["candidates"]),
            [(n, r["closed_positions"], r["net_pnl_vs_cash_usdt"]) for n, r in scenario["portfolios"].items()],
        )


if __name__ == "__main__":
    main()
