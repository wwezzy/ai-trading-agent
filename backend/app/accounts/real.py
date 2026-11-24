"""Local statement and balance reporting for Binance Kazakhstan."""

import argparse
import csv
from getpass import getpass
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


from . import binance_readonly

VENUES = ("binance_kz",)
MAX_CSV = 480 * 1024
COLUMNS = ["timestamp", "kind", "amount_usdt", "reference"]
NATIVE_COLUMNS = ["User_ID", "UTC_Time", "Account", "Operation", "Coin", "Change", "Remark"]
KINDS = {"OPENING_EQUITY", "CLOSING_EQUITY", "DEPOSIT", "WITHDRAWAL"}
AMOUNT = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,12})?")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)")
REFERENCE = re.compile(r"[a-zA-Z0-9_.:/-]{1,96}")


def _parse_statement(stream, venue, complete, now):
    try:
        seen, rows = set(), []
        for line, row in enumerate(stream, start=2):
            if len(rows) >= 6000 or len(row) != 4:
                raise ValueError(f"Недопустимое число строк или полей, строка {line}.")
            stamp, kind, value, ref = (field.strip() for field in row)
            if not TIMESTAMP.fullmatch(stamp) or kind not in KINDS or not AMOUNT.fullmatch(value):
                raise ValueError(f"Проверьте UTC-время, вид записи и сумму, строка {line}.")
            try:
                instant = datetime.fromisoformat(stamp)
                ts = int(instant.timestamp())
            except (ValueError, OSError, OverflowError) as exc:
                raise ValueError(f"Некорректное время, строка {line}.") from exc
            if instant.utcoffset() != timedelta(0) or not 0 <= ts <= now:
                raise ValueError(f"Время записи вне допустимого периода, строка {line}.")
            if not REFERENCE.fullmatch(ref) or ref in seen:
                raise ValueError(f"Укажите уникальный идентификатор, строка {line}.")
            seen.add(ref)
            amount = Decimal(value)
            if kind in {"DEPOSIT", "WITHDRAWAL"} and amount <= 0:
                raise ValueError(f"Сумма внешнего перевода должна быть положительной, строка {line}.")
            rows.append((ts, kind, amount))
    except csv.Error as exc:
        raise ValueError("Повреждён CSV-файл.") from exc
    opens = [(t, v) for t, k, v in rows if k == "OPENING_EQUITY"]
    closes = [(t, v) for t, k, v in rows if k == "CLOSING_EQUITY"]
    if len(opens) != 1 or len(closes) != 1 or opens[0][0] >= closes[0][0]:
        raise ValueError("Укажите одну начальную и одну более позднюю конечную оценку всего счёта.")
    (start, opening), (end, closing_balance) = opens[0], closes[0]
    flows = [(t, k, v) for t, k, v in rows if k in {"DEPOSIT", "WITHDRAWAL"}]
    if any(not start < ts <= end for ts, _, _ in flows):
        raise ValueError(
            "Внешние переводы должны попадать в интервал после начала и по конец периода включительно."
        )
    with localcontext() as ctx:
        ctx.prec = 50
        deposits = sum((v for _, k, v in flows if k == "DEPOSIT"), Decimal(0))
        withdrawals = sum((v for _, k, v in flows if k == "WITHDRAWAL"), Decimal(0))
        flow = deposits - withdrawals
        pnl = closing_balance - opening - flow if complete else None
    return {
        "mode": "REAL_ACCOUNT",
        "status": "STATEMENT_IMPORTED",
        "source": "USER_STATEMENT",
        "venue": venue,
        "asof": end,
        "period_start": start,
        "period_end": end,
        "imported_at": now,
        "equity_usdt": float(closing_balance),
        "opening_equity_usdt": float(opening),
        "deposits_usdt": float(deposits),
        "withdrawals_usdt": float(withdrawals),
        "net_external_flow_usdt": float(flow),
        "pnl_usdt": float(pnl) if pnl is not None else None,
        "flows_complete": complete,
        "flow_count": len(flows),
    }


def _native_history(stream, now):
    records, owners, assets = [], set(), set()
    for line, row in enumerate(stream, start=2):
        if len(row) != len(NATIVE_COLUMNS) or len(records) >= 6000:
            raise ValueError(f"Недопустимое число строк или полей, строка {line}.")
        owner, stamp, wallet, operation, asset, amount, _ = (field.strip() for field in row)
        owners.add(owner)
        if len(owners) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", owner):
            raise ValueError("Требуется история одного счёта Binance.")
        try:
            timestamp = int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        except (ValueError, OSError, OverflowError) as exc:
            raise ValueError(f"Некорректное UTC-время, строка {line}.") from exc
        if not 0 <= timestamp <= now or not binance_readonly.MONEY.fullmatch(amount):
            raise ValueError(f"Проверьте UTC-время и изменение остатка, строка {line}.")
        if (
            not asset.isalnum()
            or len(asset) > 40
            or any(not x.isprintable() or not 1 <= len(x) <= 160 for x in (wallet, operation))
        ):
            raise ValueError(f"Некорректная монета, кошелёк или операция, строка {line}.")
        assets.add(asset)
        records.append(dict(timestamp=timestamp, account=wallet, operation=operation, asset=asset, change=amount))
    if not records:
        raise ValueError("В истории Binance нет записей.")
    records.sort(key=lambda row: row["timestamp"], reverse=True)
    return dict(
        source="BINANCE_TRANSACTION_CSV",
        venue="binance_kz",
        rows=len(records),
        first_ts=records[-1]["timestamp"],
        last_ts=records[0]["timestamp"],
        assets=sorted(assets),
        recent=records[:15],
        imported_at=now,
    ), owners.pop()


def _bind_local_profile(db, uid):
    """Bind this local store to one profile without retaining its UID or exporting it."""
    row = db.execute("SELECT salt,tag FROM account_identity WHERE id=1").fetchone()
    salt = row[0] if row else os.urandom(32)
    tag = hashlib.sha256(salt + uid.encode("ascii")).digest()
    if row and row[1] != tag:
        raise ValueError(
            "Это хранилище связано с другим UID. Для другого профиля укажите отдельный каталог --state."
        )
    if not row:
        db.execute("INSERT INTO account_identity VALUES(1,?,?)", (salt, tag))


class RealAccount:
    def __init__(self, state):
        self.path = Path(state) / "real-account.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS real_statements(
                    id INTEGER PRIMARY KEY, venue TEXT NOT NULL, period_end INTEGER NOT NULL,
                    checksum TEXT NOT NULL, complete INTEGER NOT NULL, payload TEXT NOT NULL,
                    UNIQUE(venue,checksum,complete));
                CREATE INDEX IF NOT EXISTS real_period ON real_statements(period_end DESC,id DESC);
                CREATE TABLE IF NOT EXISTS readonly_balance(
                    venue TEXT PRIMARY KEY, asof INTEGER NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS transaction_history(
                    id INTEGER PRIMARY KEY, checksum TEXT UNIQUE NOT NULL, last_ts INTEGER NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS account_identity(
                    id INTEGER PRIMARY KEY CHECK (id=1), salt BLOB NOT NULL, tag BLOB NOT NULL);
            """)

    def import_statement(self, csv_text, *, venue="binance_kz", flows_complete=False):
        if venue not in VENUES or type(flows_complete) is not bool:
            raise ValueError("Укажите Binance Kazakhstan и статус полноты денежных потоков.")
        if not isinstance(csv_text, str) or len(csv_text) > MAX_CSV or len(csv_text.encode("utf-8")) > MAX_CSV:
            raise ValueError("Превышен размер выписки.")
        stream = csv.reader(io.StringIO(csv_text.removeprefix("\ufeff"), newline=""), strict=True)
        now = int(time.time())
        digest = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
        try:
            header = next(stream, None)
            if header == NATIVE_COLUMNS:
                report, uid = _native_history(stream, now)
                if os.environ.get(binance_readonly.UID_VAR, uid) != uid:
                    raise ValueError("UID истории отличается от настроенного UID профиля Binance Kazakhstan.")
            elif header == COLUMNS:
                report = _parse_statement(stream, venue, flows_complete, now)
            else:
                raise ValueError(
                    "Нужен CSV истории транзакций Binance или выписка timestamp,kind,amount_usdt,reference."
                )
        except csv.Error as exc:
            raise ValueError("Повреждён CSV-файл.") from exc
        report["sha256"] = digest
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if header == NATIVE_COLUMNS:
                _bind_local_profile(db, uid)
                db.execute(
                    "INSERT OR IGNORE INTO transaction_history(checksum,last_ts,payload) VALUES(?,?,?)",
                    (digest, report["last_ts"], json.dumps(report)),
                )
            else:
                # Re-importing a previously seen version may withdraw the owner's completeness attestation.
                # An exact retry leaves the timestamp and row untouched.
                latest = db.execute(
                    "SELECT checksum,complete FROM real_statements WHERE venue=? AND period_end=? "
                    "ORDER BY id DESC LIMIT 1",
                    (venue, report["period_end"]),
                ).fetchone()
                if latest and latest != (digest, int(flows_complete)):
                    db.execute(
                        "DELETE FROM real_statements WHERE venue=? AND checksum=? AND complete=?",
                        (venue, digest, int(flows_complete)),
                    )
                db.execute(
                    "INSERT OR IGNORE INTO real_statements(venue,period_end,checksum,complete,payload) VALUES(?,?,?,?,?)",
                    (venue, report["period_end"], digest, int(flows_complete), json.dumps(report)),
                )
        return self.snapshot()

    def snapshot(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("BEGIN")
            statement = db.execute(
                "SELECT payload FROM real_statements WHERE venue='binance_kz' ORDER BY period_end DESC,id DESC LIMIT 1"
            ).fetchone()
            balance = db.execute("SELECT payload FROM readonly_balance WHERE venue='binance_kz'").fetchone()
            history = db.execute(
                "SELECT payload FROM transaction_history ORDER BY last_ts DESC,id DESC LIMIT 1"
            ).fetchone()
        report = (
            json.loads(statement[0])
            if statement
            else dict(
                mode="REAL_ACCOUNT",
                status="NO_STATEMENT",
                source=None,
                venue="binance_kz",
                asof=None,
                equity_usdt=None,
                opening_equity_usdt=None,
                deposits_usdt=None,
                withdrawals_usdt=None,
                net_external_flow_usdt=None,
                pnl_usdt=None,
                period_start=None,
                period_end=None,
                flows_complete=False,
                flow_count=None,
                imported_at=None,
                sha256=None,
            )
        )
        report["binance_readonly"] = dict(
            venue="binance_kz",
            configured=binance_readonly.configured(),
            balance=json.loads(balance[0]) if balance else None,
        )
        report["transaction_history"] = json.loads(history[0]) if history else None
        return report

    def refresh_binance(self):
        balance = binance_readonly.fetch_balance()
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _bind_local_profile(db, os.environ[binance_readonly.UID_VAR])
            db.execute(
                """INSERT INTO readonly_balance VALUES('binance_kz',?,?)
                       ON CONFLICT(venue) DO UPDATE SET asof=excluded.asof,payload=excluded.payload
                       WHERE excluded.asof>=readonly_balance.asof""",
                (balance["asof"], json.dumps(balance, allow_nan=False)),
            )
        return self.snapshot()


def watch_account(account):
    if not sys.stdin.isatty():
        raise ValueError("Для безопасного ввода ключа откройте интерактивное окно терминала.")
    names = (binance_readonly.UID_VAR, binance_readonly.KEY_VAR, binance_readonly.SECRET_VAR)
    previous = {name: os.environ.get(name) for name in names}
    try:
        print("Войдите в профиль с меткой Binance Kazakhstan. Введите UID и отдельный HMAC-ключ с правом чтения.")
        for name, label in zip(names, ("UID этого профиля", "API Key (только чтение)", "Secret Key"), strict=True):
            os.environ[name] = getpass(label + " > ").strip()
        account.refresh_binance()
        print(
            "Баланс получен. Пока это окно открыто, обновление выполняется раз в минуту. Ctrl+C завершает сеанс."
        )
        while True:
            time.sleep(60)
            try:
                account.refresh_binance()
            except (ValueError, OSError, sqlite3.Error) as exc:
                print("Обновление пропущено.", str(exc))
    except KeyboardInterrupt:
        print("Сеанс наблюдения завершён.")
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def main():
    parser = argparse.ArgumentParser(description="Локальный учёт реального счёта")
    parser.add_argument("--state", type=Path, default=Path("var"))
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("status")
    cmd.add_parser("watch", help="ввести ключ локально и обновлять баланс каждую минуту")
    cmd.add_parser("refresh-binance-kz", help="получить остаток ключом только для чтения")
    statement = cmd.add_parser("import-csv")
    statement.add_argument("file", type=Path)
    statement.add_argument("--venue", choices=VENUES, default="binance_kz")
    statement.add_argument("--complete-flows", action="store_true")
    args = parser.parse_args()
    try:
        account = RealAccount(args.state)
        if args.command == "watch":
            watch_account(account)
            return
        if args.command == "import-csv":
            with args.file.open("rb") as file:
                raw = file.read(MAX_CSV + 1)
            if len(raw) > MAX_CSV:
                raise ValueError("Превышен размер выписки.")
            result = account.import_statement(
                raw.decode("utf-8"), venue=args.venue, flows_complete=args.complete_flows
            )
        elif args.command == "refresh-binance-kz":
            result = account.refresh_binance()
        else:
            result = account.snapshot()
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    main()
