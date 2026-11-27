import socket
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from backend.app.api.server import PaperServer
from scripts.start_terminal import is_running


@contextmanager
def serve_one_request(server):
    with server:
        server.timeout = 3
        worker = Thread(target=server.handle_request, daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            worker.join(4)


def test_free_port_needs_no_http_probe(monkeypatch):
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]

    def unexpected_probe(*args, **kwargs):
        pytest.fail("An HTTP request to a closed Windows port can time out.")

    monkeypatch.setattr("scripts.start_terminal.http.client.HTTPConnection", unexpected_probe)
    assert is_running(port) is False


def test_recognizes_running_paper_dashboard(tmp_path):
    with serve_one_request(PaperServer(("127.0.0.1", 0), SimpleNamespace(state=tmp_path))) as port:
        assert is_running(port) is True


def test_rejects_unrelated_http_service():
    class ForeignService(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Another application")

    with serve_one_request(HTTPServer(("127.0.0.1", 0), ForeignService)) as port:
        with pytest.raises(RuntimeError, match="different service"):
            is_running(port)


def test_rejects_unresponsive_listener():
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        with pytest.raises(RuntimeError, match="occupied"):
            is_running(silent.getsockname()[1])
