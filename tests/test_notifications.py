"""Offline notification tests. Fake transports only."""

import threading
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from backend.app.monitoring.telegram import TelegramNotifications


class NotificationTests(unittest.TestCase):
    def test_opt_in_and_credentials_required(self):
        for env in (
            {},
            {"PAPER_TELEGRAM_ENABLED": "1"},
            {"TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_CHAT_ID": "7"},
            {"PAPER_TELEGRAM_ENABLED": "1", "TELEGRAM_BOT_TOKEN": "bad/url", "TELEGRAM_CHAT_ID": "7"},
        ):
            with patch.dict("os.environ", env, clear=True):
                n = TelegramNotifications.from_env()
                self.assertFalse(n.enabled)

    def test_only_safe_fields_and_no_duplicate_replay(self):
        sent = []
        n = TelegramNotifications(sent.append, started=0)
        self.addCleanup(n.close)
        t = int(datetime(2024, 1, 7, 23, 59, tzinfo=UTC).timestamp())
        s = {
            "mode": "PAPER",
            "kill_switch": True,
            "equity": 20.0,
            "daily_pnl": 0.01,
            "weekly_pnl": 0.45,
            "trades": [
                {
                    "timestamp": t,
                    "symbol": "BTCUSDT",
                    "action": "BUY",
                    "id": "password-secret",
                    "reason": "malicious url/password-secret",
                    "strategy_version": "password-secret",
                },
                {
                    "timestamp": t - 1,
                    "symbol": "ETHUSDT",
                    "action": "SELL",
                    "id": "2",
                    "position_pnl": 1.2,
                    "reason": "WEEKLY_LOSS_LIMIT",
                },
            ],
        }
        n.observe("primary", s, now=t)
        n.observe("primary", s, now=t)
        n.alert("API_DISCONNECTED", symbol="password-secret", now=t)
        n.alert("arbitrary password-secret", now=t)
        n.observe(
            "primary",
            dict(s, trades=[], kill_switch=False),
            now=t + 121,
            research={"status": "INSUFFICIENT_EVIDENCE", "strategies_tested": 7, "key": "password-secret"},
        )
        n._queue.join()
        content = "\n".join(sent)
        self.assertEqual(content.count("Открыта позиция"), 1)
        self.assertEqual(content.count("Закрыта позиция"), 1)
        self.assertIn("приостановлена оператором", content)
        self.assertIn("недельный лимит", content)
        self.assertIn("Итог наблюдений за 2024-01-07", content)
        self.assertIn("проверено стратегий 7", content)
        self.assertNotIn("password-secret", content)
        self.assertTrue(all(m.startswith("PAPER · ") for m in sent))

    def test_transient_delivery_failure_cannot_block_broker(self):
        started, unblock = threading.Event(), threading.Event()

        def slow_failure(text):
            started.set()
            unblock.wait(2)
            raise OSError("synthetic secret in provider exception")

        n = TelegramNotifications(slow_failure, started=0)
        self.addCleanup(n.close)
        self.addCleanup(unblock.set)
        n.alert("CRITICAL_ERROR", now=1)
        self.assertTrue(started.wait(1))
        for i in range(100):
            n.alert("CRITICAL_ERROR", now=(i + 1) * 1800)
        self.assertGreater(n.dropped, 0)
        self.assertLessEqual(n._queue.qsize(), 64)
        unblock.set()
        n._queue.join()
        self.assertGreater(n.failed, 0)


if __name__ == "__main__":
    unittest.main()
