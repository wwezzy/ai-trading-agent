"""Polling orchestration. A quote can trigger protection before feature/ML processing."""

import hashlib
import json
import logging
import time
import tomllib
from dataclasses import asdict
from pathlib import Path

from backend.app.core.state import State
from backend.app.core.scanner import SpotScanner, EDGE_STRATEGY, EDGE_MODEL_VERSION
from backend.app.data.market import PublicMarket
from backend.app.execution.paper import Intent, PaperBroker
from backend.app.monitoring.telegram import TelegramNotifications
from backend.app.research.signals import MAX_MODEL_AGE, approved_version, get_signal
from backend.app.risk.policy import RiskLimits
from backend.app.security.control import paper_only

ROOT = Path(__file__).resolve().parents[3]
SYMBOLS = ("BTCUSDT", "ETHUSDT")
PORTFOLIOS = {"primary": 20.0, "scale": 1000.0}
INTERVAL = "1h"
log = logging.getLogger("paper")


def prepare_state(path):
    paper_only()
    path = Path(path).resolve()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def approvals(state, now):
    """Only CLI-pinned local research artifacts can reach the broker allow-list."""
    result = {}
    for symbol in SYMBOLS:
        pin = state / f"{symbol}.approval.json"
        if not pin.exists():
            continue
        try:
            manifest = json.loads(pin.read_text())
            path = state / "approved" / (symbol + ".json")
            if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["sha256"]:
                continue
            key = approved_version(path, manifest["strategy"], now=now)
            if key and key[:2] == (symbol, INTERVAL):
                expires = int(json.loads(path.read_bytes())["model"]["trained_through"]) + MAX_MODEL_AGE
                result[symbol] = (path, manifest["strategy"], key, expires)
        except (OSError, KeyError, ValueError, TypeError):
            continue
    return result


class Engine:
    def __init__(self, state, *, market=None, clock=time.time, notifier=None, probability_mode=True):
        self.state = prepare_state(state)
        self.clock = clock
        self.market = market if market is not None else PublicMarket(min_request_interval=0.12)
        self.store = State(self.state / "observations.sqlite")
        self.started = int(clock())
        self.artifacts = approvals(self.state, self.started)
        with (ROOT / "configs/risk.toml").open("rb") as file:
            limits = RiskLimits(**tomllib.load(file)["risk"])
        active = {} if probability_mode else {item[2]: item[3] for item in self.artifacts.values()}
        self.brokers = {
            name: PaperBroker(
                self.state / f"{name}.sqlite",
                capital=capital,
                active=active,
                limits=limits,
                expected_value_policy=probability_mode,
            )
            for name, capital in PORTFOLIOS.items()
        }
        self._rules = {}
        self._bars = {}
        self.notifier = notifier or TelegramNotifications()
        self.scanner = (
            SpotScanner(self.market, limits, self.brokers, self.store, clock=clock) if probability_mode else None
        )

    def _candles(self, symbol, now):
        cached = self._bars.get(symbol)
        if not cached or cached[-1].ts + 3600 != now // 3600 * 3600:
            cached = self.market.candles(symbol, INTERVAL, limit=500)
            if not cached or cached[-1].ts + 3600 != int(self.clock()) // 3600 * 3600:
                raise ValueError("STALE_OR_MISSING_CLOSED_CANDLES")
            if any(b.ts - a.ts != 3600 for a, b in zip(cached, cached[1:])):
                raise ValueError("CANDLE_GAP")
            self._bars[symbol] = cached
        return cached

    def _cycle(self, symbol):
        now = int(self.clock())
        if symbol not in self._rules or now - self._rules[symbol][0] >= 3600:
            self._rules[symbol] = (now, self.market.rules(symbol))
        rules = self._rules[symbol][1]
        quote = self.market.quote(symbol)
        now = int(self.clock())
        protections = {key: broker.protect(quote, rules, now=now) for key, broker in self.brokers.items()}
        bars = self._candles(symbol, now)
        if int(self.clock()) - quote.ts >= 5:
            quote = self.market.quote(symbol)
        if not 0 <= int(self.clock()) - quote.ts < 15:
            raise ValueError("STALE_QUOTE")
        filename = f"{symbol}_{INTERVAL}_model.json"
        path = ROOT / "artifacts" / "research" / filename
        strategy = None
        if symbol in self.artifacts and now <= self.artifacts[symbol][3]:
            path, strategy, _, _ = self.artifacts[symbol]
        else:
            # Only the observer output is read here. No operator approval is granted,
            # and the broker's immutable allow-list remains independent of this folder.
            monthly = self.state / "research-runs" / "monthly"
            finished = sorted(monthly.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]/watch.json"))
            if finished:
                path = finished[-1].parent / filename
        decisions = {}
        signals = {}
        for key, broker in self.brokers.items():
            position = broker.position(symbol)
            now = int(self.clock())
            signal = get_signal(
                bars,
                artifact_path=path if path.is_file() else None,
                active_strategy=strategy,
                now=now,
                in_position=position is not None,
                entry_ts=position["opened_at"] if position else None,
            )
            # Bind a risk-reducing exit to the position actually owned by this account,
            # including exits after the corresponding model expired or was deactivated.
            owner = position if position and signal["action"] in ("SELL", "REDUCE_POSITION") else signal
            intent = Intent(
                action=signal["action"],
                reason=signal["reason"],
                strategy_version=owner["strategy_version"],
                model_version=owner["model_version"] or "",
                confidence=signal.get("confidence"),
                expected_net_return=signal.get("expected_net_return"),
                uncertainty=signal.get("uncertainty"),
                stop_fraction=signal.get("stop_fraction"),
                expires_at=signal.get("expires_at"),
                take_profit=signal.get("take_profit"),
            )
            decisions[key] = broker.process(
                candle=bars[-1], quote=quote, rules=rules, intent=intent, now=int(self.clock())
            )
            signals[key] = signal
        forecast = signals["primary"].get("forecast") or {}
        if forecast.get("ood") or "expired" in signals["primary"]["reason"]:
            self.notifier.alert("MODEL_DEGRADED", symbol=symbol, now=now)
        payload = {
            "ts": now,
            "state": "OK",
            "quote": asdict(quote),
            "bars": [asdict(b) for b in bars[-96:]],
            "signals": signals,
            "decisions": decisions,
            "protection": protections,
            "interval": INTERVAL,
        }
        self.store.record(now, symbol, "OBSERVATION", signals["primary"]["reason"], payload)
        return {"symbol": symbol, "state": "OK", "decision": decisions["primary"]}

    def _legacy_cycle(self):
        results = []
        for symbol in SYMBOLS:
            try:
                results.append(self._cycle(symbol))
            except Exception as exc:
                # The exceptions here originate from several adapter boundaries.
                # Persist a sanitized category, never a remote body, URL or credential.
                now = int(self.clock())
                detail = (
                    str(exc)
                    if str(exc) in {"STALE_QUOTE", "STALE_OR_MISSING_CLOSED_CANDLES", "CANDLE_GAP"}
                    else type(exc).__name__
                )
                for broker in self.brokers.values():
                    broker.record_failure(detail, now=now, symbol=symbol)
                self.notifier.alert("API_DISCONNECTED", symbol=symbol, now=now)
                last = self.store.observations().get(symbol, {})
                last.update(state="DEGRADED", error=detail, attempted_at=now)
                self.store.record(now, symbol, "DATA_OR_ENGINE_ERROR", detail, last)
                log.warning("%s suspended: %s", symbol, detail)
                results.append({"symbol": symbol, "state": "DEGRADED", "reason": detail})
        return results

    def cycle(self):
        if self.scanner:
            try:
                self.scanner.protect_positions()
                results = self.scanner.cycle()
            except Exception as exc:
                now = int(self.clock())
                state = self._current_scan()
                state.update(
                    state="DEGRADED",
                    attempted_at=now,
                    error=type(exc).__name__,
                    model=EDGE_MODEL_VERSION,
                    strategy=EDGE_STRATEGY,
                )
                self.store.set_scan(state)
                for broker in self.brokers.values():
                    broker.record_failure(type(exc).__name__, now=now)
                self.notifier.alert("API_DISCONNECTED", now=now)
                log.warning("Spot scan suspended: %s", type(exc).__name__)
                results = [{"state": "DEGRADED", "symbol": "SPOT", "reason": type(exc).__name__}]
        else:
            results = self._legacy_cycle()
        if self.notifier.enabled:
            report = {}
            try:
                research = json.loads((ROOT / "artifacts/research/summary.json").read_text(encoding="utf-8"))
                strategies = {name for a in research["assets"].values() for name in a["final"]}
                report = {"status": research["status"], "strategies_tested": len(strategies)}
            except (OSError, ValueError, KeyError, TypeError):
                pass
            for key, broker in self.brokers.items():
                self.notifier.observe(key, broker.snapshot(), research=report)
        return results

    def loop(self, stop, seconds):
        while not stop.is_set():
            try:
                self.cycle()
            except Exception as exc:
                log.error("Cycle halted: %s", type(exc).__name__)
                self.notifier.alert("CRITICAL_ERROR")
            scan = self.scanner.last_screen if self.scanner else {}
            warming = scan.get("checked_this_hour", 0) < scan.get("eligible", 0)
            delay = min(seconds, 2) if warming else seconds
            if self.scanner:
                since_open = self.clock() % 3600
                if warming and since_open < 90:
                    delay = 0.2
                delay = min(delay, max(0.2, 3600.5 - since_open))
            stop.wait(delay)

    def protect_loop(self, stop):
        while not stop.wait(5):
            try:
                self.scanner.protect_positions()
            except Exception as exc:
                log.warning("Position protection waiting: %s", type(exc).__name__)

    def _current_scan(self):
        scan = self.store.scan()
        return scan if scan.get("model") == EDGE_MODEL_VERSION and scan.get("strategy") == EDGE_STRATEGY else {}

    def paper_view(self, account):
        now = int(self.clock())
        scan = self._current_scan() if self.scanner else {}
        observations = self.store.observations(scan.get("display", []) if self.scanner else None)
        healthy = len(observations) == len(SYMBOLS) and all(
            item.get("state") == "OK" and 0 <= now - item.get("ts", 0) <= 180 for item in observations.values()
        )
        status = "ONLINE" if healthy else "WAITING_FOR_DATA" if not observations else "DEGRADED"
        if self.scanner:
            status = (
                "ONLINE"
                if scan.get("state") == "OK" and 0 <= now - scan.get("ts", 0) <= 180
                else "DEGRADED"
                if scan
                else "WAITING_FOR_DATA"
            )
        return {
            "mode": "PAPER",
            "account": account,
            "now": now,
            "started": self.started,
            "status": status,
            "scanner": scan,
            "portfolio": self.brokers[account].snapshot(now=now),
            "markets": observations,
            "active_strategies": [EDGE_STRATEGY]
            if self.scanner
            else [item[1] for item in self.artifacts.values() if now <= item[3]],
        }

    def view(self, account):
        return {
            **self.paper_view(account),
            "jobs": self.store.jobs(),
            "events": self.store.events(),
            "live_status": "SEPARATE_LIVE_EXECUTOR" if self.scanner else "NOT_READY_FOR_LIVE_TRADING",
        }
