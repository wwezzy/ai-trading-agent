"""Public paper scanner and authenticated personal portfolio tracker. No exchange order endpoints."""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

from backend.app.api.presentation import ASSETS, PresentationHandler, research_summary
from backend.app.core.engine import Engine, PORTFOLIOS, ROOT
from backend.app.data.hourly_feed import HourlyFeed
from backend.app.members import http as member_http


PAPER_ACCOUNTS = {f"/api/status/{account}": account for account in PORTFOLIOS}
REPORTS = {"/api/research": "1h", **{f"/api/research/{i}": i for i in ("15m", "1h", "4h")}}
PUBLIC_META = b'<meta name="deployment-mode" content="public-paper">'
MEMBER_ASSETS = {
    "/account/": ("member.html", "text/html; charset=utf-8"),
    "/account/member.js": ("member.js", "application/javascript; charset=utf-8"),
    "/account/member.css": ("member.css", "text/css; charset=utf-8"),
}


def serialize(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class PublicServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, engine, workers, *, members=None):
        self.engine = engine
        self.workers = workers
        self.members = members if members is not None else member_http.MemberAPI.from_env()
        self.views = {}
        self.view_lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(24)
        self.assets = {}
        for route, (filename, content_type) in (ASSETS | MEMBER_ASSETS).items():
            body = (ROOT / "frontend" / filename).read_bytes()
            if route == "/":
                if body.count(b"<head>") != 1:
                    raise ValueError("Public dashboard template has no unique head element")
                body = body.replace(b"<head>", b"<head>" + PUBLIC_META, 1)
            self.assets[route] = (body, content_type)
        self.reports = {interval: serialize(research_summary(interval)) for interval in set(REPORTS.values())}
        super().__init__(address, PublicHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(6)
        return connection, address

    def process_request(self, request, client_address):
        # Bound active HTTP threads even when many clients arrive via one upstream proxy.
        self.connections.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def paper_snapshot(self, account):
        # The allowlist has two keys. Multiple readers share a recent serialized snapshot.
        with self.view_lock:
            cached = self.views.get(account)
            if cached and time.monotonic() < cached[0]:
                return cached[1]
            snapshot = self.engine.paper_view(account)
            snapshot["portfolio"].pop("events", None)
            body = serialize(snapshot)
            self.views[account] = (time.monotonic() + 5, body)
            return body


class PublicHandler(PresentationHandler):
    server_version = "PaperDemo/1"

    def end_headers(self):
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Permissions-Policy",
            "publickey-credentials-create=(self), publickey-credentials-get=(self), camera=(), microphone=(), geolocation=()",
        )
        super().end_headers()

    def member_request(self):
        if self.server.members is None:
            self.reply(503, {"error": "Личный кабинет ещё не подключён к постоянному хранилищу."})
        else:
            self.server.members.dispatch(self)

    def do_GET(self):
        path = self.path
        if path in member_http.READ:
            self.member_request()
        elif path == "/account":
            self.reply(308, b"", headers=[("Location", "/account/")])
        elif path == "/healthz":
            ready = bool(self.server.workers) and all(worker.is_alive() for worker in self.server.workers)
            self.reply(200 if ready else 503, {"status": "ready" if ready else "unavailable", "mode": "PAPER"})
        elif path in self.server.assets:
            body, mime = self.server.assets[path]
            self.reply(200, body, mime)
        elif path in REPORTS:
            self.reply(200, self.server.reports[REPORTS[path]])
        elif path in PAPER_ACCOUNTS:
            try:
                body = self.server.paper_snapshot(PAPER_ACCOUNTS[path])
            except (OSError, sqlite3.Error, ValueError, TypeError):
                self.reply(503, {"error": "Paper snapshot unavailable"})
                return
            self.reply(200, body)
        else:
            self.reply(404, {"error": "Unknown public resource"})

    do_HEAD = do_GET

    def do_POST(self):
        if self.path in member_http.WRITES:
            self.member_request()
        else:
            self.method_unavailable()

    def method_unavailable(self):
        allow = "POST" if self.path in member_http.WRITES else "GET, HEAD"
        self.reply(405, {"error": "Method unavailable"}, allow=allow)

    do_PUT = do_PATCH = do_DELETE = method_unavailable


def main():
    owner_credentials = (
        "BINANCE_KZ_TRADE_KEY",
        "BINANCE_KZ_TRADE_SECRET",
        "BINANCE_KZ_ACCOUNT_UID",
        "REAL_BINANCE_KZ_READ_KEY",
        "REAL_BINANCE_KZ_READ_SECRET",
        "REAL_BINANCE_KZ_UID",
    )
    if any(os.environ.get(key) for key in owner_credentials):
        raise ValueError("Remove owner exchange credentials from the public deployment.")
    port = int(os.environ.get("PORT", "10000"))
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    stop = threading.Event()
    # A public process always starts with empty accounts. It never opens the operator's state directory.
    with tempfile.TemporaryDirectory(prefix="public-paper-") as state:
        engine = Engine(state)
        engine.scanner.feed = HourlyFeed()
        workers = (
            threading.Thread(name="paper-scan", target=engine.loop, args=(stop, 30), daemon=True),
            threading.Thread(name="paper-protection", target=engine.protect_loop, args=(stop,), daemon=True),
        )
        with PublicServer(("0.0.0.0", port), engine, workers) as server:
            for worker in workers:
                worker.start()

            def shutdown(*_):
                raise KeyboardInterrupt

            signal.signal(signal.SIGTERM, shutdown)
            logging.info("Public paper dashboard listening on port %s", port)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                for worker in workers:
                    worker.join()
                engine.scanner.feed.close()
                engine.notifier.close()


if __name__ == "__main__":
    main()
