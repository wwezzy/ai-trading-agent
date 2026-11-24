"""Retrospective score verification on shipped, checksummed spot candles.

The test window and cost assumptions are fixed. This is a forecast/outcome check;
portfolio state, exchange depth, and trade fills are not inferred from OHLCV.
"""

import argparse
import json
import math
import tomllib
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean

import numpy as np

from ..data.archive import ROOT as DATA
from ..data.market import SYMBOLS, MarketRules, Quote
from ..data.verify import verify_dataset
from ..risk.policy import RiskLimits
from .models import SPREAD
from .profit_probability import (
    MODEL_VERSION,
    PROBABILITY_THRESHOLD,
    STRATEGY,
    ProfitHistory,
    probability_signal,
)
from .run import atomic_json

START = datetime(2026, 4, 8, tzinfo=UTC)
END = datetime(2026, 11, 1, tzinfo=UTC)
HOUR = 3600
TICK = 0.01
BASE = Path(__file__).resolve().parents[3]


def summarize(rows):
    scored = [r for r in rows if r["realized_net_return"] is not None]
    return {
        "forecasts": len(rows),
        "mean_forecast": fmean(r["probability"] for r in rows) if rows else None,
        "outcomes": len(scored),
        "profitable_outcomes": sum(r["realized_net_return"] > 0 for r in scored),
        "realized_profitable_fraction": fmean(r["realized_net_return"] > 0 for r in scored) if scored else None,
        "mean_hypothetical_net_return": fmean(r["realized_net_return"] for r in scored) if scored else None,
    }


def check_symbol(symbol, data_dir, limits):
    bars = verify_dataset(data_dir, symbol, "1h")
    manifest_path = data_dir / f"{symbol}-1h.manifest.json"
    source_hash = json.loads(manifest_path.read_text(encoding="ascii"))["sha256"]
    history = ProfitHistory(bars)
    start, end = int(START.timestamp()), int(END.timestamp())
    decisions = [i for i, bar in enumerate(bars) if start <= bar.ts + HOUR < end]
    if len(decisions) != (end - start) // HOUR:
        raise ValueError("Incomplete evaluation window")
    outcomes = history.realized_returns(np.asarray(decisions), spread=SPREAD, tick=TICK, limits=limits)
    step = 0.00001 if symbol == "BTCUSDT" else 0.0001
    rules = MarketRules(step, step, 5.0, TICK)
    rows = []
    abstentions = Counter()
    runtime_checks = 0
    for offset, (i, realized) in enumerate(zip(decisions, outcomes, strict=True)):
        mid = bars[i + 1].open
        setup = history.setup(i, spread=SPREAD, tick=TICK, limits=limits, entry_gap=mid / bars[i].close - 1)
        probability = setup["profit_probability"]
        # Verify the offline scorer against the normal online entry point. The
        # quote uses only next-open price, available at the decision time.
        if offset % 257 == 0 or probability is not None and probability > PROBABILITY_THRESHOLD:
            now = bars[i].ts + HOUR
            quote = Quote(symbol, mid * (1 - SPREAD / 2), mid * (1 + SPREAD / 2), 1.0, 1.0, now)
            prefix = bars[max(0, i + 1 - 500) : i + 1]
            signal = probability_signal(prefix, quote, rules, now=now, limits=limits)
            online = signal["profit_probability"]
            if not (
                (probability is None and online is None)
                or (
                    probability is not None
                    and online is not None
                    and math.isclose(probability, online, abs_tol=1e-12)
                )
            ):
                raise ValueError(f"Offline score differs from online {symbol} at {now}")
            runtime_checks += 1
        if probability is None:
            abstentions[setup["reason"]] += 1
            continue
        if not math.isfinite(probability) or not 0 <= probability <= 1:
            raise ValueError("Invalid probability")
        rows.append(
            {
                "decision_utc": datetime.fromtimestamp(bars[i].ts + HOUR, UTC).isoformat(),
                "probability": probability,
                "expected_net_return": setup["expected_net_return"],
                "uncertainty": setup["uncertainty"],
                "analogs": setup["sample_size"],
                "action": setup["action"],
                "realized_net_return": float(realized) if math.isfinite(realized) else None,
            }
        )
    above = [r for r in rows if r["probability"] > PROBABILITY_THRESHOLD]
    eligible = [r for r in rows if r["action"] == "BUY"]
    if any(r["probability"] <= PROBABILITY_THRESHOLD for r in eligible):
        raise ValueError("Entry failed the strict threshold")
    bins = [
        ("[0,0.4)", [r for r in rows if r["probability"] < 0.4]),
        ("[0.4,0.6)", [r for r in rows if 0.4 <= r["probability"] < 0.6]),
        ("[0.6,0.8)", [r for r in rows if 0.6 <= r["probability"] < 0.8]),
        ("[0.8,0.9]", [r for r in rows if 0.8 <= r["probability"] <= PROBABILITY_THRESHOLD]),
        ("(0.9,1]", above),
    ]
    if sum(len(group) for _, group in bins) != len(rows):
        raise ValueError("Probability bin count mismatch")
    observed = [r for r in rows if r["realized_net_return"] is not None]
    return {
        "source_sha256": source_hash,
        "decision_hours": len(decisions),
        "unavailable_reasons": dict(abstentions),
        "online_prefix_crosschecks": runtime_checks,
        "all": summarize(rows),
        "max_forecast": max(rows, key=lambda r: r["probability"]) if rows else None,
        "positive_net_edge_hours_before_probability_filter": sum(
            r["expected_net_return"] > r["uncertainty"] for r in rows
        ),
        "above_threshold": summarize(above),
        "entry_candidates_before_portfolio_risk_checks": summarize(eligible),
        "threshold_crossings": above,
        "calibration_bins": {label: summarize(group) for label, group in bins},
        "binary_brier": fmean((r["probability"] - (r["realized_net_return"] > 0)) ** 2 for r in observed)
        if observed
        else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DATA)
    parser.add_argument("--output", type=Path, default=BASE / "artifacts/research/profit_threshold_check.json")
    args = parser.parse_args()
    with (BASE / "configs/risk.toml").open("rb") as file:
        limits = RiskLimits(**tomllib.load(file)["risk"])
    report = {
        "mode": "RETROSPECTIVE_FORECAST_CHECK",
        "strategy": STRATEGY,
        "model": MODEL_VERSION,
        "decision_start_utc": START.isoformat(),
        "decision_end_exclusive_utc": END.isoformat(),
        "interval": "1h",
        "probability_comparison": "strictly_greater_than",
        "threshold": PROBABILITY_THRESHOLD,
        "assumptions": {
            "fee_per_side": limits.fee_rate,
            "slippage_per_side": limits.slippage,
            "full_spread_proxy": SPREAD,
            "price_tick": TICK,
            "actual_historical_depth_available": False,
            "portfolio_simulated": False,
        },
        "assets": {symbol: check_symbol(symbol, args.data_dir, limits) for symbol in SYMBOLS},
    }
    atomic_json(args.output, report)
    print(
        json.dumps(
            {
                s: {
                    "decisions": a["decision_hours"],
                    "max": a["max_forecast"],
                    "above": a["above_threshold"],
                    "eligible": a["entry_candidates_before_portfolio_risk_checks"],
                }
                for s, a in report["assets"].items()
            },
            indent=2,
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
