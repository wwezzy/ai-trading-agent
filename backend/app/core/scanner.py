"""Screen every listed spot pair, then rank separately costed, closed-bar paper signals."""

from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import logging
from threading import Lock
from time import time

from backend.app.data.conversion import build_route, normalize_candles
from backend.app.data.market import DataError, Listing, RateLimited
from backend.app.execution.paper import Intent
from backend.app.research.profit_probability import (
    HISTORY,
    EDGE_MODEL_VERSION,
    EDGE_STRATEGY,
    expectancy_signal,
)

BATCH = 40
BENCHMARKS = ("BTCUSDT", "ETHUSDT")
log = logging.getLogger("spot_scanner")


@dataclass(frozen=True)
class Pair:
    listing: Listing
    bridge: Listing | None = None
    inverse: bool = False


def select_routes(listings):
    pairs = {}
    excluded = Counter()
    for listing in listings.values():
        if listing.base == "USDT":
            excluded["already_settlement_asset"] += 1
        elif listing.quote == "USDT":
            pairs[listing.symbol] = Pair(listing)
        else:
            direct = listings.get(listing.quote + "USDT")
            inverse = listings.get("USDT" + listing.quote)
            if direct or inverse:
                pairs[listing.symbol] = Pair(listing, direct or inverse, direct is None)
            else:
                excluded["no_usdt_conversion"] += 1
    return pairs, excluded


def priced(pair, books, limits, now):
    quote = books[pair.listing.symbol]
    rules = pair.listing.rules
    if pair.bridge is None:
        return quote, rules, None
    route = build_route(
        quote, rules, books[pair.bridge.symbol], pair.bridge.rules, inverse=pair.inverse, limits=limits, now=now
    )
    return route.quote, route.rules, route


def signal_rank(signal):
    edge = signal.get("net_edge")
    return (edge is not None, edge if edge is not None else 0.0, signal.get("expected_net_return") or 0.0)


class SpotScanner:
    def __init__(self, market, limits, brokers, store, *, clock=time, batch=BATCH):
        self.market, self.limits, self.brokers, self.store = market, limits, brokers, store
        self.clock, self.batch = clock, batch
        self.catalog = {}
        self.routes = {}
        self.catalog_time = 0
        self.history = OrderedDict()
        self.attempt = {}
        self.scores = {}
        self.charts = {}
        self.last_screen = {}
        self.catalog_lock = Lock()
        self.feed = None

    def listings(self):
        now = int(self.clock())
        with self.catalog_lock:
            if not self.catalog or now - self.catalog_time >= 900:
                catalog = self.market.spot_listings()
                routes, _ = select_routes(catalog)
                permissions = {symbol: pair.listing.quote for symbol, pair in routes.items()}
                for broker in self.brokers.values():
                    broker.set_probability_universe(permissions, EDGE_STRATEGY, EDGE_MODEL_VERSION)
                if self.feed is not None:
                    self.feed.update_symbols(catalog.keys())
                self.catalog, self.routes, self.catalog_time = catalog, routes, now
            return self.catalog, self.routes

    def _held(self):
        return {pos["symbol"] for b in self.brokers.values() if (pos := b.position(None))}

    def protect_positions(self):
        accounts = {}
        for broker in self.brokers.values():
            position = broker.position(None)
            if position:
                key = (position["symbol"], position.get("bridge_symbol"), position.get("bridge_inverse", False))
                accounts.setdefault(key, []).append(broker)
        for (symbol, bridge_symbol, inverse), brokers in accounts.items():
            try:
                # The held route is journalled at entry. Its exit must not wait for
                # market-wide discovery or switch conversion legs after a restart.
                rules = self._protection_rules(symbol)
                bridge_rules = self._protection_rules(bridge_symbol) if bridge_symbol else None
                quote = self.market.quote(symbol)
                route = None
                if bridge_symbol:
                    bridge = self.market.quote(bridge_symbol)
                    route = build_route(
                        quote,
                        rules,
                        bridge,
                        bridge_rules,
                        inverse=inverse,
                        limits=self.limits,
                        now=int(self.clock()),
                    )
                    quote, rules = route.quote, route.rules
                now = int(self.clock())
                for broker in brokers:
                    if broker.position(symbol):
                        broker.protect(quote, rules, now=now, route=route)
            except (KeyError, OSError, ValueError, RuntimeError) as exc:
                for broker in brokers:
                    if broker.position(symbol):
                        broker.record_failure(
                            "POSITION_QUOTE_" + type(exc).__name__, now=int(self.clock()), symbol=symbol
                        )

    def _protection_rules(self, symbol):
        listing = self.catalog.get(symbol)
        if listing and 0 <= self.clock() - self.catalog_time < 900:
            return listing.rules
        return self.market.rules(symbol)

    def _screen(self, catalog, routes, books, now):
        _, reasons = select_routes(catalog)
        eligible = {}
        for symbol, pair in routes.items():
            try:
                q, rules, route = priced(pair, books, self.limits, now)
                # Use the larger account for the broad screen. Each account is checked again at execution.
                if route:
                    route.forecast_quote(1000.0, self.limits)
                spread = 2 * (q.ask - q.bid) / (q.ask + q.bid)
                depth = min(q.ask_qty * q.ask, q.bid_qty * q.bid)
                if not 0 <= now - q.ts <= self.limits.quote_age_seconds:
                    reasons["stale_quote"] += 1
                elif spread > self.limits.max_spread:
                    reasons["spread_or_conversion_cost"] += 1
                elif min(500.0, depth) < rules.min_notional:
                    reasons["depth_or_minimum"] += 1
                else:
                    eligible[symbol] = depth
            except (KeyError, ValueError, ArithmeticError):
                reasons["missing_book_or_route_constraints"] += 1
        return eligible, dict(reasons)

    def _batch(self, eligible, hour):
        previous = sorted(
            (s for s in self.scores if s in eligible), key=lambda s: signal_rank(self.scores[s]), reverse=True
        )[:6]
        # Oldest unexamined name wins over liquidity on subsequent batches; no permanent top-N list.
        remaining = sorted(
            (s for s in eligible if self.attempt.get(s, -1) < hour),
            key=lambda s: (self.attempt.get(s, -1), -eligible[s], s),
        )
        priority = [s for s in (*BENCHMARKS, *sorted(self._held()), *previous) if s in eligible]
        if self.feed is not None and self.clock() - hour <= 90:
            hot = []
            for symbol in remaining:
                pair = self.routes[symbol]
                legs = (symbol, pair.bridge.symbol) if pair.bridge else (symbol,)
                if all(self._cached_hour(leg, hour) is not None for leg in legs):
                    hot.append(symbol)
            if hot:
                return list(dict.fromkeys(hot[:120] + [s for s in priority if s in hot]))
        return list(dict.fromkeys(priority + remaining[: self.batch]))

    def _cached_hour(self, symbol, hour):
        cached = self.history.get(symbol)
        if not cached:
            return None
        if cached[-1].ts + 3600 == hour:
            return cached
        if self.feed is not None and cached[-1].ts + 7200 == hour:
            closed = self.feed.completed(symbol, hour - 3600)
            if closed and closed.symbol == symbol and closed.interval == "1h" and closed.ts == hour - 3600:
                self.history[symbol] = cached[1:] + [closed]
                return self.history[symbol]
        return None

    def _histories(self, symbols, routes, hour):
        needed = set(symbols)
        needed.update(routes[s].bridge.symbol for s in symbols if routes[s].bridge)
        bars, errors = {}, {}
        missing = []
        for symbol in needed:
            cached = self._cached_hour(symbol, hour)
            if cached:
                bars[symbol] = cached
                self.history.move_to_end(symbol)
            else:
                missing.append(symbol)

        def fetch(symbol):
            series = self.market.candles(symbol, "1h", limit=HISTORY)
            if not series or series[-1].ts + 3600 != hour:
                raise DataError("STALE_OR_MISSING_HISTORY")
            return series

        with ThreadPoolExecutor(max_workers=6) as pool:
            pending = {pool.submit(fetch, s): s for s in missing}
            for job in as_completed(pending):
                s = pending[job]
                try:
                    bars[s] = self.history[s] = job.result()
                except RateLimited:
                    for other in pending:
                        other.cancel()
                    raise
                except (ValueError, OSError, RuntimeError) as exc:
                    errors[s] = type(exc).__name__
        while len(self.history) > 1600:
            self.history.popitem(last=False)
        return bars, errors

    def _snapshot(self, pair, books, raw_bars, now, capital):
        q, rules, route = priced(pair, books, self.limits, now)
        series = raw_bars[pair.listing.symbol]
        forecast_quote = q
        if route:
            series = normalize_candles(series, raw_bars[pair.bridge.symbol], inverse=pair.inverse)
            forecast_quote = route.forecast_quote(capital, self.limits)
        sig = expectancy_signal(
            series,
            forecast_quote,
            rules,
            now=now,
            limits=self.limits,
            market_spread=2 * (q.ask - q.bid) / (q.ask + q.bid),
        )
        return q, rules, route, series, sig

    def _try_entries(self, current, routes, raw_bars, hour):
        results = {key: {} for key in self.brokers}
        candidates = sorted(
            (s for s, sig in current.items() if sig["action"] == "BUY"),
            key=lambda s: signal_rank(current[s]),
            reverse=True,
        )
        if not candidates:
            return results
        for account, broker in self.brokers.items():
            state = broker.snapshot(now=int(self.clock()))
            if broker.position(None) or state["kill_switch"]:
                reason = "KILL_SWITCH" if state["kill_switch"] else "MAX_POSITIONS"
                results[account] = {
                    s: {"action": "NO_TRADE", "status": "OBSERVED", "reason": reason} for s in candidates
                }
                continue
            for symbol in candidates:
                pair = routes[symbol]
                try:
                    legs = [pair.listing] + ([pair.bridge] if pair.bridge else [])
                    books = {leg.symbol: self.market.quote(leg.symbol) for leg in legs}
                    now = int(self.clock())
                    if now // 3600 * 3600 != hour:
                        break
                    q, rules, route, bars, sig = self._snapshot(pair, books, raw_bars, now, state["equity"])
                    if sig["action"] != "BUY":
                        results[account][symbol] = {
                            "action": "NO_TRADE",
                            "status": "OBSERVED",
                            "reason": sig["reason"],
                        }
                        continue
                    intent = Intent(
                        action="BUY",
                        reason=sig["reason"],
                        strategy_version=EDGE_STRATEGY,
                        model_version=EDGE_MODEL_VERSION,
                        confidence=sig["confidence"],
                        profit_probability=sig["profit_probability"],
                        entry_regime=sig.get("regime"),
                        expected_net_return=sig["expected_net_return"],
                        uncertainty=sig["uncertainty"],
                        stop_fraction=sig["stop_fraction"],
                        expires_at=sig["expires_at"],
                    )
                    outcome = broker.process(
                        candle=bars[-1], quote=q, rules=rules, intent=intent, now=int(self.clock()), route=route
                    )
                    results[account][symbol] = outcome
                    if outcome["status"] in {"FILLED", "PARTIAL"}:
                        for other in candidates:
                            results[account].setdefault(
                                other,
                                {
                                    "action": "NO_TRADE",
                                    "status": "OBSERVED",
                                    "reason": "HIGHER_RANKED_POSITION_OPENED",
                                },
                            )
                        break
                except (KeyError, ValueError, OSError, RuntimeError) as exc:
                    results[account][symbol] = {
                        "action": "NO_TRADE",
                        "status": "REJECTED",
                        "reason": type(exc).__name__,
                    }
        return results

    def cycle(self):
        now = int(self.clock())
        hour = now // 3600 * 3600
        catalog, routes = self.listings()
        books = self.market.books()
        now = int(self.clock())
        eligible, excluded = self._screen(catalog, routes, books, now)
        batch = self._batch(eligible, hour)
        bars, errors = self._histories(batch, routes, hour)
        # Network/feature work must never move a quote's timestamp forward.
        if batch:
            books = self.market.books()
        current, charts = {}, {}
        failures = Counter()
        for symbol in batch:
            now = int(self.clock())
            self.attempt[symbol] = hour
            pair = routes[symbol]
            try:
                q, _, _, series, sig = self._snapshot(pair, books, bars, now, 1000.0)
                if q.ts > now or now - q.ts > self.limits.quote_age_seconds or now // 3600 * 3600 != hour:
                    raise DataError("STALE_SCAN")
                current[symbol] = sig
                self.scores[symbol] = dict(sig, evaluated_at=now, hour=hour)
                charts[symbol] = {
                    "ts": now,
                    "state": "OK",
                    "quote": asdict(q),
                    "interval": "1h",
                    "base": pair.listing.base,
                    "quote_asset": pair.listing.quote,
                    "bridge": pair.bridge.symbol if pair.bridge else None,
                    "bars": [asdict(b) for b in series[-72:]],
                    "signal": sig,
                }
            except (KeyError, ValueError, OSError, ArithmeticError) as exc:
                failures[errors.get(symbol, type(exc).__name__)] += 1
                self.scores.pop(symbol, None)
        checked = sum(self.attempt.get(s) == hour for s in eligible)
        selection_ready = checked == len(eligible) or int(self.clock()) - hour >= 50
        signals = {
            s: self.scores[s]
            for s in eligible
            if self.scores.get(s, {}).get("hour") == hour and self.scores[s]["action"] == "BUY"
        }
        decisions = (
            {key: {} for key in self.brokers}
            if not selection_ready or int(self.clock()) - hour > 90
            else self._try_entries(signals, routes, self.history, hour)
        )
        self.charts.update(charts)
        ranked = sorted(
            (s for s in eligible if self.scores.get(s, {}).get("hour") == hour),
            key=lambda s: signal_rank(self.scores[s]),
            reverse=True,
        )
        display = list(
            dict.fromkeys(
                [
                    s
                    for s in (
                        *BENCHMARKS,
                        *sorted(self._held()),
                        *ranked[:12],
                        *[s for d in decisions.values() for s in d],
                    )
                    if s in self.charts
                ]
            )
        )
        for symbol in display:
            if symbol not in charts:
                continue
            item = charts[symbol].copy()
            sig = item.pop("signal")
            item["signals"] = {key: sig for key in self.brokers}
            item["decisions"] = {
                key: decisions[key].get(
                    symbol,
                    {
                        "action": "NO_TRADE",
                        "reason": "AWAITING_MARKET_RANKING"
                        if not selection_ready and sig["action"] == "BUY"
                        else sig["reason"],
                    },
                )
                for key in self.brokers
            }
            self.store.record(item["ts"], symbol, "EXPECTANCY_SCAN", sig["reason"], item)
        ranking = [
            {
                "symbol": s,
                "base": routes[s].listing.base,
                "quote_asset": routes[s].listing.quote,
                "bridge": routes[s].bridge.symbol if routes[s].bridge else None,
                **{
                    k: self.scores[s].get(k)
                    for k in (
                        "profit_probability",
                        "sample_size",
                        "wins",
                        "reason",
                        "expected_net_return",
                        "uncertainty",
                        "net_edge",
                        "mean_win_return",
                        "mean_loss_return",
                        "evaluated_at",
                    )
                },
            }
            for s in ranked[:20]
        ]
        result = {
            "ts": int(self.clock()),
            "state": "OK" if current or not eligible else "DEGRADED",
            "listed": len(catalog),
            "eligible": len(eligible),
            "checked_this_hour": checked,
            "estimated_this_hour": sum(self.scores[s].get("profit_probability") is not None for s in ranked),
            "evaluated_batch": len(current),
            "failed_batch": dict(failures),
            "excluded": excluded,
            "positive_edge": sum((self.scores[s].get("net_edge") or 0) > 0 for s in ranked),
            "ranking": ranking,
            "display": display,
            "currencies": sorted({row.quote for row in catalog.values()}),
            "direct_candidates": [
                s
                for s in ranked
                if selection_ready and routes[s].bridge is None and (self.scores[s].get("net_edge") or 0) > 0
            ],
            "batch_size": self.batch,
            "hour": hour,
            "threshold": None,
            "entry_rule": "positive_net_expectancy",
            "strategy": EDGE_STRATEGY,
            "model": EDGE_MODEL_VERSION,
        }
        self.store.set_scan(result)
        self.last_screen = result
        self.charts = {s: self.charts[s] for s in display}
        return [
            {
                "symbol": "SPOT",
                "state": result["state"],
                "listed": len(catalog),
                "screened": checked,
                "ranked": len(ranked),
            }
        ]
