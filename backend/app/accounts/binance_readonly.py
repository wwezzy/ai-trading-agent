"""Binance KZ account reporting using a separately provisioned HMAC reading key."""

from decimal import Decimal
import hashlib
import hmac
import http.client
import json
import os
import re
import time
from urllib.parse import urlencode


HOST = "api.binance.com"
KEY_INFO = "/sapi/v1/account/apiRestrictions"
WALLETS = "/sapi/v1/asset/wallet/balance"
SPOT = "/api/v3/account"
PARAMS = {KEY_INFO: {}, WALLETS: {"quoteAsset": "USDT"}, SPOT: {"omitZeroBalances": "true"}}
KEY_VAR = "REAL_BINANCE_KZ_READ_KEY"
SECRET_VAR = "REAL_BINANCE_KZ_READ_SECRET"
UID_VAR = "REAL_BINANCE_KZ_UID"
WRITE_FLAGS = {
    "enableWithdrawals",
    "enableInternalTransfer",
    "enableMargin",
    "enableFutures",
    "permitsUniversalTransfer",
    "enableVanillaOptions",
    "enableSpotAndMarginTrading",
    "enablePortfolioMarginTrading",
    "enableFixApiTrade",
}
MONEY = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,24})?")


def configured():
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", os.environ.get(UID_VAR, ""))) and all(
        re.fullmatch(r"[A-Za-z0-9]{8,256}", os.environ.get(name, "")) for name in (KEY_VAR, SECRET_VAR)
    )


def _get(path, key, secret):
    query = urlencode({**PARAMS[path], "recvWindow": 5000, "timestamp": time.time_ns() // 1_000_000})
    signature = hmac.new(secret.encode("ascii"), query.encode("ascii"), hashlib.sha256).hexdigest()
    conn = http.client.HTTPSConnection(HOST, timeout=8)
    try:
        conn.request("GET", path + "?" + query + "&signature=" + signature, headers={"X-MBX-APIKEY": key})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ValueError(
                    f"Binance отклонила запрос чтения (HTTP {response.status}). Проверьте ключ, IP и время компьютера."
                )
            raw = response.read(524289)
        if len(raw) > 524288:
            raise ValueError("Превышен размер ответа Binance.")
        return json.loads(raw)
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError("Не удалось соединиться с Binance.") from exc
    finally:
        conn.close()


def _check_permissions(info):
    if not isinstance(info, dict) or info.get("enableReading") is not True:
        raise ValueError("Binance не подтвердила право чтения для ключа.")
    metadata = {"ipRestrict", "createTime", "tradingAuthorityExpirationTime"}
    if any(info.get(flag) is not False for flag in WRITE_FLAGS) or any(
        value is not False
        for flag, value in info.items()
        if flag not in metadata | {"enableReading", "enableFixReadOnly"}
    ):
        raise ValueError("Для просмотра счёта требуется отдельный ключ Binance только для чтения.")


def _money(value):
    if not isinstance(value, str) or not MONEY.fullmatch(value):
        raise ValueError("Не удалось прочитать сумму в ответе Binance.")
    return Decimal(value)


def _wallets(rows):
    if not isinstance(rows, list) or not rows or len(rows) > 200:
        raise ValueError("Не удалось прочитать оценки кошельков Binance.")
    wallets, names, total = [], set(), Decimal(0)
    for row in rows:
        name = row.get("walletName") if isinstance(row, dict) else None
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 80
            or name in names
            or type(row.get("activate")) is not bool
        ):
            raise ValueError("Некорректный список кошельков Binance.")
        names.add(name)
        value = _money(row.get("balance"))
        total += value
        wallets.append({"wallet": name, "active": row["activate"], "balance_usdt": float(value)})
    return wallets, float(total)


def fetch_balance():
    if not configured():
        raise ValueError(
            "Укажите в окружении процесса REAL_BINANCE_KZ_UID, REAL_BINANCE_KZ_READ_KEY и "
            "REAL_BINANCE_KZ_READ_SECRET из аккаунта с меткой Binance KZ."
        )
    key, secret = os.environ[KEY_VAR], os.environ[SECRET_VAR]
    _check_permissions(_get(KEY_INFO, key, secret))
    spot = _get(SPOT, key, secret)
    if (
        not isinstance(spot, dict)
        or spot.get("accountType") != "SPOT"
        or not isinstance(spot.get("balances"), list)
    ):
        raise ValueError("Не удалось прочитать спотовый счёт Binance.")
    if type(spot.get("uid")) is not int or str(spot["uid"]) != os.environ[UID_VAR]:
        raise ValueError("UID ответа Binance не совпал с указанным UID из профиля Binance KZ.")
    if any(not isinstance(row, dict) or not isinstance(row.get("asset"), str) for row in spot["balances"]):
        raise ValueError("Некорректные активы спотового счёта.")
    found = [row for row in spot["balances"] if row["asset"] == "USDT"]
    if len(found) > 1:
        raise ValueError("Binance вернула несколько остатков USDT.")
    free, locked = (_money(found[0].get(field)) for field in ("free", "locked")) if found else (0, 0)
    if free < 0 or locked < 0:
        raise ValueError("Получено отрицательное количество USDT на спотовом счёте.")
    try:
        wallets, total = _wallets(_get(WALLETS, key, secret))
        wallet_status, detail = "AVAILABLE", None
    except ValueError:
        wallets, total = [], None
        wallet_status, detail = (
            "UNAVAILABLE",
            "Binance не предоставила общую оценку кошельков в USDT. Доступны остатки спотового кошелька.",
        )
    return {
        "venue": "binance_kz",
        "source": "BINANCE_KZ_READONLY",
        "asof": int(time.time()),
        "wallets": wallets,
        "total_usdt": total,
        "wallet_status": wallet_status,
        "wallet_detail": detail,
        "spot_free_usdt": float(free),
        "spot_locked_usdt": float(locked),
    }
