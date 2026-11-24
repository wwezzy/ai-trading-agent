"""Run from the project root with python -m backend.app."""

import argparse
import hashlib
import http.client
import json
import logging
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from backend.app.api.server import PaperServer
from backend.app.core.engine import Engine, INTERVAL, PORTFOLIOS, SYMBOLS, prepare_state
from backend.app.research.signals import approved_version
from backend.app.monitoring.telegram import TelegramNotifications
from backend.app.security.control import operator_token


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def activate(state, source, strategy):
    # Validate exactly the bytes being pinned, with no mutable research directory in the trade path.
    body = source.read_bytes()
    folder = state / "approved"
    folder.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".json", delete=False) as f:
        f.write(body)
        temp = Path(f.name)
    try:
        key = approved_version(temp, strategy, now=int(time.time()))
        if not key or key[0] not in SYMBOLS or key[1] != INTERVAL:
            raise ValueError("Artifact did not pass the independent evidence and freshness checks.")
        os.replace(temp, folder / (key[0] + ".json"))
        pin = {"strategy": strategy, "sha256": hashlib.sha256(body).hexdigest()}
        atomic_write(state / (key[0] + ".approval.json"), json.dumps(pin).encode())
    finally:
        temp.unlink(missing_ok=True)
    return {"symbol": key[0], "strategy": strategy, "effective": "on next engine start"}


def backup(state, parent):
    from datetime import UTC

    target = parent.resolve() / datetime.now(UTC).strftime("paper-%Y%m%dT%H%M%S%fZ")
    target.mkdir(parents=True)
    for filename in (
        "primary.sqlite",
        "scale.sqlite",
        "observations.sqlite",
        "real-account.sqlite",
        "live_binance_kz.sqlite",
        "live-session.sqlite",
    ):
        path = state / filename
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(target / filename)) as dest:
                    src.backup(dest)
                    if dest.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                        raise ValueError("Backup integrity verification failed")
    return {"backup": str(target), "databases": sorted(p.name for p in target.iterdir())}


def research_loop(engine, stop):
    from backend.app.monitoring.research_watch import run_once

    while not stop.is_set():
        try:
            result = run_once(engine.state)
            state = result["status"]
        except Exception as error:
            state = "ERROR_" + type(error).__name__
            logging.warning("Monthly research suspended: %s", state)
        engine.store.job("monthly_research", int(time.time()), state)
        stop.wait(6 * 3600)


def main():
    p = argparse.ArgumentParser(description="Spot research and paper execution")
    p.add_argument("--state", type=Path, default=Path(os.environ.get("PAPER_STATE_DIR", "var")))
    sub = p.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run market loop and local dashboard")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--host", choices=["127.0.0.1", "0.0.0.0"], default="127.0.0.1")
    serve.add_argument("--seconds", type=int, default=30, choices=range(5, 121), metavar="5..120")
    serve.add_argument("--no-research", action="store_true", help="disable the separate monthly research worker")
    once = sub.add_parser("once", help="scan one batch of ranked spot markets")
    sub.add_parser("token", help="print local operator token in this terminal")
    status = sub.add_parser("status")
    for command in (serve, once, status):
        command.add_argument(
            "--pinned-research",
            action="store_true",
            help="use pinned historical BTC/ETH research in a separate paper state directory",
        )
    shutdown = sub.add_parser("stop", help="gracefully stop the local terminal with the operator token")
    shutdown.add_argument("--port", type=int, default=8765)
    kill = sub.add_parser("kill")
    kill.add_argument("account", choices=PORTFOLIOS)
    kill.add_argument("setting", choices=["on", "off"])
    a = sub.add_parser("activate", help="pin an independently validated artifact for paper execution")
    a.add_argument("artifact", type=Path)
    a.add_argument("strategy")
    d = sub.add_parser("deactivate")
    d.add_argument("symbol", choices=SYMBOLS)
    b = sub.add_parser("backup")
    b.add_argument("destination", type=Path)
    args = p.parse_args()

    # JSON-formatted lines for ingest, with escaped message text.
    class EventFormat(logging.Formatter):
        def format(self, record):
            return json.dumps(
                {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "level": record.levelname,
                    "component": record.name,
                    "message": record.getMessage(),
                },
                ensure_ascii=True,
            )

    handler = logging.StreamHandler()
    handler.setFormatter(EventFormat())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    state = prepare_state(args.state)
    if args.command == "token":
        print(operator_token(state))
        return 0
    if args.command == "backup":
        print(json.dumps(backup(state, args.destination)))
        return 0
    if args.command == "stop":
        connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=8)
        try:
            connection.request(
                "POST", "/api/shutdown", body=b"", headers={"Authorization": "Bearer " + operator_token(state)}
            )
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"Terminal refused shutdown (HTTP {response.status})")
        finally:
            connection.close()
        print("Paper terminal is shutting down.")
        return 0
    if args.command == "activate":
        print(json.dumps(activate(state, args.artifact, args.strategy)))
        return 0
    if args.command == "deactivate":
        (state / (args.symbol + ".approval.json")).unlink(missing_ok=True)
        print("Deactivated on next start. Use kill for immediate suspension.")
        return 0
    notifier = TelegramNotifications.from_env() if args.command == "serve" else None
    engine = Engine(state, notifier=notifier, probability_mode=not getattr(args, "pinned_research", False))
    if args.command == "kill":
        engine.brokers[args.account].set_kill(args.setting == "on")
        return 0
    if args.command == "status":
        print(json.dumps(engine.view("primary"), ensure_ascii=True))
        return 0
    if args.command == "once":
        result = engine.cycle()
        print(json.dumps(result, ensure_ascii=True))
        return 0 if all(s["state"] == "OK" for s in result) else 2
    with PaperServer((args.host, args.port), engine) as server:
        stop = threading.Event()
        if engine.scanner:
            from backend.app.data.hourly_feed import HourlyFeed

            engine.scanner.feed = HourlyFeed()
        thread = threading.Thread(target=engine.loop, args=(stop, args.seconds), daemon=True)
        thread.start()
        if engine.scanner:
            threading.Thread(target=engine.protect_loop, args=(stop,), daemon=True, name="protect").start()
        if not args.no_research:
            threading.Thread(target=research_loop, args=(engine, stop), daemon=True, name="research").start()
        else:
            engine.store.job("monthly_research", int(time.time()), "DISABLED")
        logging.info("PAPER dashboard http://127.0.0.1:%d", server.server_port)

        def shutdown(*_):
            stop.set()
            raise KeyboardInterrupt()

        signal.signal(signal.SIGTERM, shutdown)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            thread.join(timeout=10)
            if engine.scanner and engine.scanner.feed:
                engine.scanner.feed.close()
            engine.notifier.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
