"""Integration checks for the cloud paper process and its public, read-only HTTP surface."""

from contextlib import closing
import http.client
import json
from pathlib import Path
import threading

import pytest

from backend.app import public_demo
from backend.app.core.engine import Engine
from backend.app.public_demo import PUBLIC_META, PublicServer


@pytest.fixture
def public_service(tmp_path):
    class OfflineMarket:
        def spot_listings(self):
            raise TimeoutError("synthetic outage")

    engine = Engine(tmp_path, market=OfflineMarket())
    stop = threading.Event()
    workers = [threading.Thread(target=stop.wait, daemon=True) for _ in range(2)]
    with PublicServer(("127.0.0.1", 0), engine, workers) as server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()

        def request(method, path, *, headers=None):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as connection:
                connection.request(method, path, headers={"Host": "demo.onrender.com", **(headers or {})})
                response = connection.getresponse()
                return response.status, response.headers, response.read()

        try:
            yield engine, workers, request
        finally:
            stop.set()
            for worker in workers:
                if worker.ident is not None:
                    worker.join()
            server.shutdown()
            listener.join()


def test_dashboard_and_reports_are_public(public_service):
    _, _, request = public_service
    status, headers, body = request("GET", "/")
    assert status == 200 and PUBLIC_META in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert request("HEAD", "/")[2] == b""
    for path in (
        "/app.js",
        "/style.css",
        "/api/research",
        "/api/research/1h",
        "/api/research/15m",
        "/api/research/4h",
    ):
        assert request("GET", path)[0] == 200
    assert request("GET", "/api/research/../real-account")[0] == 404


def test_outages_are_visible_without_marking_process_dead(public_service):
    engine, workers, request = public_service
    assert request("GET", "/healthz")[0] == 503
    for worker in workers:
        worker.start()
    assert json.loads(request("GET", "/healthz")[2]) == {"status": "ready", "mode": "PAPER"}
    assert json.loads(request("GET", "/api/status/primary")[2])["status"] == "WAITING_FOR_DATA"
    engine.cycle()
    status, _, body = request("GET", "/api/status/scale")
    snapshot = json.loads(body)
    assert status == 200 and snapshot["status"] == "DEGRADED"
    assert snapshot["scanner"]["error"] == "TimeoutError"
    assert snapshot["portfolio"]["equity"] == 1000 and snapshot["account"] == "scale"
    assert not {"jobs", "events", "live_execution", "live_status"} & snapshot.keys()
    assert "events" not in snapshot["portfolio"]
    assert request("GET", "/healthz")[0] == 200


def test_private_reads_and_mutations_have_no_route(public_service, tmp_path):
    engine, _, request = public_service
    headers = {"Authorization": "Bearer synthetic-operator", "Origin": "https://demo.onrender.com"}
    for path in (
        "/api/real-account",
        "/api/manual/status",
        "/api/status/real",
        "/api/shutdown",
        "/api/kill",
        "/var/primary.sqlite",
        "/.operator-token",
    ):
        assert request("GET", path, headers=headers)[0] == 404
    for path in (
        "/api/real-account/sync",
        "/api/real-account/import",
        "/api/manual/preview",
        "/api/manual/confirm",
        "/api/manual/reconcile",
        "/api/manual/balance",
        "/api/shutdown",
        "/api/kill",
        "/api/status/primary",
    ):
        status, response_headers, _ = request("POST", path, headers=headers)
        assert status == 405 and response_headers["Allow"] == "GET, HEAD"
    assert engine.paper_view("primary")["portfolio"]["kill_switch"] == 0
    assert set(p.name for p in tmp_path.iterdir() if p.suffix == ".sqlite") == {
        "observations.sqlite",
        "primary.sqlite",
        "scale.sqlite",
    }
    assert not (tmp_path / ".operator-token").exists()


def test_entrypoint_ignores_private_state_and_starts_paper_workers(tmp_path, monkeypatch):
    private = tmp_path / "operator"
    private.mkdir()
    monkeypatch.setenv("PAPER_STATE_DIR", str(private))
    monkeypatch.delenv("PAPER_CONTROL_TOKEN", raising=False)
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.setattr(public_demo.signal, "signal", lambda *_: None)
    monkeypatch.setattr(Engine, "loop", lambda self, stop, seconds: stop.wait())
    monkeypatch.setattr(Engine, "protect_loop", lambda self, stop: stop.wait())
    inspected = []

    class Probe(PublicServer):
        def __init__(self, address, engine, workers):
            assert address == ("0.0.0.0", 10000)
            super().__init__(("127.0.0.1", 0), engine, workers)

        def serve_forever(self):
            assert all(worker.is_alive() for worker in self.workers)
            assert self.engine.state != private and self.engine.state.name.startswith("public-paper-")
            assert not self.engine.notifier.enabled
            assert json.loads(self.paper_snapshot("primary"))["portfolio"]["equity"] == 20
            inspected.append(Path(self.engine.state))

    monkeypatch.setattr(public_demo, "PublicServer", Probe)
    public_demo.main()
    assert len(inspected) == 1 and not inspected[0].exists()
    assert list(private.iterdir()) == []


def test_public_entrypoint_rejects_owner_credentials(monkeypatch):
    from backend.app import public_demo

    monkeypatch.setenv("BINANCE_KZ_TRADE_KEY", "synthetic-fixture")
    with pytest.raises(ValueError, match="owner exchange credentials"):
        public_demo.main()
