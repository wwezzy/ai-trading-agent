"""Interactive owner-only entry points. Credentials stay on the operator's host."""

import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser

from backend.app.api.server import PaperServer
from backend.app.core.engine import Engine
from backend.app.execution.binance_kz import BinanceKZ, LiveError, SpotTransport, fmt, number


class TradingDesk:
    def __init__(self, adapter, verified_account, *, can_submit=True):
        from backend.app.execution.manual import ManualTrading

        self.state = adapter.state
        self.adapter = adapter
        self.can_submit = can_submit
        self.trader = ManualTrading(adapter)
        self.lock = threading.Lock()
        # Store only the fields needed for rendering, never the account identity or credentials.
        self.balance = {
            "as_of": int(time.time()),
            "balances": [
                {"asset": row["asset"], "free": fmt(number(row["free"])), "locked": fmt(number(row["locked"]))}
                for row in verified_account["balances"]
            ],
        }

    def status(self):
        from backend.app.execution.manual import read_manual_status

        return {
            **read_manual_status(self.state),
            "enabled": True,
            "can_submit": self.can_submit,
            "balance": self.balance,
        }

    def execute(self, action, payload):
        with self.lock:
            if not self.can_submit and action in ("preview", "confirm"):
                raise LiveError("Доступна только сверка ранее отправленной заявки.")
            if action == "balance":
                self.balance = self.adapter.account_snapshot()
                return self.balance
            commands = {
                "preview": self.trader.preview,
                "confirm": self.trader.confirm,
                "reconcile": self.trader.reconcile,
            }
            return commands[action](**payload)


def credentials(*, unattended=False):
    fields = (
        ("BINANCE_KZ_ACCOUNT_UID", "UID профиля Binance Kazakhstan"),
        ("BINANCE_KZ_TRADE_KEY", "API-ключ спотовой торговли"),
        ("BINANCE_KZ_TRADE_SECRET", "Секрет API-ключа"),
    )
    result = {}
    for name, label in fields:
        value = os.getenv(name)
        if not value:
            if unattended or not sys.stdin.isatty():
                raise LiveError("Откройте приватный запуск на собственном компьютере для скрытого ввода ключей.")
            value = getpass(label + ": ").strip()
        if not value:
            raise LiveError("Для соединения требуется UID и торговый ключ Binance Kazakhstan.")
        result[name] = value
    return result


def funding_config(state, *, interactive, edit=False):
    path = state / "owner-funding.json"
    settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(settings, dict):
        raise ValueError("Проверьте файл бюджета владельца.")
    fields = (
        ("funding_kzt", "Сумма пополнения в тенге по квитанции"),
        ("daily_ceiling_kzt", "Предельный убыток за сутки в тенге"),
        ("funded_usdt", "Сколько USDT вы получили за эту сумму после комиссии"),
    )
    for key, label in fields:
        v = settings.get(key)
        if interactive and (edit or not v):
            entered = input(f"{label}" + (f" [{v}]" if v else "") + ": ").strip()
            v = entered.replace(",", ".") if entered else v
        if not isinstance(v, str) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,12})?", v):
            raise ValueError("Для запуска заполните бюджет и квитанцию через команду configure.")
        settings[key] = fmt(number(v, positive=True))
    if number(settings["daily_ceiling_kzt"]) > number(settings["funding_kzt"]):
        raise ValueError("Дневной предел превышает сумму выделенного капитала.")
    policy = settings.get("entry_policy")
    if interactive and (edit or not policy):
        policy = (
            input(
                "Режим входа signal (сразу) или qualified (после проверки)"
                + (f" [{policy}]" if policy else "")
                + ": "
            ).strip()
            or policy
        )
    if policy not in ("signal", "qualified"):
        raise ValueError("Укажите режим входа signal или qualified.")
    return {**{k: settings[k] for k, _ in fields}, "entry_policy": policy}


def save_config(state, config):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=state, delete=False, encoding="utf-8") as temp:
        json.dump(config, temp, ensure_ascii=False)
        temp.write("\n")
        name = Path(temp.name)
    try:
        name.replace(state / "owner-funding.json")
    finally:
        name.unlink(missing_ok=True)


def start_scanner(state):
    from scripts.start_terminal import PORT, is_running

    if is_running(PORT):
        return
    # The public-data child receives no exchange credentials or inherited operator tokens.
    keep = (
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "TMP",
        "TEMP",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LOCALAPPDATA",
    )
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env["PAPER_STATE_DIR"] = str(state.resolve())
    root = Path(__file__).resolve().parents[2]
    child = subprocess.Popen(
        [sys.executable, str(root / "scripts" / "start_terminal.py"), "--no-browser"],
        cwd=root,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if is_running(PORT):
            return
        if child.poll() is not None:
            break
        time.sleep(0.25)
    raise OSError("Сканер не запущен. Проверьте Start-Terminal.cmd и доступность порта 8765.")


def configure_or_run(args):
    from backend.app.execution import live_runner

    interactive = not getattr(args, "unattended", False) and sys.stdin.isatty()
    config = funding_config(args.state, interactive=interactive, edit=args.mode == "configure")
    ceiling = number(config["funded_usdt"]) * number(config["daily_ceiling_kzt"]) / number(config["funding_kzt"])
    print(
        f"Капитал {config['funding_kzt']} ₸ = {config['funded_usdt']} USDT по квитанции. "
        f"Дневной потолок {config['daily_ceiling_kzt']} ₸ = {ceiling:.8f} USDT. Режим: {config['entry_policy']}."
    )
    if args.mode == "configure":
        save_config(args.state, config)
        return 0
    if not args.unattended and (
        not interactive or input("Для запуска реальной автоторговли введите LIVE: ").strip() != "LIVE"
    ):
        print("Запуск отменён.")
        return 1
    auth = credentials(unattended=args.unattended)
    if interactive:
        save_config(args.state, config)
    if args.start_scanner:
        start_scanner(args.state)

    def adapter_factory(state):
        transport = SpotTransport(auth["BINANCE_KZ_TRADE_KEY"], auth["BINANCE_KZ_TRADE_SECRET"])
        return BinanceKZ.connect_verified(state, transport, auth["BINANCE_KZ_ACCOUNT_UID"], for_trade=False)[0]

    return live_runner.main(
        [
            "--state",
            str(args.state),
            "run",
            "--funded-usdt",
            config["funded_usdt"],
            "--funding-kzt",
            config["funding_kzt"],
            "--daily-ceiling-kzt",
            config["daily_ceiling_kzt"],
            "--start-on-signal" if config["entry_policy"] == "signal" else "--wait-for-qualification",
        ],
        adapter_factory=adapter_factory,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(os.getenv("PAPER_STATE_DIR", "var")))
    sub = parser.add_subparsers(dest="mode", required=True)
    desk = sub.add_parser("desk", help="open the authenticated, loopback-only manual trading desk")
    desk.add_argument("--port", type=int, default=8766)
    desk.add_argument("--no-browser", action="store_true")
    sub.add_parser("configure", help="save the local receipt and entry policy without connecting to the exchange")
    auto = sub.add_parser("auto", help="run the private automated Spot allocation")
    auto.add_argument(
        "--unattended", action="store_true", help="use preconfigured receipt and service credentials"
    )
    auto.add_argument("--start-scanner", action="store_true", help="start or reuse the local public-data scanner")
    args = parser.parse_args()
    if args.mode != "desk":
        return configure_or_run(args)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be in 1..65535")
    auth = credentials()
    from backend.app.execution.manual import read_manual_status

    transport = SpotTransport(auth["BINANCE_KZ_TRADE_KEY"], auth["BINANCE_KZ_TRADE_SECRET"])
    can_submit = True
    try:
        adapter, account = BinanceKZ.connect_verified(args.state, transport, auth["BINANCE_KZ_ACCOUNT_UID"])
    except LiveError:
        if not any(o["state"] == "PENDING" for o in read_manual_status(args.state)["orders"]):
            raise
        adapter, account = BinanceKZ.connect_verified(
            args.state, transport, auth["BINANCE_KZ_ACCOUNT_UID"], for_trade=False
        )
        can_submit = False
    engine = Engine(args.state)
    try:
        with PaperServer(
            ("127.0.0.1", args.port), engine, owner=TradingDesk(adapter, account, can_submit=can_submit)
        ) as server:
            url = f"http://127.0.0.1:{server.server_port}/#real"
            print(f"Личный кабинет: {url}\nТокен этого сеанса: {server.token}", flush=True)
            if not args.no_browser:
                webbrowser.open_new_tab(url)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.notifier.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (LiveError, OSError, ValueError, sqlite3.Error) as exc:
        print("Личный кабинет не запущен:", exc, file=sys.stderr)
        raise SystemExit(2)
