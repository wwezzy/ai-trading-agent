"""Small local HTTP surface. Fixed routes, same-origin controls and per-client throttling."""

import hmac
import json
import os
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

    def __init__(self, addr, engine):
        self.engine = engine
        self.require_auth = addr[0] != "127.0.0.1"
        if self.require_auth and (addr[0] != "0.0.0.0" or not os.environ.get("PAPER_CONTROL_TOKEN")):
            raise ValueError("Container bind requires PAPER_CONTROL_TOKEN")
        self.token = operator_token(engine.state)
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
        if not self.check(control=self.path == "/api/real-account"):
            return
        if self.path in ASSETS:
            filename, content_type = ASSETS[self.path]
            self.reply(200, (ROOT / "frontend" / filename).read_bytes(), content_type)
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

                snapshot = RealAccount(self.server.engine.state).snapshot()
                snapshot["readiness"] = get_live_readiness(self.server.engine.state)
                snapshot["live_execution"] = read_live_status(self.server.engine.state)
                self.reply(200, snapshot)
            else:
                self.reply(404, {"error": "Unknown resource"})
        except (OSError, ValueError, TypeError, sqlite3.Error):
            self.reply(503, {"error": "Snapshot unavailable"})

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
