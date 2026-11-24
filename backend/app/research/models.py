"""Small, auditable three-class ridge-regularized logistic model in NumPy."""

import hashlib
import json

import numpy as np

from .features import FEATURES, HORIZON, SECONDS, forward_returns

FEE, SLIP, SPREAD = 0.001, 0.0005, 0.0002
ROUND_TRIP = 2 * (FEE + SLIP) + SPREAD
STRATEGIES = (
    "trend",
    "momentum",
    "reversion",
    "crossover",
    "breakout",
    "vol_breakout",
    "regime_adaptive",
    "ml_class",
    "ml_return",
)
STRATEGY_VERSION = "spot-h4-v1"
BAD = ("abnormal", "thin_volume", "high_vol")


def digest(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def probabilities(logits):
    exp = np.exp(logits - np.max(logits, axis=1, keepdims=True))
    return exp / exp.sum(axis=1, keepdims=True)


def labels(r):
    return np.where(r > ROUND_TRIP, 2, np.where(r < -ROUND_TRIP, 0, 1))


def rule_masks(frame):
    f, c = frame.f, frame.c
    bull = f["regime"] == "bull"
    sideways = np.isin(f["regime"], ["sideways", "low_vol"])
    trend = bull & (f["macd"] > f["macd_signal"])
    rev = sideways & (c <= f["bb_lower"]) & (f["rsi"] < 35)
    return {
        "trend": trend,
        "momentum": (f["roc24"] > 0.01) & (f["roc4"] > 0),
        "reversion": rev,
        "crossover": (f["trend"] > 0) & (np.r_[0.0, f["trend"][:-1]] <= 0),
        "breakout": c > f["resistance"],
        "vol_breakout": (c > f["bb_upper"]) & (f["volume_z"] > 1),
        "regime_adaptive": (bull & (c > f["resistance"])) | rev,
    }


def fit_model(frame, eval_start):
    """Calibration ends with purged labels BEFORE eval_start, train ends before calibration."""
    yr = round(365 * 86400 / SECONDS[frame.interval])
    first = max(0, eval_start - 2 * yr)
    cal_start = first + int(0.8 * (eval_start - first))
    r = forward_returns(frame)
    valid = frame.ok & np.isfinite(r)
    ix = np.arange(len(r))
    train = valid & (ix >= first) & (ix + HORIZON + 1 < cal_start)
    cal = valid & (ix >= cal_start) & (ix + HORIZON + 1 < eval_start)
    if train.sum() < 100 or cal.sum() < 40:
        raise ValueError("insufficient pre-evaluation training/calibration rows")
    y, yc = labels(r[train]), labels(r[cal])
    if len(np.unique(y)) < 3:
        raise ValueError("training window lacks all three return classes")
    mu, sigma = np.mean(frame.x[train], axis=0), np.maximum(np.std(frame.x[train], axis=0), 1e-8)

    def design(mask):
        xx = np.clip((frame.x[mask] - mu) / sigma, -8, 8)
        return np.column_stack([np.ones(len(xx)), xx])

    x, xc = design(train), design(cal)
    target = np.eye(3)[y]
    w = np.zeros((x.shape[1], 3))
    for _ in range(120):
        residual = probabilities(x @ w) - target
        grad = (x.T @ residual) / len(x)
        grad[1:] += 0.015 * w[1:]
        w -= 0.18 * grad
    logits = xc @ w
    temperatures = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 5.0]
    temp = min(temperatures, key=lambda t: -np.log(probabilities(logits / t)[np.arange(len(yc)), yc]).mean())
    class_mean = np.array([r[train][y == j].mean() for j in range(3)])
    calibrated = probabilities(logits / temp)
    err = calibrated @ class_mean - r[cal]
    # One conditional residual SEM per up-probability band; compensate for overlapping horizons.
    margins = []
    for lo, hi in zip([0, 0.2, 0.4, 0.6, 0.8], [0.2, 0.4, 0.6, 0.8, 1.01]):
        sample = err[(calibrated[:, 2] >= lo) & (calibrated[:, 2] < hi)]
        margins.append(
            float(1.96 * sample.std(ddof=1) / np.sqrt(len(sample) / HORIZON)) if len(sample) >= 25 else 1.0
        )
    rules = {}
    for name, mask in rule_masks(frame).items():
        sample = r[train & mask & ~np.isin(frame.f["regime"], BAD)]
        rules[name] = {
            "n": len(sample),
            "mean": float(sample.mean()) if len(sample) else 0.0,
            "margin": (
                float(1.96 * sample.std(ddof=1) / np.sqrt(len(sample) / HORIZON)) if len(sample) >= 25 else 1.0
            ),
            "p_up": float((sample > ROUND_TRIP).mean()) if len(sample) else 0.0,
        }
    model = dict(
        features=list(FEATURES),
        mean=mu.tolist(),
        scale=sigma.tolist(),
        weights=w.tolist(),
        temperature=temp,
        class_mean=class_mean.tolist(),
        margin_by_band=margins,
        rules=rules,
        train_prior=(np.bincount(y, minlength=3) / len(y)).tolist(),
        horizon=HORIZON,
        train_first=int(frame.ts[np.flatnonzero(train)[0]]),
        train_last=int(frame.ts[np.flatnonzero(train)[-1]]),
        calibration_first=int(frame.ts[np.flatnonzero(cal)[0]]),
        calibration_last=int(frame.ts[np.flatnonzero(cal)[-1]]),
        trained_through=int(frame.ts[eval_start - 1] + SECONDS[frame.interval]),
    )
    model["version"] = "softmax-" + digest(model)[:16]
    return model


def outputs(frame, model):
    z = (frame.x - np.array(model["mean"])) / np.array(model["scale"])
    ood = np.any(abs(z) > 6.0, axis=1)
    design = np.column_stack([np.ones(len(z)), np.clip(z, -8, 8)])
    logits = design @ np.array(model["weights"])
    p = probabilities(logits / model["temperature"])
    band = np.clip((np.nan_to_num(p[:, 2]) * 5).astype(int), 0, 4)
    return dict(
        p=p,
        raw_p=probabilities(logits),
        mean=p @ model["class_mean"],
        uncertainty=np.array(model["margin_by_band"])[band],
        ood=ood,
        rules=rule_masks(frame),
    )


def candidate(frame, pred, model, name, costs=ROUND_TRIP):
    if name in ("ml_return", "ml_class"):
        mean, margin, confidence = pred["mean"], pred["uncertainty"], pred["p"][:, 2]
        rule = confidence >= 0.5 if name == "ml_class" else np.ones(len(mean), dtype=bool)
    else:
        estimate = model["rules"][name]
        mean, margin, confidence = [np.full(len(frame.c), estimate[k]) for k in ("mean", "margin", "p_up")]
        rule = pred["rules"][name]
    tradable = frame.ok & ~np.isin(frame.f["regime"], BAD) & ~pred["ood"]
    net = mean - costs
    return rule & tradable & (net > margin), net, margin, confidence


def quality(p, y):
    m = len(y)
    if not m:
        return {"n": 0}
    guess = p.argmax(axis=1)
    bins = []
    confidence = p.max(axis=1)
    for b in range(10):
        take = np.minimum((confidence * 10).astype(int), 9) == b
        if take.any():
            bins.append(
                {
                    "n": int(take.sum()),
                    "confidence": float(confidence[take].mean()),
                    "accuracy": float((guess[take] == y[take]).mean()),
                }
            )
    scores = {}
    for cls, name in enumerate(("down", "flat", "up")):
        tp = np.sum((guess == cls) & (y == cls))
        precision = float(tp / max(1, np.sum(guess == cls)))
        recall = float(tp / max(1, np.sum(y == cls)))
        # Rank-based AUC with averaged ranks for tied probabilities.
        pos = y == cls
        npos, nneg = int(pos.sum()), int((~pos).sum())
        auc = None
        if npos and nneg:
            _, inv, counts = np.unique(p[:, cls], return_inverse=True, return_counts=True)
            ranks = (np.cumsum(counts) - (counts - 1) / 2)[inv]
            auc = float((ranks[pos].sum() - npos * (npos + 1) / 2) / (npos * nneg))
        scores[name] = dict(
            precision=precision, recall=recall, f1=2 * precision * recall / max(precision + recall, 1e-16), auc=auc
        )
    return dict(
        n=m,
        brier=float(np.square(p - np.eye(3)[y]).sum(axis=1).mean()),
        log_loss=float(-np.log(np.maximum(p[np.arange(m), y], 1e-15)).mean()),
        ece=float(sum(b["n"] * abs(b["accuracy"] - b["confidence"]) for b in bins) / m),
        classes=scores,
        reliability=bins,
    )
