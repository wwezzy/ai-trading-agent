"""Chronological single-market replay. All account amounts are quote currency."""

from dataclasses import dataclass
from math import ceil, floor

import numpy as np

from ..risk.policy import RiskLimits, entry_size, execution_price, number
from .features import HORIZON, SECONDS
from .models import FEE, SLIP, SPREAD


@dataclass(frozen=True)
class Assumptions:
    capital: float = 20.0
    fee: float = FEE
    slippage: float = SLIP
    spread: float = SPREAD
    risk: float = 0.005
    exposure: float = 0.50
    min_notional: float = 5.0
    tick: float = 0.01
    participation: float = 0.0001  # use previous closed volume as available-size proxy
    delay: int = 1
    reject_every: int = 0


def bootstrap(trades):
    if len(trades) < 5:
        return None
    rng = np.random.default_rng(9271)
    a = np.array(trades)
    b = min(8, max(2, int(np.sqrt(len(a)))))
    starts = rng.integers(0, len(a), size=(1000, ceil(len(a) / b)))
    idx = (starts[:, :, None] + np.arange(b)) % len(a)
    means = a[idx.reshape(len(starts), -1)[:, : len(a)]].mean(axis=1)
    return np.quantile(means, [0.025, 0.975]).tolist()


def simulate(f, signals, start, end, config=None, *, exit_at_end=True):
    """Signals at close. Earliest fill next open; already-held gap stops use lower open."""
    a = config or Assumptions()
    if not 1 <= start < end <= len(f.ts) or a.delay < 1 or a.capital <= 0:
        raise ValueError("invalid replay boundaries or capital")
    step = {"BTCUSDT": 0.00001, "ETHUSDT": 0.0001}[f.symbol]
    cash = equity = peak = day_base = week_base = a.capital
    qty = basis = stop = fees = slip = spread = turnover = 0.0
    realized = []
    daily, ledger = {}, []
    rejected, fills, held, target_attempts, partials = 0, 0, 0, 0, 0
    dd = 0.0
    prior_day = prior_week = None
    day_lock = week_lock = dd_lock = False
    streak = cooldown = scheduled = 0
    closed_trade_pnl = 0.0
    dt = SECONDS[f.interval]
    exposed_segments = []
    entry_regime = ""
    pending_exit = ""
    policy = RiskLimits(risk_per_trade=a.risk, max_exposure=a.exposure, fee_rate=a.fee, slippage=a.slippage)
    slip_rate, tick = number(a.slippage), number(a.tick)

    def transact(ref, amount, buy, price):
        nonlocal cash, qty, basis, fees, slip, spread, turnover, fills, closed_trade_pnl, streak, cooldown
        sign = 1 if buy else -1
        notional, fee = price * amount, price * amount * a.fee
        fees += fee
        spread += ref * amount * a.spread / 2
        slip += (price - ref) * sign * amount - ref * amount * a.spread / 2
        turnover += notional
        fills += 1
        if buy:
            cash -= notional + fee
            qty, basis = amount, notional + fee
            return
        cost = basis * (amount / qty)
        pnl = notional - fee - cost
        cash += notional - fee
        basis -= cost
        qty -= amount
        closed_trade_pnl += pnl
        if qty < step / 2:
            qty = basis = 0.0
            realized.append(closed_trade_pnl)
            ledger.append(
                {
                    "entry_ts": entry_ts,
                    "exit_ts": int(f.ts[i]),
                    "pnl": closed_trade_pnl,
                    "regime": entry_regime,
                    "reason": exit_reason,
                    "price": price,
                }
            )
            streak = streak + 1 if closed_trade_pnl < 0 else 0
            if streak >= 3:
                cooldown = int(f.ts[i]) + 86400
                streak = 0
            closed_trade_pnl = 0.0

    for i in range(start, end):
        t = int(f.ts[i])
        day = t // 86400
        week = (day + 3) // 7  # ISO week starts Monday 00:00 UTC
        if day != prior_day:
            day_base, day_lock, prior_day = equity, False, day
        if week != prior_week:
            week_base, week_lock, prior_week = equity, False, week
        j = i - a.delay
        can_signal = j >= start and f.ts[i] - f.ts[j] == dt * a.delay and bool(signals[j])
        available = floor(max(0.0, f.v[i - 1]) * a.participation / step) * step
        had_position = qty > 0
        if had_position and f.ts[i] - f.ts[i - 1] != dt:
            raise ValueError("missing price history while position is open; outcome unidentified")
        if not qty and can_signal and i < end - 1 and not (day_lock or week_lock or dd_lock or t < cooldown):
            target_attempts += 1
            if a.reject_every and target_attempts % a.reject_every == 0:
                rejected += 1
            else:
                fraction = float(np.clip(2 * f.f["atr_pct"][j], 0.01, 0.05))
                ask = f.o[i] * (1 + a.spread / 2)
                bid = f.o[i] * (1 - a.spread / 2)
                try:
                    quote_price, target = entry_size(
                        number(equity),
                        number(cash),
                        number(bid),
                        number(ask),
                        number(fraction),
                        policy,
                        number(f.c[j]),
                        tick,
                    )
                    price, desired = float(quote_price), float(target)
                except ValueError:
                    price, desired = 0.0, 0.0
                amount = min(floor(desired / step) * step, available)
                if amount >= step and amount * price >= a.min_notional:
                    partials += int(amount + step / 2 < floor(desired / step) * step)
                    transact(f.o[i], amount, True, price)
                    stop, scheduled = price * (1 - fraction), t + HORIZON * dt
                    entry_ts, entry_regime = t, str(f.f["regime"][j])
                    pending_exit = ""
                    available -= amount
                else:
                    rejected += 1
        if qty:
            held += 1
            stop_mid = stop / (1 - a.spread / 2)
            if pending_exit:
                ref, exit_reason = f.o[i], pending_exit
            elif had_position and (t >= scheduled or f.o[i] <= stop_mid or day_lock or week_lock or dd_lock):
                ref = f.o[i]
                exit_reason = "gap_or_stop" if ref <= stop_mid else ("horizon" if t >= scheduled else "risk")
            elif f.low[i] <= stop_mid:
                ref, exit_reason = min(f.o[i], stop_mid), "stop"
            elif exit_at_end and i == end - 1:
                ref, exit_reason = f.c[i], "end_of_period"
            else:
                ref, exit_reason = None, ""
            if ref is not None:
                pending_exit = exit_reason
                amount = min(qty, available)
                price = float(execution_price(number(ref * (1 - a.spread / 2)), slip_rate, tick, False))
                if amount >= step * 0.999999 and amount * price >= a.min_notional:
                    partials += int(amount + step / 2 < qty)
                    transact(ref, amount, False, price)
                else:
                    rejected += 1
        marked_position = qty * f.c[i] * (1 - a.spread / 2)
        equity = cash + marked_position
        if qty:
            observed_exposure = marked_position / equity
            exposed_segments.append(observed_exposure)
            if not pending_exit and observed_exposure > a.exposure:
                pending_exit = "max_exposure"
        peak = max(peak, equity)
        dd = max(dd, 1 - equity / peak)
        day_lock |= equity <= day_base * 0.98
        week_lock |= equity <= week_base * 0.96
        dd_lock |= dd >= 0.08
        daily[day] = equity
    gains = [n for n in realized if n > 0]
    losses = [n for n in realized if n < 0]
    # Short or degenerate samples are explicitly undefined.
    n_days = (int(f.ts[end - 1]) - int(f.ts[start]) + dt) / 86400
    d = np.diff(np.log([a.capital, *daily.values()]))
    ann = (equity / a.capital) ** (365 / n_days) - 1 if n_days >= 365 else None
    sharpe = float(np.mean(d) / np.std(d, ddof=1) * np.sqrt(365)) if n_days >= 90 and np.std(d) > 1e-12 else None
    downside = np.sqrt(np.square(np.minimum(d, 0)).mean())
    sortino = float(np.mean(d) / downside * np.sqrt(365)) if n_days >= 90 and downside > 1e-12 else None
    net = equity / a.capital - 1
    return dict(
        trades=len(realized),
        fills=fills,
        rejected=rejected,
        partial_fills=partials,
        net_return=net,
        net_pnl=equity - a.capital,
        gross_return=net + (fees + slip + spread) / a.capital,
        fees=fees,
        slippage=slip,
        spread_cost=spread,
        turnover=turnover / a.capital,
        expectancy=float(np.mean(realized)) if realized else None,
        expectancy_ci=bootstrap(realized),
        profit_factor=sum(gains) / abs(sum(losses)) if losses else None,
        average_win=float(np.mean(gains)) if gains else None,
        average_loss=float(np.mean(losses)) if losses else None,
        win_rate=len(gains) / len(realized) if realized else None,
        exposure_time=held / (end - start),
        max_exposure=max(exposed_segments, default=0.0),
        max_drawdown=dd,
        annualized_return=ann,
        sharpe=sharpe,
        sortino=sortino,
        calmar=ann / dd if ann is not None and dd > 0 else None,
        terminal_quantity=qty,
        sample_bars=end - start,
        days=n_days,
        trades_per_day=len(realized) / n_days,
        first=int(f.ts[start]),
        last=int(f.ts[end - 1]),
        ledger=ledger,
    )


def hold_baseline(f, start, end, capital=20.0):
    step = {"BTCUSDT": 0.00001, "ETHUSDT": 0.0001}[f.symbol]
    entry = ceil(f.o[start] * (1 + SLIP + SPREAD / 2) / 0.01) * 0.01
    qty = floor(capital / (entry * (1 + FEE)) / step) * step
    exit_price = floor(f.c[end - 1] * (1 - SLIP - SPREAD / 2) / 0.01) * 0.01
    if qty * min(entry, exit_price) < 5:
        return {"net_return": None, "reason": "minimum notional"}
    cash = capital - qty * entry * (1 + FEE)
    equity = np.r_[capital, cash + qty * f.c[start:end], cash + qty * exit_price * (1 - FEE)]
    return {
        "net_return": float(equity[-1] / capital - 1),
        "max_drawdown": float(np.max(1 - equity / np.maximum.accumulate(equity))),
    }
