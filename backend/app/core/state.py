"""Atomic observations for the operator UI. Portfolio accounting lives in the broker."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path


class State:
    def __init__(self, path: Path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS observations(
                    symbol TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runtime_events(
                    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL,
                    symbol TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(
                    name TEXT PRIMARY KEY, ts INTEGER NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS spot_scan(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS probability_hours(
                    strategy TEXT NOT NULL, model TEXT NOT NULL, hour INTEGER NOT NULL,
                    first_ts INTEGER NOT NULL, last_ts INTEGER NOT NULL, PRIMARY KEY(strategy, model, hour));
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, ts, symbol, kind, detail, payload):
        encoded = json.dumps(payload, allow_nan=False, ensure_ascii=False)
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO observations VALUES(?,?) ON CONFLICT(symbol) DO UPDATE SET payload=excluded.payload",
                (symbol, encoded),
            )
            db.execute(
                "INSERT INTO runtime_events(ts,symbol,kind,detail) VALUES(?,?,?,?)", (ts, symbol, kind, detail)
            )
            db.execute("DELETE FROM runtime_events WHERE id <= (SELECT MAX(id)-20000 FROM runtime_events)")

    def observations(self, symbols=None):
        with closing(self.connect()) as db:
            if symbols is None:
                rows = db.execute("SELECT symbol,payload FROM observations")
            else:
                names = tuple(symbols)
                where = ",".join("?" for _ in names)
                rows = db.execute(f"SELECT symbol,payload FROM observations WHERE symbol IN ({where})", names)
            return {key: json.loads(value) for key, value in rows}

    def set_scan(self, scan):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO spot_scan VALUES(1,?)", (json.dumps(scan, allow_nan=False),))
            if scan.get("state") == "OK" and scan.get("evaluated_batch", 0) > 0:
                ts = scan["ts"]
                db.execute(
                    """INSERT INTO probability_hours VALUES(?,?,?,?,?)
                    ON CONFLICT(strategy,model,hour) DO UPDATE SET last_ts=MAX(last_ts,excluded.last_ts)""",
                    (scan["strategy"], scan["model"], ts // 3600, ts, ts),
                )

    def scan(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT payload FROM spot_scan WHERE id=1").fetchone()
            return json.loads(row[0]) if row else {}

    def events(self):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM runtime_events ORDER BY id DESC LIMIT 100")]

    def job(self, name, ts, state):
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET ts=excluded.ts,state=excluded.state",
                (name, ts, state),
            )

    def jobs(self):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM jobs ORDER BY name")]
