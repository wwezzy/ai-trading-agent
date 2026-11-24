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

    def observations(self):
        with closing(self.connect()) as db:
            return {key: json.loads(value) for key, value in db.execute("SELECT symbol,payload FROM observations")}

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
