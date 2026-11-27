"""Passkey enrollment, device-bound ceremonies and opaque, revocable browser sessions."""

import hashlib
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

FLOW_TTL = 300
SESSION_TTL = 12 * 3600
MAX_KEYS = 8
TOKEN = re.compile(r"[a-zA-Z0-9_-]{43}")
ID = re.compile(r"[a-zA-Z0-9_-]{1,1366}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
ALIAS = re.compile(r"[a-z][a-z0-9_]{2,31}")


class AuthError(ValueError):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pack(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def invalid_credential():
    return AuthError(401, "Не удалось подтвердить ключ доступа. Начните вход заново.")


def cookie_key(prefix, token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return None
    return "auth:" + prefix + ":" + digest(token)


def public_user(user, current_key):
    return {
        "user_id": user["uid"],
        "alias": user["alias"],
        "passkey_count": len(user["keys"]),
        "passkeys": [
            {"id": key, "created_at": data["created_at"], "current": key == current_key}
            for key, data in user["keys"].items()
        ],
    }


class Auth:
    def __init__(self, store, origin, *, clock=time.time):
        address = urlsplit(origin)
        local = address.hostname in ("localhost", "127.0.0.1")
        if (
            not address.hostname
            or address.scheme != "https"
            and not (local and address.scheme == "http")
            or address.username is not None
            or address.password is not None
            or address.path
            or address.query
            or address.fragment
        ):
            raise ValueError("Configure a canonical HTTPS WebAuthn origin without path or credentials")
        self.origin, self.rp_id, self.store, self.clock = origin, address.hostname, store, clock

    def _rate(self, client, register):
        bucket = "register" if register else "access"
        if not self.store.limit(f"auth:limit:{bucket}:" + digest(str(client)[:150]), 24 if register else 90, 300):
            raise AuthError(429, "Слишком много запросов. Повторите через пять минут.")
        if not self.store.limit("auth:limit:global:" + bucket, 400 if register else 3000, 300):
            raise AuthError(429, "Достигнут лимит запросов. Повторите через пять минут.")

    def _session(self, token, *, recent=False):
        key = cookie_key("session", token)
        raw = self.store.get(key) if key else None
        if not raw:
            return None
        session = json.loads(raw)
        stored = self.store.get("auth:user:" + session["uid"])
        if not stored:
            return None
        user = json.loads(stored)
        if user["epoch"] != session["epoch"] or session["key"] not in user["keys"]:
            return None
        age = self.clock() - session["issued_at"]
        if not 0 <= age < SESSION_TTL:
            return None
        if recent and age > FLOW_TTL:
            raise AuthError(403, "Войдите снова с действующим ключом для изменения ключей доступа.")
        return session, stored, user

    def current(self, session_token):
        found = self._session(session_token)
        return public_user(found[2], found[0]["key"]) if found else None

    def logout(self, session_token):
        key = cookie_key("session", session_token)
        if key:
            self.store.delete(key)

    def _manage(self, session_token):
        result = self._session(session_token, recent=True)
        if not result:
            raise AuthError(401, "Войдите в свой кабинет.")
        return result

    def begin(self, action, payload, *, session_token=None, client="unknown"):
        if action not in ("register", "add", "login") or not isinstance(payload, dict):
            raise AuthError(400, "Неизвестный запрос входа.")
        self._rate(client, action == "register")
        flow = {"action": action}
        if action == "login":
            if payload:
                raise AuthError(400, "Неожиданные параметры входа.")
            options = generate_authentication_options(
                rp_id=self.rp_id, user_verification=UserVerificationRequirement.REQUIRED
            )
        else:
            exclude = []
            if action == "register":
                alias = payload.get("alias")
                if (
                    set(payload) != {"alias"}
                    or not isinstance(alias, str)
                    or not alias.isascii()
                    or not ALIAS.fullmatch(alias.lower())
                ):
                    raise AuthError(
                        400, "Логин должен содержать 3–32 латинских буквы, цифры или знак _. Первая — буква."
                    )
                alias = alias.lower()
                if self.store.get("auth:alias:" + alias):
                    raise AuthError(409, "Выберите другой логин или войдите своим ключом.")
                uid = secrets.token_urlsafe(32)
            else:
                if payload:
                    raise AuthError(400, "Неожиданные параметры ключа.")
                session, _, user = self._manage(session_token)
                if len(user["keys"]) >= MAX_KEYS:
                    raise AuthError(409, "Достигнут лимит ключей доступа.")
                alias, uid = user["alias"], user["uid"]
                exclude = [
                    PublicKeyCredentialDescriptor(id=base64url_to_bytes(k["id"])) for k in user["keys"].values()
                ]
                flow["session"] = digest(session_token)
                flow["epoch"] = session["epoch"]
            flow.update(alias=alias, uid=uid)
            options = generate_registration_options(
                rp_id=self.rp_id,
                rp_name="Контур",
                user_id=base64url_to_bytes(uid),
                user_name=alias,
                user_display_name=alias,
                exclude_credentials=exclude,
                authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED,
                    require_resident_key=True,
                    user_verification=UserVerificationRequirement.REQUIRED,
                ),
            )
        flow["challenge"] = bytes_to_base64url(options.challenge)
        token = secrets.token_urlsafe(32)
        if not self.store.set(cookie_key("flow", token), pack(flow), ttl=FLOW_TTL, nx=True):
            raise AuthError(503, "Повторите запрос.")
        return json.loads(options_to_json(options)), token

    def finish(self, action, payload, *, ceremony_token, session_token=None, client="unknown"):
        if action not in ("register", "add", "login"):
            raise AuthError(400, "Неизвестное действие.")
        self._rate(client, action == "register")
        key = cookie_key("flow", ceremony_token)
        raw = self.store.take(key) if key else None
        if not raw:
            raise invalid_credential()
        flow = json.loads(raw)
        if flow["action"] != action or not isinstance(payload, dict) or set(payload) != {"credential"}:
            raise invalid_credential()
        try:
            cred = payload["credential"]
            cred_id = cred["id"]
            if not ID.fullmatch(cred_id) or cred_id != cred["rawId"]:
                raise invalid_credential()
            client_data = json.loads(base64url_to_bytes(cred["response"]["clientDataJSON"]))
            if client_data.get("crossOrigin", False) is not False or "topOrigin" in client_data:
                raise invalid_credential()
        except (AttributeError, KeyError, TypeError, ValueError):
            raise invalid_credential() from None
        args = dict(
            credential=cred,
            expected_challenge=base64url_to_bytes(flow["challenge"]),
            expected_rp_id=self.rp_id,
            expected_origin=self.origin,
            require_user_verification=True,
        )
        fingerprint = digest(cred_id)
        if action == "login":
            user = self._login(cred, fingerprint, args)
        else:
            found = None
            if action == "add":
                found = self._manage(session_token)
                if (
                    flow.get("session") != digest(session_token)
                    or found[2]["uid"] != flow["uid"]
                    or found[0]["epoch"] != flow["epoch"]
                ):
                    raise invalid_credential()
            try:
                verified = verify_registration_response(**args)
            except (WebAuthnException, ValueError, TypeError, KeyError, OverflowError):
                raise invalid_credential() from None
            if bytes_to_base64url(verified.credential_id) != cred_id:
                raise invalid_credential()
            entry = {
                "id": cred_id,
                "public": bytes_to_base64url(verified.credential_public_key),
                "device_type": verified.credential_device_type.value,
                "count": verified.sign_count,
                "created_at": int(self.clock()),
            }
            if found:
                if len(found[2]["keys"]) >= MAX_KEYS:
                    raise AuthError(409, "Достигнут лимит ключей доступа.")
                user = found[2]
                user["keys"][fingerprint] = entry
                if not self.store.change_passkey(
                    user["uid"], found[1], pack(user), cookie_key("session", session_token), fingerprint
                ):
                    raise AuthError(
                        409, "Ключ уже использован или состояние аккаунта изменилось. Обновите кабинет."
                    )
                return public_user(user, found[0]["key"]), None
            user = {"uid": flow["uid"], "alias": flow["alias"], "epoch": 1, "keys": {fingerprint: entry}}
            if not self.store.claim_member(user["uid"], user["alias"], pack(user), fingerprint):
                raise AuthError(409, "Выберите другой логин или войдите своим ключом.")
        return self._issue(user, fingerprint, session_token)

    def _login(self, cred, fingerprint, args):
        uid = cred["response"].get("userHandle")
        if not isinstance(uid, str) or not TOKEN.fullmatch(uid):
            raise invalid_credential()
        key = "auth:user:" + uid
        prior = self.store.get(key)
        if not prior:
            raise invalid_credential()
        user = json.loads(prior)
        entry = user["keys"].get(fingerprint)
        if not entry or user["uid"] != uid or self.store.get("auth:alias:" + user["alias"]) != uid:
            raise invalid_credential()
        try:
            verified = verify_authentication_response(
                **args,
                credential_public_key=base64url_to_bytes(entry["public"]),
                credential_current_sign_count=entry["count"],
            )
        except (WebAuthnException, ValueError, TypeError, KeyError, OverflowError):
            raise invalid_credential() from None
        if verified.credential_device_type.value != entry["device_type"]:
            raise invalid_credential()
        entry["count"] = verified.new_sign_count
        if not self.store.cas(key, prior, pack(user)):
            raise AuthError(409, "Состояние ключа изменилось. Начните вход заново.")
        return user

    def _issue(self, user, key, old_token, *, issued_at=None):
        token = secrets.token_urlsafe(32)
        now = int(self.clock())
        issued_at = now if issued_at is None else issued_at
        session = {"uid": user["uid"], "epoch": user["epoch"], "key": key, "issued_at": issued_at}
        if not self.store.set(
            cookie_key("session", token), pack(session), ttl=SESSION_TTL - (now - issued_at), nx=True
        ):
            raise AuthError(503, "Повторите вход.")
        self.logout(old_token)
        return public_user(user, key), token

    def remove(self, payload, *, session_token):
        session, prior, user = self._manage(session_token)
        ident = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(ident, str) or set(payload) != {"id"} or not FINGERPRINT.fullmatch(ident):
            raise AuthError(400, "Выберите ключ доступа.")
        if ident == session["key"] or ident not in user["keys"] or len(user["keys"]) < 2:
            raise AuthError(409, "Войдите другим действующим ключом перед отзывом этого ключа.")
        del user["keys"][ident]
        user["epoch"] += 1
        if not self.store.change_passkey(
            user["uid"], prior, pack(user), cookie_key("session", session_token), ident, remove=True
        ):
            raise AuthError(409, "Состояние аккаунта изменилось. Обновите кабинет.")
        return self._issue(user, session["key"], session_token, issued_at=session["issued_at"])

    def close(self, payload, *, session_token):
        _, prior, user = self._manage(session_token)
        if not isinstance(payload, dict) or set(payload) != {"alias"} or payload["alias"] != user["alias"]:
            raise AuthError(400, "Для удаления введите точный логин своего кабинета.")
        if not self.store.close_member(
            user["uid"], user["alias"], prior, cookie_key("session", session_token), list(user["keys"])
        ):
            raise AuthError(409, "Состояние аккаунта изменилось. Проверьте кабинет и повторите подтверждение.")
