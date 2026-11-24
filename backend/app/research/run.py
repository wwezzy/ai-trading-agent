"""python -m backend.app.research.run --help"""

import argparse
import csv
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import numpy as np

from ..data.market import Candle
from .backtest import Assumptions, hold_baseline, simulate
from .features import FEATURES, HORIZON, SECONDS, forward_returns, make_frame
from .models import (
    ROUND_TRIP,
    STRATEGIES,
    STRATEGY_VERSION,
    candidate,
    digest,
    fit_model,
    labels,
    outputs,
    quality,
)
from .signals import FORMAT, gate_failures


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2, allow_nan=False)
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def read_data(folder, symbol, interval):
    stem = folder / f"{symbol}-{interval}"
    manifest = json.loads(stem.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    csv_path = stem.with_suffix(".csv")
    if (
        manifest["synthetic"] is not False
        or manifest["symbol"] != symbol
        or manifest["interval"] != interval
        or hashlib.sha256(csv_path.read_bytes()).hexdigest() != manifest["sha256"]
    ):
        raise ValueError("dataset identity/hash failed")
    with csv_path.open(encoding="utf-8", newline="") as fh:
        bars = [
            Candle(
                row["symbol"],
                row["interval"],
                int(row["ts"]),
                *[float(row[k]) for k in ("open", "high", "low", "close", "volume")],
            )
            for row in csv.DictReader(fh)
        ]
    if (
        len(bars) != manifest["rows"]
        or any((b.symbol, b.interval) != (symbol, interval) for b in bars)
        or not bars
        or bars[-1].ts + SECONDS[interval] > time.time()
    ):
        raise ValueError("dataset count, symbol, interval or end timestamp failed")
    return make_frame(bars), manifest


def metrics(result):
    return {k: v for k, v in result.items() if k != "ledger"}


def evaluate(frame, start, end, model, pred, names=STRATEGIES, config=None):
    config = config or Assumptions()
    costs = 2 * (config.fee + config.slippage) + config.spread
    return {
        name: simulate(frame, candidate(frame, pred, model, name, costs)[0], start, end, config) for name in names
    }


def validation_ablation(frame, pred, model, start, end, y):
    mask = frame.ok & np.isfinite(y) & (np.arange(len(y)) >= start) & (np.arange(len(y)) + HORIZON + 1 < end)
    truths = labels(y[mask])
    base = quality(pred["p"][mask], truths)["log_loss"]
    result = {}
    # Block permutation on pre-holdout validation only. Preserve structure inside 24-bar blocks.
    for k, name in enumerate(FEATURES):
        original = frame.x[mask].copy()
        blocks = [block for block in np.array_split(np.arange(len(original)), max(1, len(original) // 24))]
        rng = np.random.default_rng(171 + k)
        rng.shuffle(blocks)
        original[:, k] = original[np.concatenate(blocks), k]
        perturbed = replace(frame, x=original)
        altered = outputs(perturbed, model)["p"]
        result[name] = quality(altered, truths)["log_loss"] - base
    return result


def experiment(data, symbol, interval, holdout_bars=None):
    f, manifest = read_data(data, symbol, interval)
    n = len(f.c)
    if n < 1000:
        raise ValueError("need at least 1000 bars for three validation folds and a holdout")
    y = forward_returns(f)
    hold = int(n * 0.80) if holdout_bars is None else n - holdout_bars
    if hold < 700 or n - hold < 100:
        raise ValueError("require >=700 pre-test and >=100 holdout bars")
    bounds = (
        [int(n * r) for r in (0.44, 0.56, 0.68, 0.80)]
        if holdout_bars is None
        else [int(hold * r) for r in (0.55, 0.70, 0.85, 1.0)]
    )
    folds = []
    for start, end in zip(bounds, bounds[1:]):
        m = fit_model(f, start)
        p = outputs(f, m)
        res = evaluate(f, start, end, m, p)
        folds.append(
            dict(
                first=int(f.ts[start]),
                last=int(f.ts[end - 1]),
                model_version=m["version"],
                train_last=m["train_last"],
                calibration_first=m["calibration_first"],
                calibration_last=m["calibration_last"],
                pnl={s: x["net_pnl"] for s, x in res.items()},
                trades={s: x["trades"] for s, x in res.items()},
            )
        )
    importance = validation_ablation(f, p, m, start, end, y)

    def ranking(s):
        pnl = [fold["pnl"][s] for fold in folds]
        return (float(np.median(pnl)), sum(pnl), -STRATEGIES.index(s))

    selected = max(STRATEGIES, key=ranking)
    # Selection is final BEFORE fitting the frozen holdout model and scoring the test.
    m = fit_model(f, hold)
    p = outputs(f, m)
    results = evaluate(f, hold, n, m, p)
    config = Assumptions()
    variants = {
        "cost_x1.5": replace(
            config, fee=config.fee * 1.5, slippage=config.slippage * 1.5, spread=config.spread * 1.5
        ),
        "cost_x2": replace(config, fee=config.fee * 2, slippage=config.slippage * 2, spread=config.spread * 2),
        "delayed_and_rejected": replace(config, delay=2, reject_every=7),
        "risk_0.4pct": replace(config, risk=0.004),
        "risk_0.6pct": replace(config, risk=0.006),
        "capital_1000": replace(config, capital=1000.0),
    }
    stress = {}
    for label, cfg in variants.items():
        # Keep the SAME proposed entries when stressing costs, so degradation is observable.
        stress[label] = {s: metrics(simulate(f, candidate(f, p, m, s)[0], hold, n, cfg)) for s in STRATEGIES}
    req = f.ok & np.isfinite(y) & (np.arange(n) >= hold)
    truth = labels(y[req])
    q = {
        "calibrated": quality(p["p"][req], truth),
        "raw": quality(p["raw_p"][req], truth),
        "prior": quality(np.tile(m["train_prior"], (int(req.sum()), 1)), truth),
    }
    entry_diagnostics = {}
    for name in STRATEGIES:
        eligible, net, margin, conf = candidate(f, p, m, name)
        if name == "ml_class":
            setup = conf >= 0.5
        elif name == "ml_return":
            setup = np.ones(n, dtype=bool)
        else:
            setup = p["rules"][name]
        pool = req & setup
        entry_diagnostics[name] = dict(
            setups=int(pool.sum()),
            positive_net=int((pool & (net > 0)).sum()),
            above_margin=int((pool & (net > margin)).sum()),
            eligible=int((eligible & req).sum()),
        )
    training_ok = f.ok & (f.ts >= m["train_first"]) & (f.ts <= m["train_last"])
    corr = np.corrcoef(f.x[training_ok], rowvar=False)
    correlated = [
        {"a": FEATURES[i], "b": FEATURES[j], "r": float(corr[i, j])}
        for i in range(len(FEATURES))
        for j in range(i)
        if abs(corr[i, j]) >= 0.9
    ]
    raw_signals = f.ok & (f.f["roc4"] > 0)
    naive = simulate(f, raw_signals, hold, n)
    volatility = {r: int((f.f["regime"][hold:] == r).sum()) for r in np.unique(f.f["regime"][hold:])}
    audits = {}
    for s, x in results.items():
        ledger = x["ledger"]
        audits[s] = {
            k: x[k]
            for k in (
                "trades",
                "expectancy_ci",
                "profit_factor",
                "net_return",
                "max_drawdown",
                "terminal_quantity",
            )
        }
        audits[s].update(
            regimes=len({t["regime"] for t in ledger}),
            ex_top3_pnl=sum(sorted(t["pnl"] for t in ledger)[:-3]),
            positive_folds=int(sum(fold["pnl"][s] > 0 for fold in folds)),
            double_cost_return=stress["cost_x2"][s]["net_return"],
            stressed_execution_return=stress["delayed_and_rejected"][s]["net_return"],
            stress_exits_complete=all(
                stress[k][s]["terminal_quantity"] == 0 for k in ("cost_x1.5", "cost_x2", "delayed_and_rejected")
            ),
        )
    obs = fit_model(f, n)
    return dict(
        symbol=symbol,
        interval=interval,
        candles=n,
        first=int(f.ts[0]),
        last=int(f.ts[-1]),
        sha256=manifest["sha256"],
        selected_strategy=selected,
        walk_forward=folds,
        test_first=int(f.ts[hold]),
        test_end=int(f.ts[-1] + SECONDS[interval]),
        model_version=m["version"],
        train_first=m["train_first"],
        train_last=m["train_last"],
        calibration_first=m["calibration_first"],
        calibration_last=m["calibration_last"],
        final={s: metrics(r) for s, r in results.items()},
        baselines={
            "cash": {"net_return": 0.0},
            "buy_hold": hold_baseline(f, hold, n),
            "naive_momentum": metrics(naive),
        },
        quality=q,
        stress={k: v[selected] for k, v in stress.items()},
        feature_permutation_log_loss=importance,
        regime_bars=volatility,
        highly_correlated_training_features=correlated,
        entry_diagnostics=entry_diagnostics,
        ood_fraction=float(p["ood"][req].mean()),
        temperature=m["temperature"],
        observations={"model": obs["version"], "fit_through": obs["trained_through"]},
        _model=m,
        _observer=obs,
        _audits=audits,
        _ledger={s: r["ledger"] for s, r in results.items()} | {"naive_momentum": naive["ledger"]},
    )


def run(data, out, symbols, interval, holdout_bars=None):
    assets = {s: experiment(data, s, interval, holdout_bars) for s in symbols}
    config = asdict(Assumptions())
    config.update(
        interval=interval,
        horizon=HORIZON,
        round_trip_fraction=ROUND_TRIP,
        validation_boundaries=[0.44, 0.56, 0.68, 0.80] if holdout_bars is None else None,
        holdout_bars=holdout_bars,
        selection="median then total walk-forward PnL",
        bootstraps=1000,
        strategy_version=STRATEGY_VERSION,
    )
    for s, a in assets.items():
        peer = next((x for x in symbols if x != s), None)
        selected = a["selected_strategy"]
        evidence = dict(
            strategy=selected,
            model_version=a["model_version"],
            symbol=s,
            interval=interval,
            peer_symbol=peer,
            test_first=a["test_first"],
            test_end=a["test_end"],
            primary=a["_audits"][selected],
            peer=assets[peer]["_audits"][selected] if peer else None,
        )
        failures = gate_failures(evidence) if peer else ["peer asset evidence unavailable"]
        status = "INSUFFICIENT_EVIDENCE" if failures else "VALIDATED"
        blob = dict(
            format=FORMAT,
            symbol=s,
            interval=interval,
            strategy=selected,
            strategy_version=STRATEGY_VERSION,
            model=a["_model"],
            observer=a["_observer"],
            status=status,
            evidence=evidence,
            source_sha256=a["sha256"],
        )
        atomic_json(out / f"{s}_{interval}_model.json", blob | {"checksum": digest(blob)})
        atomic_json(out / f"{s}_{interval}_trades.json", a["_ledger"])
        a.update(status=status, reasons=failures)
    for a in assets.values():
        for k in tuple(a):
            if k.startswith("_"):
                a.pop(k)
    result = dict(
        mode="BACKTEST",
        status="INSUFFICIENT_EVIDENCE"
        if any(a["reasons"] for a in assets.values())
        else "VALIDATED_FOR_MANUAL_PAPER_REVIEW",
        config=config,
        assets=assets,
    )
    atomic_json(out / "summary.json", result)
    return result


def main():
    p = argparse.ArgumentParser(description="Walk-forward research on checksummed real crypto spot candles")
    p.add_argument("--data-dir", type=Path, default=Path("artifacts/data"))
    p.add_argument("--output-dir", type=Path, default=Path("artifacts/research"))
    p.add_argument("--interval", choices=tuple(SECONDS), default="1h")
    p.add_argument("--symbols", nargs="+", choices=("BTCUSDT", "ETHUSDT"), default=["BTCUSDT", "ETHUSDT"])
    p.add_argument(
        "--holdout-bars",
        type=int,
        help="Predeclare the trailing holdout length on new data. Default: final 20 percent.",
    )
    args = p.parse_args()
    result = run(
        args.data_dir, args.output_dir, list(dict.fromkeys(args.symbols)), args.interval, args.holdout_bars
    )
    for s, a in result["assets"].items():
        print(s, a["status"], a["selected_strategy"], a["final"][a["selected_strategy"]]["net_return"])
    print(args.output_dir / "summary.json")


if __name__ == "__main__":
    main()
