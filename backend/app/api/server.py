"""Small local HTTP surface. Fixed routes, same-origin controls and per-client throttling."""

import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

from backend.app.api.presentation import ASSETS, PresentationHandler, research_summary
from backend.app.core.engine import PORTFOLIOS, ROOT
from backend.app.security.control import operator_token


class PaperServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, engine, *, owner=None):
        if owner is not None and addr[0] != "127.0.0.1":
            raise ValueError("The trading desk can bind only to IPv4 loopback")
        self.owner = owner
        self.engine = engine
        self.require_auth = addr[0] != "127.0.0.1"
        if self.require_auth and (addr[0] != "0.0.0.0" or not os.environ.get("PAPER_CONTROL_TOKEN")):
            raise ValueError("Container bind requires PAPER_CONTROL_TOKEN")
        self.token = secrets.token_urlsafe(32) if owner is not None else operator_token(engine.state)
        self.hits = {}
        self.guard = threading.Lock()
        super().__init__(addr, Handler)

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(6)
        return client, address

    def allowed(self, key):
        now = time.monotonic()
        with self.guard:
            if len(self.hits) > 512:
                self.hits = {ip: q for ip, q in self.hits.items() if q and now - q[-1] < 60}
            hits = self.hits.setdefault(key, deque())
            while hits and now - hits[0] >= 60:
                hits.popleft()
            if len(hits) >= 120:
                return False
            hits.append(now)
            return True


class Handler(PresentationHandler):
    server_version = "PaperTerminal/1"

    def check(self, control=False):
        if not self.server.allowed(self.client_address[0]):
            self.reply(429, {"error": "Rate limit"})
            return False
        host = self.headers.get("Host", "")
        try:
            parsed = urlsplit("//" + host)
            valid = parsed.hostname in ("127.0.0.1", "localhost") and parsed.port == self.server.server_port
        except ValueError:
            valid = False
        if not valid:
            self.reply(403, {"error": "Invalid Host"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + host:
            self.reply(403, {"error": "Invalid Origin"})
            return False
        if control or (self.server.require_auth and self.path.startswith("/api/")):
            header = self.headers.get("Authorization", "")
            if not hmac.compare_digest(header.encode(), ("Bearer " + self.server.token).encode()):
                self.reply(401, {"error": "Operator token required"})
                return False
        return True

    def do_GET(self):
        if not self.check(control=self.path == "/api/real-account" or self.path.startswith("/api/manual/")):
            return
        if self.path in ASSETS:
            filename, content_type = ASSETS[self.path]
            body = (ROOT / "frontend" / filename).read_bytes()
            if self.path == "/" and self.server.owner is not None:
                body = body.replace(b"<head>", b'<head><meta name="deployment-mode" content="private-owner">', 1)
            self.reply(200, body, content_type)
            return
        try:
            if self.path in ("/api/research", "/api/research/1h", "/api/research/15m", "/api/research/4h"):
                self.reply(200, research_summary(self.path.split("/")[-1]))
            elif self.path in ("/api/status/primary", "/api/status/scale"):
                self.reply(200, self.server.engine.view(self.path.split("/")[-1]))
            elif self.path == "/api/real-account":
                from backend.app.accounts.real import RealAccount
                from backend.app.execution.binance_kz import read_live_status
                from backend.app.execution.live_readiness import get_live_readiness
                from backend.app.execution.live_runner import read_auto_session

                snapshot = RealAccount(self.server.engine.state).snapshot()
                snapshot["readiness"] = get_live_readiness(self.server.engine.state)
                snapshot["live_execution"] = read_live_status(self.server.engine.state)
                snapshot["auto_session"] = read_auto_session(self.server.engine.state, ledger=snapshot["live_execution"])
                snapshot["manual"] = self.manual_status()
                self.reply(200, snapshot)
            elif self.path == "/api/manual/status":
                self.reply(200, self.manual_status())
            else:
                self.reply(404, {"error": "Unknown resource"})
        except (OSError, ValueError, TypeError, sqlite3.Error):
            self.reply(503, {"error": "Snapshot unavailable"})

    def manual_status(self):
        if self.server.owner is None:
            return {"enabled": False, "orders": [], "balance": None}
        return self.server.owner.status()

    def manual_control(self):
        from backend.app.execution.binance_kz import ExchangeError, LiveError

        desk = self.server.owner
        if desk is None:
            self.reply(403, {"error": "Откройте личный кабинет через Start-Private-Trading.cmd."})
            return
        try:
            length = int(self.headers.get("Content-Length", -1))
            if self.headers.get_content_type() != "application/json" or not 0 < length <= 2048:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if type(payload) is not dict or not all(
                isinstance(v, str) and 0 < len(v) <= 128 for v in payload.values()
            ):
                raise ValueError
            action = self.path.rsplit("/", 1)[-1]
            fields = set(payload)
            valid = (
                (
                    action == "preview"
                    and fields in ({"symbol", "side", "amount"}, {"symbol", "side", "amount", "limit_price"})
                )
                or (action in ("confirm", "reconcile") and fields == {"preview_id"})
                or (action == "balance" and not fields)
            )
            if not valid:
                raise ValueError
            self.reply(200, desk.execute(action, payload))
        except ExchangeError as exc:
            self.reply(
                503,
                {"error": f"Ответ Binance {exc.status}, код {exc.code}. Проверьте состояние заявки в журнале."},
            )
        except LiveError as exc:
            self.reply(409, {"error": str(exc)[:180]})
        except (ValueError, TypeError, KeyError, ArithmeticError):
            self.reply(400, {"error": "Проверьте параметры торгового поручения."})
        except (OSError, sqlite3.Error):
            self.reply(
                503, {"error": "Связь или журнал недоступны. Сверьте ранее поданную заявку по идентификатору."}
            )

    def real_account_control(self):
        from backend.app.accounts.real import RealAccount

        try:
            n = int(self.headers.get("Content-Length", -1))
            if self.headers.get_content_type() != "application/json" or not 0 < n <= 512 * 1024:
                raise ValueError("Требуется JSON размером до 512 КиБ.")
            payload = json.loads(self.rfile.read(n))
            account = RealAccount(self.server.engine.state)
            if (
                self.path.endswith("/import")
                and isinstance(payload, dict)
                and set(payload) == {"csv_text", "venue", "flows_complete"}
            ):
                data = account.import_statement(**payload)
            elif self.path.endswith("/sync") and payload == {"venue": "binance_kz"}:
                data = account.refresh_binance()
            else:
                raise ValueError("Проверьте площадку и поля запроса.")
            self.reply(200, data)
        except (ValueError, TypeError, KeyError) as exc:
            self.reply(400, {"error": str(exc)[:200]})
        except (OSError, sqlite3.Error):
            self.reply(503, {"error": "Хранилище или площадка временно недоступны."})

    def do_POST(self):
        if not self.check(control=True):
            return
        if self.path in (
            "/api/manual/preview",
            "/api/manual/confirm",
            "/api/manual/reconcile",
            "/api/manual/balance",
        ):
            self.manual_control()
            return
        if self.path in ("/api/real-account/import", "/api/real-account/sync"):
            self.real_account_control()
            return
        if self.path == "/api/shutdown" and self.headers.get("Content-Length", "0") == "0":
            self.reply(200, {"status": "STOPPING"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path != "/api/kill":
            self.reply(404, {"error": "Unknown control"})
            return
        try:
            n = int(self.headers.get("Content-Length", -1))
            if self.headers.get_content_type() != "application/json" or not 0 < n <= 200:
                raise ValueError()
            payload = json.loads(self.rfile.read(n))
            if (
                set(payload) != {"account", "enabled"}
                or payload["account"] not in PORTFOLIOS
                or type(payload["enabled"]) is not bool
            ):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "Invalid control payload"})
            return
        self.server.engine.brokers[payload["account"]].set_kill(payload["enabled"])
        self.reply(200, {"enabled": payload["enabled"], "account": payload["account"]})
