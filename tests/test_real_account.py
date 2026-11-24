"""Synthetic account statements and mock responses. No credentials or real balances."""

from contextlib import closing
import hashlib
import hmac
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from backend.app.accounts import binance_readonly
from backend.app.accounts.real import RealAccount, watch_account


def test_interactive_watcher_refreshes_without_persisting_credentials(monkeypatch):
    from backend.app.accounts import real

    names = [binance_readonly.UID_VAR, binance_readonly.KEY_VAR, binance_readonly.SECRET_VAR]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(real.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(real, "getpass", MagicMock(side_effect=["123456", "testKeyOnly", "testSecretOnly"]))
    monkeypatch.setattr(real.time, "sleep", MagicMock(side_effect=[None, KeyboardInterrupt()]))
    account = MagicMock()
    watch_account(account)
    assert account.refresh_binance.call_count == 2
    assert all(name not in real.os.environ for name in names)


STATEMENT = """timestamp,kind,amount_usdt,reference
2026-01-01T00:00:00Z,OPENING_EQUITY,10.11,opening
2026-01-02T04:00:00Z,DEPOSIT,100.01,deposit-1
2026-01-02T06:00:00Z,WITHDRAWAL,3.07,withdrawal-1
2026-01-03T00:00:00Z,CLOSING_EQUITY,108.09,closing
"""


def test_empty_has_unknown_equity_and_import_separates_cash_movements(tmp_path):
    account = RealAccount(tmp_path)
    assert account.snapshot()["equity_usdt"] is None
    incomplete = account.import_statement(STATEMENT, venue="binance_kz", flows_complete=False)
    assert incomplete["pnl_usdt"] is None
    assert incomplete["net_external_flow_usdt"] == 96.94
    out = account.import_statement(STATEMENT, venue="binance_kz", flows_complete=True)
    assert out["pnl_usdt"] == 1.04
    assert out["equity_usdt"] == 108.09
    assert out["source"] == "USER_STATEMENT" and out["binance_readonly"]["balance"] is None
    account.import_statement(STATEMENT, venue="binance_kz", flows_complete=True)
    with closing(sqlite3.connect(account.path)) as db:
        assert db.execute("select count(*) from real_statements").fetchone()[0] == 2
    assert RealAccount(tmp_path).snapshot() == out
    assert account.import_statement(STATEMENT, flows_complete=False)["pnl_usdt"] is None


@pytest.mark.parametrize(
    "old,new",
    [
        ("deposit-1", "opening"),
        ("100.01", "NaN"),
        ("-01-02T04:00:00Z", "-01-01T00:00:00Z"),
        ("2026-01-03T00:00:00Z", "2090-01-03T00:00:00Z"),
        ("Z,DEPOSIT", "+01:00,DEPOSIT"),
        ("CLOSING_EQUITY", "DEPOSIT"),
    ],
)
def test_invalid_statement_fails_atomically(tmp_path, old, new):
    account = RealAccount(tmp_path)
    account.import_statement(STATEMENT, flows_complete=True)
    saved = account.snapshot()
    with pytest.raises(ValueError):
        account.import_statement(STATEMENT.replace(old, new), flows_complete=True)
    assert account.snapshot() == saved


def test_binance_rejects_writing_keys_then_fetches_quote_valuation_and_spot(tmp_path, monkeypatch):
    monkeypatch.setenv(binance_readonly.UID_VAR, "1234")
    monkeypatch.setenv(binance_readonly.KEY_VAR, "testonlykey")
    monkeypatch.setenv(binance_readonly.SECRET_VAR, "testonlysecret")
    account = RealAccount(tmp_path)
    flags = {key: False for key in binance_readonly.WRITE_FLAGS}
    flags["enableReading"] = True
    for rejected in [
        {},
        {"enableReading": False},
        dict(flags, enableWithdrawals=True),
        dict(flags, enableFutureNewPermission=True),
        dict(flags, allowFiatWithdrawals=True),
        dict(flags, permitsUniversalTransfer=True),
        dict(flags, enableInternalTransfer=True),
        dict(flags, enableMargin=0),
    ]:
        with patch.object(binance_readonly, "_get", return_value=rejected) as get, pytest.raises(ValueError):
            account.refresh_binance()
        assert get.call_count == 1
    with patch.object(
        binance_readonly,
        "_get",
        side_effect=[
            flags,
            {"uid": 1234, "accountType": "SPOT", "balances": [{"asset": "USDT", "free": "99.8", "locked": "0"}]},
            [
                {"walletName": "Spot", "balance": "1234.56", "activate": True},
                {"walletName": "Funding", "balance": "0.03", "activate": True},
            ],
        ],
    ) as get:
        out = account.refresh_binance()
    assert [call.args[0] for call in get.call_args_list] == [
        binance_readonly.KEY_INFO,
        binance_readonly.SPOT,
        binance_readonly.WALLETS,
    ]
    assert out["binance_readonly"]["configured"] is True
    balance = out["binance_readonly"]["balance"]
    assert balance["total_usdt"] == 1234.59
    assert balance["spot_free_usdt"] == 99.8
    assert balance["spot_locked_usdt"] == 0
    assert balance["wallets"][1] == {"wallet": "Funding", "balance_usdt": 0.03, "active": True}
    assert out["pnl_usdt"] is None and out["equity_usdt"] is None
    assert "testonlysecret" not in str(out)


def test_uid_mismatch_blocks_wallet_and_partial_wallet_does_not_invent_totals(tmp_path, monkeypatch):
    monkeypatch.setenv(binance_readonly.UID_VAR, "1234")
    monkeypatch.setenv(binance_readonly.KEY_VAR, "testonlykey")
    monkeypatch.setenv(binance_readonly.SECRET_VAR, "testonlysecret")
    account = RealAccount(tmp_path)
    flags = dict.fromkeys(binance_readonly.WRITE_FLAGS, False)
    flags["enableReading"] = True
    spot = {"uid": 777, "accountType": "SPOT", "canWithdraw": True, "canTrade": True, "balances": []}
    with (
        patch.object(binance_readonly, "_get", side_effect=[flags, spot]) as get,
        pytest.raises(ValueError, match="UID"),
    ):
        account.refresh_binance()
    assert get.call_count == 2
    assert account.snapshot()["binance_readonly"]["balance"] is None
    spot["uid"] = 1234
    for unavailable in [
        ValueError("partial"),
        {},
        [],
        [{"walletName": "Spot", "balance": "unknown", "activate": True}],
    ]:
        with patch.object(binance_readonly, "_get", side_effect=[flags, spot, unavailable]):
            balance = account.refresh_binance()["binance_readonly"]["balance"]
        assert balance["spot_free_usdt"] == 0 and balance["total_usdt"] is None
        assert balance["wallet_status"] == "UNAVAILABLE"
    monkeypatch.delenv(binance_readonly.UID_VAR)
    with pytest.raises(ValueError, match="UID"):
        account.import_statement(NATIVE)


def test_fixed_host_one_signed_get_and_no_redirects():
    conn = MagicMock()
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = 302
    with (
        patch.object(binance_readonly.http.client, "HTTPSConnection", return_value=conn) as factory,
        patch.object(binance_readonly.time, "time_ns", return_value=123456789000000),
        pytest.raises(ValueError),
    ):
        binance_readonly._get(binance_readonly.KEY_INFO, "key", "secret")
    factory.assert_called_once_with("api.binance.com", timeout=8)
    message = "recvWindow=5000&timestamp=123456789"
    signature = hmac.new(b"secret", message.encode(), hashlib.sha256).hexdigest()
    conn.request.assert_called_once_with(
        "GET",
        "/sapi/v1/account/apiRestrictions?" + message + "&signature=" + signature,
        headers={"X-MBX-APIKEY": "key"},
    )


def test_binance_refuses_to_use_other_project_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv(binance_readonly.KEY_VAR, raising=False)
    monkeypatch.delenv(binance_readonly.SECRET_VAR, raising=False)
    monkeypatch.setenv("BINANCE_API_KEY", "unrelated_key")
    with patch.object(binance_readonly, "_get") as get, pytest.raises(ValueError):
        RealAccount(tmp_path).refresh_binance()
    get.assert_not_called()


NATIVE = """User_ID,UTC_Time,Account,Operation,Coin,Change,Remark
9876543210,2026-01-01 01:02:03,Spot,Deposit,USDT,12.32000000,sensitive memo
9876543210,2026-01-02 01:02:03,Spot,Transaction Fee,BNB,-0.0001,another sensitive memo
"""


def test_native_history_preview_and_profit_not_inferred(tmp_path):
    account = RealAccount(tmp_path)
    snapshot = account.import_statement("\ufeff" + NATIVE, flows_complete=True)
    assert snapshot["equity_usdt"] is None and snapshot["pnl_usdt"] is None
    history = snapshot["transaction_history"]
    assert history["rows"] == 2 and history["assets"] == ["BNB", "USDT"]
    assert history["recent"][0]["change"] == "-0.0001" and history["recent"][0]["asset"] == "BNB"
    assert history["recent"][0]["timestamp"] == history["last_ts"] > history["first_ts"]
    assert "9876543210" not in str(history) and "sensitive" not in str(history)
    assert account.import_statement("\ufeff" + NATIVE) == snapshot
    assert account.import_statement(STATEMENT, flows_complete=True)["transaction_history"] == history
    for broken in (NATIVE.replace("9876543210", "11", 1), NATIVE.replace("BNB,-0.0001", "BNB,NaN")):
        with pytest.raises(ValueError):
            account.import_statement(broken)
        assert account.snapshot()["transaction_history"] == history


def test_rejects_other_venue(tmp_path):
    with pytest.raises(ValueError):
        RealAccount(tmp_path).import_statement(STATEMENT, venue="different")
