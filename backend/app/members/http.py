"""Explicit visitor-only API. Identity for every holding is taken from the session."""

import json
import os
import threading
import time
from urllib.parse import urlsplit

from .auth import Auth, AuthError
from .portfolio import PortfolioConflict, PortfolioService
from .store import MemberStore, StoreUnavailable

FLOW = "__Host-kontur-flow"
SESSION = "__Host-kontur-session"
ME = "/api/members/me"
PORTFOLIO = "/api/member/portfolio"
READ = {ME, PORTFOLIO}
FLOWS = {
    f"/api/members/{action}/{phase}": (action, phase)
    for action in ("register", "login", "add")
    for phase in ("begin", "finish")
}
WRITES = set(FLOWS) | {
    "/api/members/logout",
    "/api/members/remove",
    "/api/members/close",
    PORTFOLIO + "/position",
    PORTFOLIO + "/remove",
}


def _cookie(handler, name):
    matches = []
    for line in handler.headers.get_all("Cookie", []):
        for part in line.split(";"):
            k, _, value = part.strip().partition("=")
            if k == name:
                matches.append(value)
    return matches[0] if len(matches) == 1 and len(matches[0]) <= 192 else None


def _set_cookie(name, value, seconds):
    return ("Set-Cookie", f"{name}={value or ''}; Path=/; Max-Age={seconds}; HttpOnly; Secure; SameSite=Strict")


def _fields(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj


class MemberAPI:
    def __init__(self, store, origin, *, portfolios=None):
        parts = urlsplit(origin)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("The member app requires a fixed HTTPS origin")
        self.origin = origin
        self.authority = parts.netloc
        self.auth = Auth(store, origin)
        self.portfolios = portfolios if portfolios is not None else PortfolioService(store)
        self.store = store
        self._quota_lock = threading.Lock()
        self._quota_at = time.monotonic()
        self._available = 120.0

    def _admit(self):
        # A shared budget also bounds requests reaching the database through a reverse proxy.
        with self._quota_lock:
            now = time.monotonic()
            self._available = min(120.0, self._available + (now - self._quota_at) * 8)
            self._quota_at = now
            if self._available < 1:
                return False
            self._available -= 1
            return True

    @classmethod
    def from_env(cls):
        if not os.getenv("MEMBER_ORIGIN"):
            return None
        return cls(MemberStore.from_env(), os.environ["MEMBER_ORIGIN"])

    def dispatch(self, h):
        if h.headers.get_all("Host") != [self.authority]:
            h.reply(403, {"error": "Неверный адрес кабинета."})
            return
        post = h.command == "POST"
        if post and (
            h.headers.get_all("Origin") != [self.origin]
            or h.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
        ):
            h.reply(403, {"error": "Откройте кабинет на его основном адресе."})
            return
        try:
            if not self._admit():
                h.reply(429, {"error": "Кабинет занят. Попробуйте через несколько секунд."}, headers=[("Retry-After", "5")])
                return
            data = {}
            if post:
                lengths = h.headers.get_all("Content-Length", [])
                if h.headers.get("Transfer-Encoding") or len(lengths) != 1 or not lengths[0].isdigit():
                    raise ValueError
                size = int(lengths[0])
                if h.headers.get_content_type() != "application/json" or not 0 < size <= 65536:
                    raise ValueError
                data = json.loads(h.rfile.read(size), object_pairs_hook=_fields)
                if not isinstance(data, dict):
                    raise ValueError
            token = _cookie(h, SESSION)
            bound = (
                h.path.startswith(PORTFOLIO)
                or h.path.startswith("/api/members/add/")
                or h.path in ("/api/members/remove", "/api/members/close", "/api/members/logout")
            )
            user = self.auth.current(token) if bound or h.path == ME else None
            if bound and not user and h.path != "/api/members/logout":
                h.reply(401, {"error": "Войдите в личный кабинет."})
                return
            if bound and user and h.headers.get_all("X-Member-Account") != [user["user_id"]]:
                h.reply(409, {"code": "ACCOUNT_CHANGED", "error": "Аккаунт изменился. Откройте кабинет заново."})
                return
            if h.path in FLOWS:
                action, phase = FLOWS[h.path]
                client = h.client_address[0]
                if phase == "begin":
                    options, flow = self.auth.begin(action, data, session_token=token, client=client)
                    h.reply(200, {"options": options}, headers=[_set_cookie(FLOW, flow, 300)])
                else:
                    user, session = self.auth.finish(
                        action, data, ceremony_token=_cookie(h, FLOW), session_token=token, client=client
                    )
                    cookies = [_set_cookie(FLOW, None, 0)]
                    if session:
                        cookies.append(_set_cookie(SESSION, session, 43200))
                    h.reply(200, {"user": user}, headers=cookies)
                return
            if h.path == "/api/members/logout":
                if data:
                    raise ValueError
                self.auth.logout(token)
                h.reply(200, {"user": None}, headers=[_set_cookie(SESSION, None, 0), _set_cookie(FLOW, None, 0)])
                return
            if h.path == "/api/members/remove":
                user, rotated = self.auth.remove(data, session_token=token)
                h.reply(200, {"user": user}, headers=[_set_cookie(SESSION, rotated, 43200)])
                return
            if h.path == "/api/members/close":
                self.auth.close(data, session_token=token)
                h.reply(200, {"user": None}, headers=[_set_cookie(SESSION, None, 0), _set_cookie(FLOW, None, 0)])
                return
            if h.path == ME:
                h.reply(200, {"user": user})
                return
            if not user:
                h.reply(401, {"error": "Войдите в личный кабинет."})
                return
            uid = user["user_id"]
            if post:
                if not self.store.limit("edit:" + uid, 60, 60):
                    h.reply(429, {"error": "Слишком много изменений. Повторите через минуту."})
                    return
            if h.path == PORTFOLIO:
                result = self.portfolios.view(uid)
            elif h.path == PORTFOLIO + "/position":
                result = self.portfolios.upsert(uid, data)
            else:
                result = self.portfolios.remove(uid, data)
            h.reply(200, result)
        except AuthError as exc:
            h.reply(exc.status, {"error": str(exc)})
        except PortfolioConflict:
            h.reply(409, {"error": "Портфель изменился. Обновите данные перед сохранением."})
        except (ValueError, TypeError, UnicodeError, RecursionError):
            h.reply(400, {"error": "Проверьте поля запроса."})
        except (OSError, StoreUnavailable):
            h.reply(503, {"error": "Личный кабинет временно недоступен. Попробуйте позже."})
