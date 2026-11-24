"""Small local HTTP surface. Fixed routes, same-origin controls and per-client throttling."""

import hmac
import json
import os
import sqlite3
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from backend.app.core.engine import PORTFOLIOS, ROOT
from backend.app.security.control import operator_token

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


def research_summary(interval="1h"):
    directory = ROOT / "artifacts/research"
    if interval in ("15m", "4h"):
        directory = directory / interval
    path = directory / "summary.json"
    if not path.is_file():
        return {"status": "NO_COMPLETED_EXPERIMENT", "results": []}
    archive = json.loads(path.read_text(encoding="utf-8"))
    trials = []
    for filename, label, days in (
        ("net_expectancy_portfolio.json", "BTC, ETH", 207),
        ("altcoin_expectancy.json", "BNB, SOL, XRP, ADA, DOGE, LINK", 61),
    ):
        source = ROOT / "artifacts/research" / filename
        if source.is_file():
            report = json.loads(source.read_bytes())
            for capital, p in report["scenarios"]["base"]["portfolios"].items():
                trials.append(
                    {
                        "assets": label,
                        "days": days,
                        "capital": float(capital),
                        "closed": p["closed_positions"],
                        "ending": p["ending_equity_marked_bid_usdt"],
                        "pnl": p["net_pnl_vs_cash_usdt"],
                        "net_return": p["net_return_fraction"],
                        "max_drawdown": p["max_marked_drawdown_fraction"],
                    }
                )
    archive["expectancy_trials"] = trials
    return archive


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


class Handler(BaseHTTPRequestHandler):
    server_version = "PaperTerminal/1"

    def log_message(self, *args):
        pass

    def reply(self, status, data, content_type="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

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
