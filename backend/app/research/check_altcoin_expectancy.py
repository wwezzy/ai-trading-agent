"""Fixed six-market, September–October 2026 retrospective replay of the v2 spot policy."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import tempfile
import tomllib

from ..data.archive import load_month
from ..data.market import MarketRules, checked_series
from ..risk.policy import RiskLimits
from .check_net_expectancy import PARTICIPATION, replay, scores
from .check_profit_threshold import BASE
from .models import SPREAD
from .profit_probability import EDGE_MODEL_VERSION, EDGE_STRATEGY, HISTORY, ProfitHistory
from .run import atomic_json

MONTHS = ("2026-08", "2026-09", "2026-10")
START = datetime(2026, 9, 1, tzinfo=UTC)
END = datetime(2026, 11, 1, tzinfo=UTC)
DATA = BASE / "artifacts/data/altcoin-check"
OUTPUT = BASE / "artifacts/research/altcoin_expectancy.json"
PRIOR_EXECUTION_REPORT = BASE / "artifacts/research/altcoin_execution_before_partial_fix.json"
# Declared research proxies. Historical exchange filters and order-book snapshots aren't present in OHLCV.
RULES = {
    "BNBUSDT": MarketRules(0.001, 0.001, 5.0, 0.01),
    "SOLUSDT": MarketRules(0.001, 0.001, 5.0, 0.01),
    "XRPUSDT": MarketRules(0.1, 0.1, 5.0, 0.0001),
    "ADAUSDT": MarketRules(0.1, 0.1, 5.0, 0.0001),
    "DOGEUSDT": MarketRules(1.0, 1.0, 5.0, 0.00001),
    "LINKUSDT": MarketRules(0.01, 0.01, 5.0, 0.001),
}


def load_universe(root, download=False):
    tasks = [(s, m) for s in RULES for m in MONTHS]
    bars, sources = {s: [] for s in RULES}, []
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(load_month, s, "1h", m, root, offline=not download) for s, m in tasks]
        for (symbol, month), job in zip(tasks, jobs, strict=True):
            candles, record = job.result()
            bars[symbol].extend(candles)
            sources.append(dict(symbol=symbol, month=month, **record))
    for rows in bars.values():
        checked_series(rows)
    manifest = {"venue": "Binance Spot", "interval": "1h", "synthetic": False, "sources": sources}
    path = root / "manifest.json"
    if download and not path.exists():
        atomic_json(path, manifest)
    if json.loads(path.read_text(encoding="utf-8")) != manifest:
        raise ValueError("Bundled archive manifest differs from the release checksums.")
    return bars, hashlib.sha256(path.read_bytes()).hexdigest()


def evaluation_indices(bars):
    if set(bars) != set(RULES):
        raise ValueError("All six predetermined markets must be supplied.")
    series = bars[next(iter(RULES))]
    expected = list(range(int(START.timestamp()), int(END.timestamp()), 3600))
    indices = [(b.ts, i) for i, b in enumerate(series) if START.timestamp() <= b.ts < END.timestamp()]
    grid = [b.ts for b in series]
    if any([b.ts for b in row] != grid for row in bars.values()):
        raise ValueError("The six fixed market histories must share one UTC grid.")
    if [ts for ts, _ in indices] != expected or indices[0][1] < HISTORY:
        raise ValueError("The evaluation period or its 500-hour warmup is incomplete.")
    return indices


def summarize_positions(report):
    by_symbol = {s: {"buys": 0, "closed_positions": 0, "wins": 0, "closed_net_usdt": 0.0} for s in RULES}
    for fill in report["fills"]:
        summary = by_symbol[fill["symbol"]]
        if fill["action"] == "BUY":
            summary["buys"] += 1
        pnl = fill["position_pnl"]
        if pnl is not None:
            summary["closed_positions"] += 1
            summary["wins"] += int(pnl > 0)
            summary["closed_net_usdt"] += pnl
    report["per_symbol"] = by_symbol
    if report["open_position"]:
        report["open_position"].pop("id", None)
    report.pop("entry_decisions")
    return report


def generate(bars, manifest_sha):
    indices = evaluation_indices(bars)
    histories = {s: ProfitHistory(rows) for s, rows in bars.items()}
    with (BASE / "configs/risk.toml").open("rb") as fh:
        base = RiskLimits(**tomllib.load(fh)["risk"])
    report = {
        "mode": "RETROSPECTIVE_ALTCOIN_JOINT_PAPER_PORTFOLIO",
        "strategy": EDGE_STRATEGY,
        "model": EDGE_MODEL_VERSION,
        "data_manifest_sha256": manifest_sha,
        "universe": list(RULES),
        "calendar": {
            "warmup_utc": "2026-08-01",
            "first_entry_utc": START.isoformat(),
            "end_exclusive_utc": END.isoformat(),
            "hourly_decisions": len(indices),
        },
        "cash_benchmark_yield": 0,
        "lookback_hours": HISTORY,
        "risk": asdict(base),
        "market_rule_proxies": {s: asdict(rule) for s, rule in RULES.items()},
        "max_positions": 1,
        "ranking": "descending net_edge, then expected_net_return, then declared universe order",
        "depth_proxy_fraction_of_previous_closed_hour_volume": PARTICIPATION,
        "actual_historical_depth_or_exchange_filters_verified": False,
        "prospective_evidence": False,
        "prior_execution_run": {
            "report": PRIOR_EXECUTION_REPORT.name,
            "report_sha256": hashlib.sha256(PRIOR_EXECUTION_REPORT.read_bytes()).hexdigest(),
            "execution_difference": "The earlier partial sell could leave unsellable residual inventory.",
        },
        "scenarios": {},
    }
    with tempfile.TemporaryDirectory() as tmp:
        for name, factor in (("base", 1), ("double_costs", 2)):
            limits = replace(base, fee_rate=base.fee_rate * factor, slippage=base.slippage * factor)
            spread = SPREAD * factor
            ranked, stats, audit = scores(bars, histories, indices, limits, spread, rules=RULES)
            portfolios = {}
            for capital in (20, 1000):
                path = Path(tmp) / f"{name}-{capital}.sqlite"
                snap = replay(path, capital, bars, indices, ranked, limits, spread, rules=RULES)
                portfolios[str(capital)] = summarize_positions(snap)
            report["scenarios"][name] = {
                "fee_per_side": limits.fee_rate,
                "slippage_per_side": limits.slippage,
                "full_spread": spread,
                "candidate_hours": len(ranked),
                "candidates": len(audit),
                "by_symbol": stats,
                "portfolios": portfolios,
            }
    return report


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--download-only", action="store_true", help="Fetch just the 18 fixed archives and checksums."
    )
    cli.add_argument("--data-dir", type=Path, default=DATA)
    cli.add_argument("--output", type=Path, default=OUTPUT)
    args = cli.parse_args()
    bars, sha = load_universe(args.data_dir, download=args.download_only)
    if args.download_only:
        print(f"Verified {len(RULES) * len(MONTHS)} archives at {args.data_dir}.")
        return
    report = generate(bars, sha)
    atomic_json(args.output, report)
    for name, scenario in report["scenarios"].items():
        print(
            name,
            scenario["candidate_hours"],
            {k: (p["closed_positions"], p["net_pnl_vs_cash_usdt"]) for k, p in scenario["portfolios"].items()},
        )


if __name__ == "__main__":
    main()
