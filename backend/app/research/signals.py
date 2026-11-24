"""Runtime inference. The JSON artifact directory is trusted local configuration."""

import json
import math
from pathlib import Path
import time

import numpy as np

from .features import FEATURES, HORIZON, SECONDS, make_frame
from .models import STRATEGIES, STRATEGY_VERSION, candidate, digest, outputs

FORMAT = "spot-research-1"
MAX_MODEL_AGE = 90 * 86400


def gate_failures(evidence):
    """Require independently positive economic utility, adequate samples and stress survival."""
    failures = []
    for key in ("primary", "peer"):
        m = evidence[key]
        ci = m["expectancy_ci"]
        if (
            type(m["trades"]) is not int
            or m["trades"] < 0
            or type(m["regimes"]) is not int
            or not 0 <= m["regimes"] <= 7
            or type(m["positive_folds"]) is not int
            or not 0 <= m["positive_folds"] <= 3
            or not 0 <= m["max_drawdown"] <= 1
            or m["terminal_quantity"] < 0
            or (ci is not None and (len(ci) != 2 or ci[0] > ci[1]))
        ):
            raise ValueError("invalid evidence metrics")
        if m["trades"] < 30 or not ci or ci[0] <= 0:
            failures.append(key + ": insufficient trades or expectancy interval includes zero")
        if m["profit_factor"] is None or m["profit_factor"] <= 1.2 or m["net_return"] <= 0:
            failures.append(key + ": weak net result or profit factor")
        if m["max_drawdown"] >= 0.08 or m["terminal_quantity"] > 0:
            failures.append(key + ": drawdown or incomplete exit")
        if m["regimes"] < 2 or m["ex_top3_pnl"] <= 0:
            failures.append(key + ": result concentrated in few trades or regimes")
        if (
            m["double_cost_return"] <= 0
            or m["stressed_execution_return"] <= 0
            or m["stress_exits_complete"] is not True
        ):
            failures.append(key + ": stress failure")
        if m["positive_folds"] < 2:
            failures.append(key + ": insufficient positive walk-forward folds")
    return failures


def _load(path):
    if not path:
        raise ValueError("no research artifact")
    source = Path(path)
    if source.stat().st_size > 1_000_000:
        raise ValueError("oversized research artifact")
    with source.open(encoding="utf-8") as file:
        blob = json.load(file, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite")))
    if blob.pop("checksum") != digest(blob) or blob["format"] != FORMAT:
        raise ValueError("research artifact checksum/schema mismatch")
    if (
        blob["strategy_version"] != STRATEGY_VERSION
        or blob["strategy"] not in STRATEGIES
        or blob["symbol"] not in ("BTCUSDT", "ETHUSDT")
        or blob["interval"] not in SECONDS
    ):
        raise ValueError("incompatible strategy")
    for model in (blob["model"], blob["observer"]):
        copy = dict(model)
        version = copy.pop("version")
        if version != "softmax-" + digest(copy)[:16] or model["features"] != list(FEATURES):
            raise ValueError("incompatible model")
        if (
            np.shape(model["weights"]) != (len(FEATURES) + 1, 3)
            or np.shape(model["mean"]) != (len(FEATURES),)
            or np.shape(model["scale"]) != (len(FEATURES),)
            or np.any(np.array(model["scale"]) <= 0)
            or model["temperature"] <= 0
            or len(model["class_mean"]) != 3
            or len(model["margin_by_band"]) != 5
            or min(model["margin_by_band"]) < 0
            or model["horizon"] != HORIZON
        ):
            raise ValueError("invalid model dimensions or values")
    return blob


def _allowed(blob, strategy, now):
    if (
        strategy != blob["strategy"]
        or blob["status"] != "VALIDATED"
        or blob["evidence"]["model_version"] != blob["model"]["version"]
        or blob["evidence"]["strategy"] != strategy
        or blob["symbol"] != blob["evidence"]["symbol"]
        or blob["interval"] != blob["evidence"]["interval"]
        or {blob["evidence"]["peer_symbol"], blob["symbol"]} != {"BTCUSDT", "ETHUSDT"}
        or not blob["model"]["trained_through"]
        <= blob["evidence"]["test_first"]
        < blob["evidence"]["test_end"]
        <= now
        <= blob["model"]["trained_through"] + MAX_MODEL_AGE
    ):
        return False
    return not gate_failures(blob["evidence"])


def approved_version(artifact_path, active_strategy, *, now=None):
    try:
        b = _load(artifact_path)
        if _allowed(b, active_strategy, time.time() if now is None else now):
            return b["symbol"], b["interval"], b["strategy_version"], b["model"]["version"]
    except (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError):
        pass
    return None


def get_signal(candles, *, artifact_path=None, active_strategy=None, in_position=False, entry_ts=None, now=None):
    now = int(time.time() if now is None else now)
    s = dict(
        action="HOLD" if in_position else "NO_TRADE",
        reason="insufficient closed history",
        strategy_id=active_strategy,
        strategy_version=STRATEGY_VERSION,
        model_version=None,
        confidence=0.0,
        expected_net_return=0.0,
        estimated_risk=0.0,
        stop_fraction=0.02,
        stop_loss=None,
        take_profit=None,
        regime="unknown",
        expires_at=now,
        uncertainty=1.0,
        forecast=None,
        indicators={},
        evidence_status="INSUFFICIENT_EVIDENCE",
    )
    try:
        f = make_frame(candles)
        if not f.ok[-1]:
            return s
        dt = SECONDS[f.interval]
        closed = int(f.ts[-1]) + dt
        if now < closed or now >= closed + dt:
            s["reason"] = "stale or unfinished candle"
            return s
        s["expires_at"] = closed + dt
        s["regime"] = str(f.f["regime"][-1])
        s["indicators"] = {k: float(x[-1]) for k, x in f.f.items() if k != "regime" and math.isfinite(x[-1])}
        # An existing long can always request a risk-reducing exit when its horizon expires.
        if in_position and (entry_ts is None or now >= entry_ts + HORIZON * dt):
            s.update(action="SELL", reason="holding horizon reached or entry time unavailable")
            return s
        b = _load(artifact_path)
        if f.symbol != b["symbol"] or f.interval != b["interval"]:
            raise ValueError("artifact market/interval mismatch")
        active = bool(active_strategy and _allowed(b, active_strategy, now))
        model = b["model"] if active else b["observer"]
        age = now - model["trained_through"]
        if not 0 <= age <= MAX_MODEL_AGE:
            raise ValueError("forecast model expired or from future")
        pred = outputs(f, model)
        rule = b["strategy"]
        signal, net, margin, conf = candidate(f, pred, model, rule)
        p = pred["p"][-1]
        if not np.isfinite(p).all() or not np.isclose(p.sum(), 1):
            raise ValueError("invalid forecast probabilities")
        forecast = dict(
            p_down=float(p[0]),
            p_flat=float(p[1]),
            p_up=float(p[2]),
            expected_return=float(pred["mean"][-1]),
            uncertainty=float(pred["uncertainty"][-1]),
            ood=bool(pred["ood"][-1]),
            horizon_bars=HORIZON,
            asof=closed,
            expires_at=closed + dt,
            model_version=model["version"],
            status="ACTIVE" if active else "EXPERIMENTAL",
        )
        stop = float(np.clip(2 * f.f["atr_pct"][-1], 0.01, 0.05))
        s.update(
            strategy_id=rule,
            model_version=model["version"],
            forecast=forecast,
            confidence=float(conf[-1]),
            expected_net_return=float(net[-1]),
            uncertainty=float(margin[-1]),
            stop_fraction=stop,
            estimated_risk=stop,
            stop_loss=float(f.c[-1] * (1 - stop)),
            evidence_status=b["status"],
            reason="awaiting explicit activation of validated strategy",
        )
        if active and not in_position:
            s.update(
                action="BUY" if signal[-1] else "NO_TRADE",
                reason="positive net edge above uncertainty"
                if signal[-1]
                else "entry, regime, distribution or net-edge requirement not met",
            )
        elif active:
            s["reason"] = "within holding horizon"
        elif b["status"] != "VALIDATED":
            s["reason"] = "independent research evidence insufficient"
        return s
    except (ValueError, ArithmeticError, OSError, KeyError, TypeError, IndexError) as exc:
        s["reason"] = str(exc)[:200]
        return s
