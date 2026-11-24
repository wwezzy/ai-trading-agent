"""One feature row per CLOSED candle. All windows are strictly trailing."""

from dataclasses import dataclass
from itertools import groupby
from typing import Sequence

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
FEATURES = ("roc4", "roc24", "trend", "atr_pct", "volume_z", "rsi_scaled", "range_position", "higher_roc")
WARMUP = 96
HORIZON = 4


def rolling(x, window, method):
    out = np.full(len(x), np.nan)
    if len(x) >= window:
        out[window - 1 :] = method(sliding_window_view(x, window), axis=1)
    return out


def ew(x, alpha):
    y = np.empty_like(x)
    y[0] = x[0]
    for i in range(1, len(x)):
        y[i] = alpha * x[i] + (1 - alpha) * y[i - 1]
    return y


def lag(x, periods):
    y = np.full(len(x), np.nan)
    y[periods:] = x[:-periods]
    return y


def ratio(num, den, fallback=0.0):
    out = np.full(len(num), fallback)
    return np.divide(num, den, out=out, where=den > 1e-15)


def segment_features(o, h, low, c, v):
    e12, e26, e48 = (ew(c, 2 / (p + 1)) for p in (12, 26, 48))
    macd = e12 - e26
    prev = np.r_[c[0], c[:-1]]
    d = c - prev
    atr = ew(np.maximum.reduce([h - low, abs(h - prev), abs(low - prev)]), 1 / 14)
    gain, loss = ew(np.maximum(d, 0.0), 1 / 14), ew(np.maximum(-d, 0.0), 1 / 14)
    rsi = 100 * ratio(gain, gain + loss, 0.5)
    dh, dl = np.diff(h, prepend=h[0]), -np.diff(low, prepend=low[0])
    pdi = ew(np.where((dh > dl) & (dh > 0), dh, 0.0), 1 / 14)
    mdi = ew(np.where((dl > dh) & (dl > 0), dl, 0.0), 1 / 14)
    adx = 100 * ew(ratio(abs(pdi - mdi), pdi + mdi), 1 / 14)
    sma, std = rolling(c, 20, np.mean), rolling(c, 20, np.std)
    hi, lo = lag(rolling(h, 20, np.max), 1), lag(rolling(low, 20, np.min), 1)
    logv = np.log1p(v)
    vz = ratio(logv - rolling(logv, 48, np.mean), rolling(logv, 48, np.std))
    ret = np.log(c / prev)
    vol = rolling(ret, 24, np.std)
    vol_ref = rolling(vol, 48, np.mean)
    roc4, roc24 = c / lag(c, 4) - 1, c / lag(c, 24) - 1
    trend = (e12 - e48) / c
    regime = np.select(
        [
            abs(ret) > np.maximum(0.04, 5 * lag(vol, 1)),
            vz < -3,
            vol > 2 * vol_ref,
            (trend > 0) & (adx >= 20),
            (trend < 0) & (adx >= 20),
            vol < 0.6 * vol_ref,
        ],
        ["abnormal", "thin_volume", "high_vol", "bull", "bear", "low_vol"],
        default="sideways",
    )
    # OHLCV supports a rolling typical-price VWAP proxy, not trade-level VWAP.
    vwap = ratio(rolling(v * (h + low + c) / 3, 24, np.sum), rolling(v, 24, np.sum), np.nan)
    return dict(
        ema12=e12,
        ema48=e48,
        sma20=sma,
        rsi=rsi,
        macd=macd,
        macd_signal=ew(macd, 0.2),
        atr=atr,
        atr_pct=atr / c,
        adx=adx,
        bb_upper=sma + 2 * std,
        bb_lower=sma - 2 * std,
        resistance=hi,
        support=lo,
        vwap24_proxy=vwap,
        roc4=roc4,
        roc24=roc24,
        trend=trend,
        volume_z=vz,
        rsi_scaled=(rsi - 50) / 50,
        range_position=ratio(c - lo, hi - lo, 0.5),
        volatility=vol,
        regime=regime,
    )


@dataclass
class Frame:
    ts: np.ndarray
    o: np.ndarray
    h: np.ndarray
    low: np.ndarray
    c: np.ndarray
    v: np.ndarray
    f: dict
    x: np.ndarray
    ok: np.ndarray
    symbol: str
    interval: str


def make_frame(candles: Sequence) -> Frame:
    if not candles:
        raise ValueError("empty candle series")
    symbol, interval = candles[0].symbol, candles[0].interval
    if interval not in SECONDS or any((b.symbol, b.interval) != (symbol, interval) for b in candles):
        raise ValueError("mixed or unsupported candle series")
    ts = np.asarray([b.ts for b in candles], dtype=np.int64)
    o, h, low, c, v = np.asarray([(b.open, b.high, b.low, b.close, b.volume) for b in candles], dtype=float).T
    dt = np.diff(ts)
    if (
        np.any(dt <= 0)
        or np.any(ts % SECONDS[interval])
        or not all(np.isfinite(x).all() for x in (o, h, low, c, v))
        or np.any(low <= 0)
        or np.any(low > np.minimum(o, c))
        or np.any(h < np.maximum(o, c))
        or np.any(v < 0)
    ):
        raise ValueError("invalid OHLCV or timestamp")
    segment = np.r_[0, np.cumsum(dt != SECONDS[interval])]
    parts = []
    ok = np.ones(len(ts), dtype=bool)
    for _, group in groupby(enumerate(segment), key=lambda p: p[1]):
        idx = [i for i, _ in group]
        sl = slice(idx[0], idx[-1] + 1)
        parts.append(segment_features(o[sl], h[sl], low[sl], c[sl], v[sl]))
        # At each UTC four-bar boundary publish the momentum of four completed
        # higher-timeframe candles. Forward-fill until the next higher bar closes.
        boundary = (ts[sl] + SECONDS[interval]) % (4 * SECONDS[interval]) == 0
        latest = np.maximum.accumulate(np.where(boundary, np.arange(len(idx)), -1))
        values = c[sl] / lag(c[sl], 16) - 1
        parts[-1]["higher_roc"] = np.where(latest >= 0, values[np.maximum(latest, 0)], np.nan)
        ok[idx[:WARMUP]] = False
    f = {k: np.concatenate([part[k] for part in parts]) for k in parts[0]}
    x = np.column_stack([f[k] for k in FEATURES])
    ok &= np.isfinite(x).all(axis=1)
    return Frame(ts, o, h, low, c, v, f, x, ok, symbol, interval)


def forward_returns(frame):
    """Return from next open to open four bars later; censor missing bars."""
    n = HORIZON + 1
    result = np.full(len(frame.c), np.nan)
    if len(result) > n:
        valid = frame.ts[n:] - frame.ts[:-n] == n * SECONDS[frame.interval]
        result[:-n] = np.where(valid, frame.o[n:] / frame.o[1 : 1 - n] - 1, np.nan)
    return result
