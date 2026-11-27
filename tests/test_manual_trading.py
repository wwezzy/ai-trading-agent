"""Manual-ticket integration using the local fake venue. No network or trading keys."""

import sqlite3
import multiprocessing
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from threading import Barrier

import pytest

from backend.app.execution.binance_kz import DB_NAME, BinanceKZ, LiveError, read_live_status
from backend.app.execution.manual import ManualTrading, read_manual_status
from tests.test_binance_kz import Venue, broker, buy


def _compete_for_account(state, mode, preview_id):
    """Keep the winner unresolved, so its SQLite reservation remains visible to the other process."""
    venue = Venue()
    venue.unknown = True
    adapter = broker(state, venue)

    def release_together():
        (state / (mode + ".ready")).touch()
        other = "manual" if mode == "auto" else "auto"
        deadline = time.monotonic() + 10
        while not (state / (other + ".ready")).exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("competing order never reached validation")
            time.sleep(0.02)

    venue.after_test = release_together
    try:
        if mode == "manual":
            ManualTrading(adapter).confirm(preview_id)
        else:
            buy(adapter)
    except LiveError as exc:
        if "automatic position" not in str(exc) and "awaiting reconciliation" not in str(exc):
            raise
    (state / (mode + ".posts")).write_text(str(len(venue.posts)), encoding="ascii")


def test_auto_and_manual_processes_atomically_reserve_same_account(tmp_path):
    ticket = ManualTrading(broker(tmp_path, Venue())).preview("ABCUSDT", "SELL", "2")
    ctx = multiprocessing.get_context("spawn")
    children = [
        ctx.Process(target=_compete_for_account, args=(tmp_path, mode, ticket["preview_id"]))
        for mode in ("auto", "manual")
    ]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(20)
            assert child.exitcode == 0
        assert sum(int((tmp_path / (mode + ".posts")).read_text()) for mode in ("auto", "manual")) == 1
        with closing(sqlite3.connect(tmp_path / DB_NAME)) as db:
            assert (
                db.execute("""SELECT (SELECT count(*) FROM orders WHERE state='PENDING') +
                (SELECT count(*) FROM manual_tickets WHERE state='PENDING')""").fetchone()[0]
                == 1
            )
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)


def test_readonly_recovery_of_unacknowledged_exit_after_key_downgrade(monkeypatch, tmp_path):
    venue = Venue()
    adapter = broker(tmp_path, venue)
    buy(adapter)
    venue.now += 15000
    venue.unknown = True
    assert adapter.maintain()["pending_orders"][0]["side"] == "SELL"
    venue.unknown, venue.allow = False, False
    calls = []
    call = venue.call

    def record(method, path, params=None):
        calls.append((method, path))
        data = call(method, path, params)
        if path.endswith("/account"):
            data["canTrade"] = False
            for balance in data["balances"]:
                balance["locked"] = "0"
        return data

    venue.call = record
    monkeypatch.setenv("BINANCE_KZ_ACCOUNT_UID", str(venue.uid))
    monkeypatch.setattr("backend.app.execution.binance_kz.SpotTransport", lambda *unused: venue)
    recovered = BinanceKZ.from_env(tmp_path)
    assert recovered.account_snapshot()["balances"]
    status = recovered.maintain()
    assert len(status["closed_positions"]) == 1 and not status["pending_orders"]
    assert not any(method == "POST" or path.endswith("apiRestrictions") for method, path in calls)
    assert len(venue.posts) == 2
    with pytest.raises(LiveError, match="permissions"):
        ManualTrading(recovered).preview("ABCUSDT", "BUY", "5")


def test_receipt_must_match_recorded_id_quantity_price_and_quote_amount(tmp_path):
    venue = Venue()
    manual = ManualTrading(broker(tmp_path, venue))
    ticket = manual.preview("ABCUSDT", "BUY", "10.01")
    venue.unknown = True
    manual.confirm(ticket["preview_id"])
    venue.unknown = False
    order = venue.orders[ticket["client_id"]]
    fill = venue.fills[order["orderId"]][0]
    original_order, original_fill = order.copy(), fill.copy()
    order["status"] = "PARTIALLY_FILLED"
    order["executedQty"], order["cummulativeQuoteQty"] = "0.5", "5"
    partial = manual.reconcile(ticket["preview_id"])
    assert partial["state"] == "PENDING" and partial["filled_qty"] == "0.5"
    bad_cases = [
        ({"orderId": 123}, {}),
        ({"executedQty": "0.2"}, {}),
        ({"executedQty": "1.1"}, {}),
        ({"origQty": "1.1"}, {}),
        ({"price": "12"}, {}),
        ({}, {"orderId": True}),
        ({}, {"isBuyer": 1}),
        ({}, {"id": -1}),
        ({}, {"price": "10.01"}),
        ({"cummulativeQuoteQty": "22"}, {"quoteQty": "22"}),
    ]
    for changes, fills in bad_cases:
        order.update(original_order | changes)
        fill.update(original_fill | fills)
        assert manual.reconcile(ticket["preview_id"])["state"] == "PENDING"
    order.update(original_order)
    fill.update(original_fill)
    call = venue.call

    def with_quote_precision(method, path, params=None):
        data = call(method, path, params)
        if path.endswith("/exchangeInfo"):
            data["symbols"][0]["quoteAssetPrecision"] = 8
        return data

    venue.call = with_quote_precision
    order["cummulativeQuoteQty"] = fill["quoteQty"] = "9.87654321"
    fill["price"] = "9.876543213"
    assert manual.reconcile(ticket["preview_id"])["state"] == "DONE"
    assert len(venue.posts) == 1


def test_spot_sell_keeps_discount_fee_inside_authorized_base_amount(tmp_path):
    venue = Venue()
    adapter = broker(tmp_path, venue)
    manual = ManualTrading(adapter)
    venue.commission = "ABC"
    call = venue.call
    discount = {"enabledForAccount": True, "enabledForSymbol": False, "discountAsset": "ABC"}

    def with_discount(method, path, params=None):
        data = call(method, path, params)
        if path.endswith("/commission"):
            data["discount"] = discount
        return data

    venue.call = with_discount
    before_change = manual.preview("ABCUSDT", "SELL", "2")
    discount["enabledForSymbol"] = True
    with pytest.raises(LiveError, match="balance"):
        manual.confirm(before_change["preview_id"])
    ticket = manual.preview("ABCUSDT", "SELL", "2")
    assert Decimal(ticket["quantity"]) < 2
    done = manual.confirm(ticket["preview_id"])
    assert Decimal(done["filled_qty"]) + Decimal(done["fees"][0]["amount"]) <= 2

    buy(adapter)
    owned = Decimal(adapter.snapshot()["open_positions"][0]["qty"])
    status = adapter.maintain(force_exit=True)
    assert not status["pending_orders"]
    sold = Decimal(venue.posts[-1]["quantity"])
    fee = Decimal(venue.fills[len(venue.posts)][0]["commission"])
    assert sold + fee <= owned


def test_verify_uid_permissions_before_creating_account_ledger(tmp_path):
    venue = Venue()
    with pytest.raises(LiveError, match="UID"):
        BinanceKZ.connect_verified(tmp_path, venue, 11)
    venue.allow = False
    with pytest.raises(LiveError, match="permissions"):
        BinanceKZ.connect_verified(tmp_path, venue, venue.uid)
    assert not (tmp_path / DB_NAME).exists()
    venue.allow = True
    call = venue.call

    def asset_balances(method, path, params=None):
        data = call(method, path, params)
        if path.endswith("/account"):
            for balance in data["balances"]:
                balance["locked"] = "0"
        return data

    venue.call = asset_balances
    adapter, account = BinanceKZ.connect_verified(tmp_path, venue, venue.uid)
    assert account["uid"] == venue.uid and (tmp_path / DB_NAME).is_file()
    snap = adapter.account_snapshot()
    assert set(snap) == {"as_of", "balances"}
    assert snap["balances"][0] == {"asset": "USDT", "free": "80", "locked": "0"}
    venue.uid += 1
    with pytest.raises(LiveError, match="UID"):
        adapter.account_snapshot()


def test_preview_buy_fee_inclusive_confirm_and_partial_sale_outside_strategy_books(tmp_path):
    venue = Venue()
    manual = ManualTrading(broker(tmp_path, venue))
    preview = manual.preview("ABCUSDT", "BUY", "11")
    assert preview["state"] == "PREVIEW" and venue.test_count == 0 and not venue.posts
    assert preview["quantity"] == "1.09" and preview["limit_price"] == "10"
    assert Decimal(preview["notional_usdt"]) + Decimal(preview["estimated_fee_usdt"]) <= 11
    done = manual.confirm(preview["preview_id"])
    assert done["state"] == "DONE" and done["venue_status"] == "FILLED"
    assert done["fees"] == [{"asset": "USDT", "amount": "0.0109"}]
    assert manual.confirm(preview["preview_id"]) == done and len(venue.posts) == 1
    venue.portion = Decimal("0.5")
    venue.commission = "BNB"
    sell = manual.preview("ABCUSDT", "SELL", "1.1", "9.981")
    assert sell["limit_price"] == "9.99"
    done = manual.confirm(sell["preview_id"])
    assert done["state"] == "DONE" and done["venue_status"] == "EXPIRED"
    assert Decimal(done["filled_qty"]) == Decimal(".55") and done["fees"][0]["asset"] == "BNB"
    assert read_manual_status(tmp_path)["orders"][0] == done
    status = read_live_status(tmp_path)
    assert not status["closed_positions"] and not status["open_positions"] and not status["recent_orders"]


def test_concurrent_confirm_sends_one_order(tmp_path):
    venue = Venue()
    manual = ManualTrading(broker(tmp_path, venue))
    ticket = manual.preview("ABCUSDT", "BUY", "12")
    barrier = Barrier(2)
    venue.after_test = lambda: barrier.wait(timeout=4)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(manual.confirm, [ticket["preview_id"]] * 2))
    assert {r["state"] for r in results} <= {"PENDING", "DONE"}
    assert len(venue.posts) == 1 and manual.status(ticket["preview_id"])["state"] == "DONE"


def test_unknown_manual_blocks_auto_and_other_manual_until_reconciled(tmp_path):
    venue = Venue()
    adapter = broker(tmp_path, venue)
    manual = ManualTrading(adapter)
    pending = manual.preview("ABCUSDT", "BUY", "2")
    other = manual.preview("ABCUSDT", "SELL", "2")
    venue.unknown = True
    result = manual.confirm(pending["preview_id"])
    assert result["state"] == "PENDING"
    manual = ManualTrading(broker(tmp_path, venue))
    assert manual.confirm(pending["preview_id"])["state"] == "PENDING" and len(venue.posts) == 1
    with pytest.raises(LiveError, match="reconciliation"):
        manual.confirm(other["preview_id"])
    with pytest.raises(LiveError, match="reconciliation"):
        buy(adapter)
    assert manual.reconcile(pending["preview_id"])["state"] == "PENDING"
    venue.unknown, venue.hide_fills = False, True
    assert manual.reconcile(pending["preview_id"])["state"] == "PENDING"
    venue.hide_fills = False
    assert manual.reconcile(pending["preview_id"])["state"] == "DONE"
    assert len(venue.posts) == 1
    buy(adapter)
    with pytest.raises(LiveError, match="automatic position"):
        manual.confirm(other["preview_id"])
    with pytest.raises(LiveError, match="automatic position"):
        manual.preview("ABCUSDT", "SELL", "1")
    assert len(venue.posts) == 2


def test_expiry_price_funds_and_restrictions_at_confirmation(tmp_path):
    venue = Venue()
    manual = ManualTrading(broker(tmp_path, venue))
    with pytest.raises(LiveError, match="order outside"):
        manual.preview("ABCUSDT", "BUY", "0.1")
    with pytest.raises(LiveError, match="balance"):
        manual.preview("ABCUSDT", "BUY", "91")
    with pytest.raises(LiveError):
        manual.preview("ABCUSDT", "SELL", "0.1", "99")
    for value in ("NaN", "1e1000", -1, "0", True):
        with pytest.raises(LiveError):
            manual.preview("ABCUSDT", "BUY", value)
    preview = manual.preview("ABCUSDT", "BUY", "11")
    venue.ask = "10.05"
    with pytest.raises(LiveError, match="price"):
        manual.confirm(preview["preview_id"])
    venue.ask = "10"
    venue.allow = False
    with pytest.raises(LiveError, match="permissions"):
        manual.confirm(preview["preview_id"])
    venue.allow = True
    venue.test_delay = 61
    assert manual.confirm(preview["preview_id"])["state"] == "EXPIRED"
    assert not venue.posts


def test_missing_or_legacy_live_db_does_not_mutate_read_only_view(tmp_path):
    assert read_manual_status(tmp_path) == {"orders": [], "ledger_status": "EMPTY"}
    with closing(sqlite3.connect(tmp_path / DB_NAME)) as db:
        db.execute("CREATE TABLE identity (id INTEGER)")
    assert read_manual_status(tmp_path)["ledger_status"] == "EMPTY"
    with closing(sqlite3.connect(tmp_path / DB_NAME)) as db:
        assert [row[0] for row in db.execute("SELECT name FROM sqlite_master")] == ["identity"]


def test_paginated_fills_reconcile_exact_fees_and_identity(tmp_path):
    venue = Venue()
    manual = ManualTrading(broker(tmp_path, venue))
    ticket = manual.preview("ABCUSDT", "SELL", "10.01")
    venue.unknown = True
    assert manual.confirm(ticket["preview_id"])["state"] == "PENDING"
    venue.unknown = False
    original = venue.fills[1][0]
    original_px = Decimal(original["price"])
    fills = [
        original
        | {
            "id": index + 50,
            "qty": ".01",
            "quoteQty": str(original_px / 100),
            "commission": ".0001",
            "commissionAsset": "BNB" if index == 1000 else "USDT",
        }
        for index in range(1001)
    ]
    offsets = []
    call = venue.call

    def paged(method, path, params=None):
        if path.endswith("/myTrades"):
            offsets.append(params["fromId"])
            return [f for f in fills if f["id"] >= params["fromId"]][:1000]
        return call(method, path, params)

    venue.call = paged
    venue.orders[ticket["client_id"]]["side"] = "BUY"
    assert manual.reconcile(ticket["preview_id"])["state"] == "PENDING"
    assert not offsets
    venue.orders[ticket["client_id"]]["side"] = "SELL"
    result = manual.reconcile(ticket["preview_id"])
    assert offsets == [0, 1050] and result["state"] == "DONE"
    assert result["fees"] == [{"asset": "BNB", "amount": "0.0001"}, {"asset": "USDT", "amount": "0.1000"}]
    assert len(venue.posts) == 1
