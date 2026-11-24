"""Opt-in, best-effort Telegram notifications. Only locally formatted, allowlisted fields leave the process."""

import json
import math
import os
import queue
import re
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from http.client import HTTPSConnection

ACCOUNTS = {"primary", "scale"}
ASSETS = {"BTCUSDT", "ETHUSDT"}
ALERTS = {
    "API_DISCONNECTED": "Нет рыночных данных",
    "CRITICAL_ERROR": "Критическая ошибка цикла",
    "MODEL_DEGRADED": "Модель потеряла актуальность или сигнал вышел за область обучения",
    "KILL_SWITCH": "Торговля приостановлена оператором",
    "DAILY_LOSS_LIMIT": "Достигнут дневной лимит убытка",
    "WEEKLY_LOSS_LIMIT": "Достигнут недельный лимит убытка",
    "MAX_DRAWDOWN": "Достигнут лимит просадки",
    "LOSS_STREAK_COOLDOWN": "Торговая пауза после серии убытков",
    "API_CIRCUIT_OPEN": "Открытие позиций приостановлено из-за сбоев API",
}
STATUSES = {"INSUFFICIENT_EVIDENCE", "VALIDATED", "EXPERIMENTAL", "DISABLED", "NOT_READY_FOR_LIVE_TRADING"}


def _amount(value):
    if type(value) in (int, float) and math.isfinite(value):
        return f"{value:.2f}"
    return "н/д"


def _send(token, chat, text):
    connection = HTTPSConnection("api.telegram.org", timeout=4)
    try:
        body = json.dumps({"chat_id": chat, "text": text}, ensure_ascii=False).encode()
        connection.request("POST", f"/bot{token}/sendMessage", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200 or json.loads(response.read(65536)).get("ok") is not True:
            raise RuntimeError("notification delivery failed")
    finally:
        connection.close()


class TelegramNotifications:
    def __init__(self, sender=None, *, started=None):
        self._sender = sender
        self.enabled = sender is not None
        self._queue = queue.Queue(maxsize=64)
        self._lock = threading.Lock()
        self._seen = OrderedDict()
        self._periods = {}
        self._started = int(time.time() if started is None else started)
        self._stopped = threading.Event()
        self.dropped = self.failed = self.sent = 0
        if self.enabled:
            self._worker = threading.Thread(target=self._deliver, name="paper-notifications", daemon=True)
            self._worker.start()

    @classmethod
    def from_env(cls):
        if os.environ.get("PAPER_TELEGRAM_ENABLED") != "1":
            return cls()
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        chat = os.environ.get("TELEGRAM_CHAT_ID", "")
        if not re.fullmatch(r"\d{4,20}:[a-zA-Z0-9_-]{20,100}", token) or not re.fullmatch(r"-?\d{1,20}", chat):
            return cls()
        return cls(lambda message: _send(token, chat, message))

    def _emit(self, key, message):
        if not self.enabled or self._stopped.is_set():
            return
        with self._lock:
            if key in self._seen:
                return
            try:
                self._queue.put_nowait("PAPER · " + message)
            except queue.Full:
                self.dropped += 1
                return
            self._seen[key] = True
            if len(self._seen) > 1024:
                self._seen.popitem(last=False)

    def _deliver(self):
        while not self._stopped.is_set() or not self._queue.empty():
            try:
                message = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._sender(message)
                self.sent += 1
            except Exception:
                # Exceptions from network clients may include the bot token in their URL.
                self.failed += 1
            finally:
                self._queue.task_done()

    def close(self):
        if self.enabled:
            self._stopped.set()
            self._worker.join(timeout=1)

    def alert(self, kind, *, account=None, symbol=None, now=None):
        if not self.enabled or kind not in ALERTS:
            return
        account = account if account in ACCOUNTS else ""
        symbol = symbol if symbol in ASSETS else ""
        now = int(time.time() if now is None else now)
        self._emit((kind, account, symbol, now // 1800), " ".join(x for x in (ALERTS[kind], account, symbol) if x))

    def observe(self, account, snapshot, *, now=None, research=None):
        if not self.enabled or account not in ACCOUNTS or snapshot.get("mode") != "PAPER":
            return
        now = int(time.time() if now is None else now)
        # Repeated snapshots may include the same 150 fills. Never replay old history on startup.
        for fill in reversed(snapshot.get("trades", [])):
            if (
                fill.get("timestamp", 0) < self._started
                or fill.get("timestamp", 0) < now - 3600
                or fill.get("symbol") not in ASSETS
                or fill.get("action") not in {"BUY", "SELL"}
            ):
                continue
            label = "Открыта позиция" if fill["action"] == "BUY" else "Сокращена позиция"
            if fill.get("position_pnl") is not None:
                label = "Закрыта позиция"
            self._emit(("fill", account, fill["id"]), f"{label} · {account} · {fill['symbol']}")
            if fill.get("reason") in ALERTS:
                self.alert(fill["reason"], account=account, now=now)
        for result in snapshot.get("decisions", []):
            if (
                max(self._started, now - 120) <= result.get("timestamp", 0) <= now
                and result.get("reason") in ALERTS
            ):
                self.alert(result["reason"], account=account, now=now)
        if snapshot.get("kill_switch"):
            self.alert("KILL_SWITCH", account=account, now=now)
        date = datetime.fromtimestamp(now, UTC).date()
        day, week = date.isoformat(), date.isocalendar()[:2]
        previous = self._periods.get(account)
        if previous and previous["day"] != day:
            self._emit(
                ("daily", account, previous["day"]),
                f"Итог наблюдений за {previous['day']} UTC · {account}\n"
                f"Последняя оценка {previous['equity']} USDT · дневной PnL {previous['pnl']} USDT",
            )
        if previous and previous["week"] != week:
            data = research if isinstance(research, dict) else {}
            status = data.get("status")
            status = status if status in STATUSES else "нет оценки"
            count = data.get("strategies_tested")
            count = count if type(count) is int and 0 <= count < 10000 else "н/д"
            self._emit(
                ("weekly", account, previous["week"]),
                f"Недельный отчёт · {account} · {previous['week'][0]}-W{previous['week'][1]:02d}\n"
                f"PnL за неделю по последней оценке {previous['week_pnl']} USDT\n"
                f"Исследование · {status} · проверено стратегий {count}",
            )
        self._periods[account] = {
            "day": day,
            "week": week,
            "equity": _amount(snapshot.get("equity")),
            "pnl": _amount(snapshot.get("daily_pnl")),
            "week_pnl": _amount(snapshot.get("weekly_pnl")),
        }
