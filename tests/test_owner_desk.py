import http.client
import json
from contextlib import closing, contextmanager
from threading import Thread
from types import SimpleNamespace

import pytest

from backend.app.api.server import PaperServer
from backend.app.core.engine import Engine
from backend.app.execution.binance_kz import BinanceKZ
from backend.app.owner import TradingDesk
from backend.app import owner
from backend.app.security.control import operator_token
from tests.test_binance_kz import Venue


@contextmanager
def serve(engine, desk=None):
    with PaperServer(("127.0.0.1", 0), engine, owner=desk) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)


def request(server, path, *, token=None, payload=None, origin=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin:
        headers["Origin"] = origin
    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
        conn.request(
            "GET" if payload is None else "POST",
            path,
            headers=headers,
            body=None if payload is None else json.dumps(payload),
        )
        res = conn.getresponse()
        data = res.read()
        return res.status, json.loads(data) if res.getheader("Content-Type").startswith(
            "application/json"
        ) else data


def test_real_order_isolated_from_ordinary_paper_session(tmp_path):
    engine = Engine(tmp_path)
    venue = Venue()
    adapter, account = BinanceKZ.connect_verified(tmp_path, venue, venue.uid)
    for row in account["balances"]:
        row["locked"] = "0"
    desk = TradingDesk(adapter, account)
    paper_token = operator_token(tmp_path)
    order = {"symbol": "ABCUSDT", "amount": "10", "side": "BUY"}
    with serve(engine) as ordinary, serve(engine, desk) as private:
        assert private.token != paper_token
        assert b"private-owner" in request(private, "/")[1]
        assert b"private-owner" not in request(ordinary, "/")[1]
        assert request(ordinary, "/api/manual/preview", token=paper_token, payload=order)[0] == 403
        assert request(private, "/api/manual/status")[0] == 401
        assert request(private, "/api/manual/status", token=paper_token)[0] == 401
        assert (
            request(
                private, "/api/manual/preview", token=private.token, payload=order, origin="https://other.invalid"
            )[0]
            == 403
        )
        assert request(private, "/api/manual/confirm", token=private.token, payload=order)[0] == 400
        status, view = request(private, "/api/real-account", token=private.token)
        assert status == 200 and view["manual"]["balance"]["balances"] and view["manual"]["enabled"]
        assert "uid" not in view["manual"]["balance"] and not view["auto_session"]["running"]
        status, preview = request(private, "/api/manual/preview", token=private.token, payload=order)
        assert status == 200 and preview["state"] == "PREVIEW" and not venue.posts
        payload = {"preview_id": preview["preview_id"]}
        for _ in range(2):
            status, ticket = request(private, "/api/manual/confirm", token=private.token, payload=payload)
            assert status == 200 and ticket["state"] == "DONE"
        assert len(venue.posts) == 1
        assert request(private, "/api/manual/status", token=private.token)[1]["orders"][0]["state"] == "DONE"


def test_owner_rejects_external_bind(tmp_path):
    with pytest.raises(ValueError, match="loopback"):
        PaperServer(("0.0.0.0", 0), Engine(tmp_path), owner=object())


def test_private_runner_uses_exact_receipt_and_passes_no_secrets_in_argv(tmp_path, monkeypatch):
    from backend.app.execution import live_runner

    config = {
        "funding_kzt": "12000",
        "daily_ceiling_kzt": "2400",
        "funded_usdt": "22.12",
        "entry_policy": "signal",
    }
    owner.save_config(tmp_path, config)
    called = []
    monkeypatch.setattr(owner, "credentials", lambda **_: {"only": "mock-credential"})

    def run(argv, *, adapter_factory):
        called.append(argv)
        assert callable(adapter_factory)
        return 0

    monkeypatch.setattr(live_runner, "main", run)
    args = SimpleNamespace(mode="auto", state=tmp_path, unattended=True, start_scanner=False)
    assert owner.configure_or_run(args) == 0
    assert called == [
        [
            "--state",
            str(tmp_path),
            "run",
            "--funded-usdt",
            "22.12",
            "--funding-kzt",
            "12000",
            "--daily-ceiling-kzt",
            "2400",
            "--start-on-signal",
        ]
    ]
    assert json.loads((tmp_path / "owner-funding.json").read_text()) == config


def test_missing_receipt_stops_before_credentials_or_network(tmp_path, monkeypatch):
    monkeypatch.setattr(owner, "credentials", lambda **_: pytest.fail("credentials requested before receipt"))
    owner.save_config(tmp_path, {"funding_kzt": "12000", "daily_ceiling_kzt": "2400", "entry_policy": "signal"})
    args = SimpleNamespace(mode="auto", state=tmp_path, unattended=True, start_scanner=False)
    with pytest.raises(ValueError, match="квитанцию"):
        owner.configure_or_run(args)


def test_reconcile_only_desk_rejects_new_orders(tmp_path):
    from backend.app.execution.binance_kz import LiveError

    venue = Venue()
    adapter, account = BinanceKZ.connect_verified(tmp_path, venue, venue.uid, for_trade=False)
    for balance in account["balances"]:
        balance["locked"] = "0"
    desk = TradingDesk(adapter, account, can_submit=False)
    assert desk.status()["can_submit"] is False
    with pytest.raises(LiveError, match="сверка"):
        desk.execute("confirm", {"preview_id": "unused"})
    assert not venue.posts
