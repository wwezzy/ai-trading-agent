"""Run the predeclared hourly research protocol once per completed UTC calendar month."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError

import numpy as np

from ..data.archive import ROOT as DATA, load_month, month_range, month_start, next_month, write_dataset
from ..data.market import SYMBOLS, DataError, checked_series
from ..data.verify import verify_dataset
from ..research import backtest, features, models, run as research, signals


BUNDLED = DATA.parent / "research"
INTERVAL = "1h"
DRIFT = {"min_labels": 100, "max_ece": 0.10, "excess_log_loss": 0.02, "max_ood": 0.05}


@contextmanager
def exclusive(root: Path):
    """SQLite releases the writer lock automatically even if a worker is killed."""
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "worker.lock.sqlite", timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield
    finally:
        conn.close()


def protocol() -> dict:
    # Changing research code, watch rules, or NumPy invalidates this experiment lineage.
    import hashlib

    files = [Path(module.__file__) for module in (backtest, features, models, research, signals)]
    files.append(Path(__file__))
    return {
        "interval": INTERVAL,
        "symbols": list(SYMBOLS),
        "holdout": "one complete UTC calendar month",
        "selection": "pre-month expanding walk-forward folds; frozen candidate set and costs",
        "prior": "preceding completed run's observer and pre-holdout selected strategy",
        "candidate_strategies": list(models.STRATEGIES),
        "version": models.STRATEGY_VERSION,
        "numpy": np.__version__,
        "drift_thresholds": DRIFT,
        "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
    }


def read_blob(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.pop("checksum") != models.digest(value) or value["format"] != signals.FORMAT:
        raise DataError("invalid frozen research artifact")
    return value


def seed_registry(root: Path, data: Path, model_dir: Path, now: datetime) -> dict:
    target = root / "registry.json"
    rules = protocol()
    if target.exists():
        registry = json.loads(target.read_text(encoding="utf-8"))
        if registry.pop("checksum") != models.digest(registry) or registry["protocol"] != rules:
            raise DataError("registry or research protocol changed; review the experiment lineage")
        return registry
    assets = {}
    for symbol in SYMBOLS:
        meta = json.loads((data / f"{symbol}-1h.manifest.json").read_text(encoding="utf-8"))
        blob = read_blob(model_dir / f"{symbol}_1h_model.json")
        cutoff = datetime.fromisoformat(meta["end_exclusive_utc"])
        if (
            cutoff.day != 1
            or cutoff.hour
            or cutoff.minute
            or cutoff.second
            or cutoff.utcoffset() != timedelta(0)
            or cutoff > now
            or meta["synthetic"] is not False
            or blob["source_sha256"] != meta["sha256"]
            or blob["symbol"] != symbol
            or blob["interval"] != INTERVAL
            or blob["observer"]["trained_through"] != int(cutoff.timestamp())
        ):
            raise DataError("seed models and complete source data must share the same cutoff")
        assets[symbol] = {"sha256": meta["sha256"], "cutoff": cutoff.strftime("%Y-%m"), "blob": blob}
    cutoffs = {a["cutoff"] for a in assets.values()}
    if len(cutoffs) != 1:
        raise DataError("seed assets end in different months")
    registry = {
        "registered_utc": now.isoformat(),
        "first_month": cutoffs.pop(),
        "protocol": rules,
        "assets": assets,
    }
    research.atomic_json(target, {**registry, "checksum": models.digest(registry)})
    return registry


def pending_month(root: Path, first: str, now: datetime) -> str | None:
    current = month_start(first)
    while next_month(current) <= now:
        ident = current.strftime("%Y-%m")
        if not (root / "monthly" / ident / "watch.json").exists():
            return ident
        current = next_month(current)
    return None


def prepare_dataset(data: Path, cache: Path, dest: Path, month: str, registry: dict, offline: bool) -> None:
    end = int(next_month(month_start(month)).timestamp())
    for symbol in SYMBOLS:
        bars = verify_dataset(data, symbol, INTERVAL)
        manifest = json.loads((data / f"{symbol}-1h.manifest.json").read_text(encoding="utf-8"))
        if manifest["sha256"] != registry["assets"][symbol]["sha256"]:
            raise DataError("seed dataset differs from registered snapshot")
        bars = [bar for bar in bars if bar.ts < end]

        def archive_month(source):
            name = source["url"].rsplit("/", 1)[-1]
            return name.removeprefix(f"{symbol}-1h-").removesuffix(".zip")

        sources = [source for source in manifest["sources"] if archive_month(source) <= month]
        if month >= registry["first_month"]:
            for ident in month_range(registry["first_month"], month):
                more, source = load_month(symbol, INTERVAL, ident, cache, offline=offline)
                bars.extend(more)
                sources.append(source)
        checked_series(bars)
        if bars[-1].ts + 3600 != end:
            raise DataError("incomplete monthly research window")
        write_dataset(dest, bars, sources, INTERVAL)


def frozen_comparison(folder: Path, month: str, prior: dict | None, challenger: dict) -> dict:
    start = int(month_start(month).timestamp())
    end = int(next_month(month_start(month)).timestamp())
    if prior is None:
        return {"available": False, "reason": "no eligible prior model before this holdout"}
    model = prior["observer"]
    if model["trained_through"] > start:
        raise DataError("prior model learned from holdout")
    frame, _ = research.read_data(folder, challenger["symbol"], INTERVAL)
    y = features.forward_returns(frame)
    prediction = models.outputs(frame, model)
    mask = frame.ok & np.isfinite(y) & (frame.ts >= start) & (frame.ts + (features.HORIZON + 1) * 3600 < end)
    truth = models.labels(y[mask])
    quality = models.quality(prediction["p"][mask], truth)
    naive = models.quality(np.tile(model["train_prior"], (len(truth), 1)), truth)
    start_idx = int(np.searchsorted(frame.ts, start))
    entries = models.candidate(frame, prediction, model, prior["strategy"])[0]
    result = backtest.simulate(frame, entries, start_idx, len(frame.ts))
    outliers = float(prediction["ood"][mask].mean()) if len(truth) else None
    drift = []
    if len(truth) >= DRIFT["min_labels"]:
        if quality["log_loss"] - naive["log_loss"] > DRIFT["excess_log_loss"]:
            drift.append("frozen forecast worse than its class prior")
        if quality["ece"] > DRIFT["max_ece"]:
            drift.append("calibration degraded")
        if outliers > DRIFT["max_ood"]:
            drift.append("feature distribution shifted")
    selected = challenger["selected_strategy"]
    return {
        "available": True,
        "reference_model": model["version"],
        "reference_strategy": prior["strategy"],
        "trained_through": model["trained_through"],
        "quality": quality,
        "prior_frequency_log_loss": naive.get("log_loss"),
        "ood_fraction": outliers,
        "drift_alerts": drift,
        "labels": len(truth),
        "reference_net_return": result["net_return"],
        "reference_closed_trades": result["trades"],
        "challenger_strategy": selected,
        "challenger_net_return": challenger["final"][selected]["net_return"],
        "challenger_minus_reference_net_return": challenger["final"][selected]["net_return"]
        - result["net_return"],
    }


def preceding(root: Path, registry: dict, month: str, symbol: str, replay: bool) -> dict | None:
    if replay:
        source = registry["assets"][symbol]["blob"]
        if source["evidence"]["test_first"] > month_start(month).timestamp():
            return None
        return {"observer": source["model"], "strategy": source["strategy"]}
    if month == registry["first_month"]:
        return registry["assets"][symbol]["blob"]
    previous = (month_start(month) - timedelta(days=1)).strftime("%Y-%m")
    return read_blob(root / "monthly" / previous / f"{symbol}_1h_model.json")


def run_once(
    state: Path,
    *,
    data: Path = DATA,
    model_dir: Path = BUNDLED,
    offline: bool = False,
    replay_month: str | None = None,
) -> dict:
    now = datetime.now(UTC)
    root = (state / "research-runs").resolve()
    if any(
        root == d or root.is_relative_to(d) for d in (DATA.parent.resolve(), data.resolve(), model_dir.resolve())
    ):
        raise ValueError("watcher state must be outside artifact and input directories")
    with exclusive(root):
        registry = seed_registry(root, data, model_dir, now)
        replay = replay_month is not None
        month = replay_month if replay else pending_month(root, registry["first_month"], now)
        if month is None:
            return {"status": "WAITING_FOR_COMPLETE_MONTH", "first_observation_month": registry["first_month"]}
        # Strict parsing precedes use in directory names. Replays use a separate branch.
        start = month_start(month)
        if month != start.strftime("%Y-%m") or next_month(start) > now:
            raise ValueError("month must be a completed YYYY-MM UTC")
        if replay and (not offline or month >= registry["first_month"]):
            raise ValueError("replay requires --offline and a completed bundled month")
        branch = root / ("replays" if replay else "monthly")
        destination = branch / month
        if (destination / "watch.json").exists():
            return {"status": "ALREADY_RECORDED", "path": str(destination)}
        plan = {
            "month": month,
            "test_start": int(start.timestamp()),
            "test_end": int(next_month(start).timestamp()),
            "policy": models.digest(registry["protocol"]),
            "design": "RETROSPECTIVE"
            if replay or datetime.fromisoformat(registry["registered_utc"]) > start
            else "PREDECLARED_MONTH",
            "automatic_promotion": False,
        }
        plan_path = branch / "plans" / f"{month}.json"
        if plan_path.exists() and json.loads(plan_path.read_text(encoding="utf-8")) != plan:
            raise DataError("month already has a different holdout plan")
        if not plan_path.exists():
            research.atomic_json(plan_path, plan)
        staging = branch / "staging" / month
        inputs, out = staging / "inputs", staging / "report"
        try:
            prepare_dataset(data, root / "cache", inputs, month, registry, offline)
        except HTTPError as exc:
            if exc.code == 404:
                return {"status": "AWAITING_ARCHIVE_PUBLICATION", "month": month}
            raise
        except FileNotFoundError as exc:
            if offline and str(exc).startswith("offline archive missing:"):
                return {"status": "WAITING_FOR_CACHED_ARCHIVE", "month": month}
            raise
        count = (plan["test_end"] - plan["test_start"]) // 3600
        summary = research.run(inputs, out, list(SYMBOLS), INTERVAL, holdout_bars=count)
        comparisons = {}
        for symbol, result in summary["assets"].items():
            if (result["test_first"], result["test_end"]) != (plan["test_start"], plan["test_end"]):
                raise DataError("runner evaluated a different holdout")
            ref = preceding(root, registry, month, symbol, replay)
            comparisons[symbol] = frozen_comparison(inputs, month, ref, result)
        report = dict(
            plan,
            completed_utc=datetime.now(UTC).isoformat(),
            status="RESEARCH_ONLY",
            evidence=summary["status"],
            comparison=comparisons,
        )
        research.atomic_json(out / "watch.json", report)
        os.replace(out, destination)
        for symbol in SYMBOLS:
            for ext in (".csv", ".manifest.json"):
                (inputs / (symbol + "-1h" + ext)).unlink(missing_ok=True)
        return {"status": "RECORDED", "design": plan["design"], "path": str(destination)}


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--state-dir", type=Path, default=Path("state"))
    cli.add_argument("--once", action="store_true")
    cli.add_argument("--offline", action="store_true")
    cli.add_argument("--replay-month", help="explicitly retrospective offline replay, e.g. 2026-10")
    cli.add_argument("--poll-seconds", type=int, default=21600)
    args = cli.parse_args()
    if args.poll_seconds < 60 or (args.replay_month and not (args.offline and args.once)):
        cli.error("minimum polling interval is 60 seconds; replays require --offline --once")
    while True:
        try:
            result = run_once(args.state_dir, offline=args.offline, replay_month=args.replay_month)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            if args.once:
                raise SystemExit(str(exc)) from exc
            logging.warning("Monthly research failed (%s): %s", type(exc).__name__, exc)
        if args.once:
            break
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
