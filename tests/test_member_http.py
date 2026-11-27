import http.client
import json
import threading
from contextlib import closing
from types import SimpleNamespace

from backend.app.members.http import MemberAPI, SESSION
from backend.app.public_demo import PublicServer


class TestSessions:
    __test__ = False

    def current(self, token):
        return {"user_id": token, "alias": token} if token in {"alice", "bob"} else None


def test_http_identity_origin_and_visitor_owner_separation():
    portfolios = {}

    def upsert(uid, data):
        portfolios[uid] = data
        return data

    api = MemberAPI(
        SimpleNamespace(limit=lambda *_: True),
        "https://members.example",
        portfolios=SimpleNamespace(upsert=upsert, view=lambda uid: portfolios.get(uid, {})),
    )
    api.auth = TestSessions()
    headers = {"Host": "members.example", "Origin": "https://members.example", "Content-Type": "application/json"}
    with PublicServer(("127.0.0.1", 0), None, [], members=api) as server:
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()

        def request(path, token=None, account=None, data=None, *, method=None, overrides=None):
            h = dict(headers)
            if token:
                h["Cookie"] = SESSION + "=" + token
            if account:
                h["X-Member-Account"] = account
            h.update(overrides or {})
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
                conn.request(
                    method or ("GET" if data is None else "POST"),
                    path,
                    headers=h,
                    body=None if data is None else json.dumps(data),
                )
                res = conn.getresponse()
                return res.status, json.loads(res.read())

        try:
            path = "/api/member/portfolio"
            edit = path + "/position"
            assert request(path)[0] == 401
            assert request(edit, "alice", "alice", {"asset": "BTC"})[0] == 200
            assert request(path, "bob", "bob") == (200, {})
            assert request(path, "alice", "alice") == (200, {"asset": "BTC"})
            assert request(edit, "bob", "alice", {"asset": "ETH"})[0] == 409
            assert request(edit, "alice", "alice", {}, overrides={"Origin": "https://other.example"})[0] == 403
            assert request(edit, "alice", "alice", {}, method="PUT")[0] == 405
            assert request(path, "alice", "alice", overrides={"Host": "other.example"})[0] == 403
            assert request("/api/real-account", "alice", "alice")[0] == 404
            assert request("/api/manual/confirm", "alice", "alice", {})[0] == 405
            assert portfolios == {"alice": {"asset": "BTC"}}
        finally:
            server.shutdown()
            listener.join(3)
