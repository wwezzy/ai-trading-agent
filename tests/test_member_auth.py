"""Synthetic authenticators exercise real WebAuthn verification without any user credentials."""

import hashlib
import json
import secrets
import struct

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url as b64

from backend.app.members.auth import Auth, AuthError, digest

ORIGIN = "https://member.example"


class Memory:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ttl=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    def take(self, key):
        return self.data.pop(key, None)

    delete = take

    def limit(self, key, maximum, seconds):
        self.data[key] = self.data.get(key, 0) + 1
        return self.data[key] <= maximum

    def cas(self, key, expected, value, ttl=None):
        return self.get(key) == expected and self.set(key, value)

    def claim_member(self, uid, alias, user_json, fingerprint):
        records = {"auth:user:" + uid: user_json, "auth:alias:" + alias: uid, "auth:key:" + fingerprint: uid}
        if any(key in self.data for key in records):
            return False
        self.data.update(records)
        return True

    def change_passkey(self, uid, prior, updated, session_key, fingerprint, *, remove=False):
        user, index = "auth:user:" + uid, "auth:key:" + fingerprint
        if self.get(user) != prior or not self.get(session_key) or self.get(index) != (uid if remove else None):
            return False
        self.set(user, updated)
        if remove:
            self.delete(index)
        else:
            self.set(index, uid)
        return True

    def close_member(self, uid, alias, expected, session_key, fingerprints):
        if (
            self.get("auth:user:" + uid) != expected
            or self.get("auth:alias:" + alias) != uid
            or not self.get(session_key)
        ):
            return False
        for key in ["auth:user:" + uid, "auth:alias:" + alias, session_key] + [
            "auth:key:" + k for k in fingerprints
        ]:
            self.delete(key)
        return True


class Device:
    """ES256 discoverable credential for this test RP."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = secrets.token_bytes(32)
        self.count = 0
        self.uid = None

    def response(self, opts, *, origin=ORIGIN, uv=True):
        create = "user" in opts
        public = self.key.public_key().public_numbers()
        self.count += 1
        flags = 1 | (4 if uv else 0) | (64 if create else 0)
        rp_id = opts["rp"]["id"] if create else opts["rpId"]
        auth_data = hashlib.sha256(rp_id.encode("ascii")).digest() + struct.pack(">BI", flags, self.count)
        client = json.dumps(
            {
                "type": "webauthn.create" if create else "webauthn.get",
                "origin": origin,
                "challenge": opts["challenge"],
                "crossOrigin": False,
            }
        ).encode()
        response = {"clientDataJSON": b64(client)}
        if create:
            self.uid = opts["user"]["id"]
            cose = {1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32), -3: public.y.to_bytes(32)}
            attested = bytes(16) + struct.pack(">H", len(self.id)) + self.id + cbor2.dumps(cose)
            response["attestationObject"] = b64(
                cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data + attested})
            )
        else:
            signed = auth_data + hashlib.sha256(client).digest()
            response.update(
                authenticatorData=b64(auth_data),
                signature=b64(self.key.sign(signed, ec.ECDSA(hashes.SHA256()))),
                userHandle=self.uid,
            )
        return {
            "credential": {"type": "public-key", "id": b64(self.id), "rawId": b64(self.id), "response": response}
        }


def join(auth, device, name):
    options, flow = auth.begin("register", {"alias": name})
    assert options["authenticatorSelection"]["userVerification"] == "required"
    assert options["authenticatorSelection"]["residentKey"] == "required"
    return auth.finish("register", device.response(options), ceremony_token=flow)


def sign_in(auth, device, token=None):
    options, flow = auth.begin("login", {})
    return auth.finish("login", device.response(options), ceremony_token=flow, session_token=token)


def test_distinct_accounts_required_uv_and_one_time_flow():
    auth = Auth(Memory(), ORIGIN)
    a, b = Device(), Device()
    alice, session_a = join(auth, a, "alice")
    bob, session_b = join(auth, b, "boris")
    assert auth.current(session_a) == alice and auth.current(session_b) == bob
    assert alice["user_id"] != bob["user_id"]
    options, flow = auth.begin("login", {})
    with pytest.raises(AuthError):
        auth.finish("login", a.response(options, uv=False), ceremony_token=flow)
    with pytest.raises(AuthError):
        auth.finish("login", a.response(options), ceremony_token=flow)
    wrong_origin, flow2 = auth.begin("login", {})
    with pytest.raises(AuthError):
        auth.finish("login", a.response(wrong_origin, origin="https://unrelated.example"), ceremony_token=flow2)
    assert sign_in(auth, a, session_a)[0] == alice
    assert auth.current(session_a) is None
    auth.logout(session_b)
    assert auth.current(session_b) is None


def test_racing_completed_registrations_never_replace_first_claim():
    auth = Auth(Memory(), ORIGIN)
    a, b = Device(), Device()
    a_opt, a_flow = auth.begin("register", {"alias": "same"})
    b_opt, b_flow = auth.begin("register", {"alias": "same"})
    accepted, session = auth.finish("register", a.response(a_opt), ceremony_token=a_flow)
    with pytest.raises(AuthError) as refusal:
        auth.finish("register", b.response(b_opt), ceremony_token=b_flow)
    assert refusal.value.status == 409
    assert auth.current(session) == accepted
    assert auth.store.get("auth:key:" + digest(b64(b.id))) is None
    assert auth.store.get("auth:user:" + b.uid) is None
    with pytest.raises(AuthError):
        sign_in(auth, b)


def test_backup_revocation_and_full_deletion():
    now = [1_000_000]
    auth = Auth(Memory(), ORIGIN, clock=lambda: now[0])
    first, spare = Device(), Device()
    account, first_session = join(auth, first, "member")
    old_uid = account["user_id"]
    fresh, flow = auth.begin("add", {}, session_token=first_session)
    assert fresh["excludeCredentials"][0]["id"] == b64(first.id)
    with_keys, unchanged = auth.finish(
        "add", spare.response(fresh), session_token=first_session, ceremony_token=flow
    )
    assert with_keys["passkey_count"] == 2 and unchanged is None
    _, other_session = sign_in(auth, spare)
    with pytest.raises(AuthError):
        auth.remove({"id": digest(b64(spare.id))}, session_token=other_session)
    now[0] += 301
    with pytest.raises(AuthError) as stale:
        auth.remove({"id": digest(b64(first.id))}, session_token=other_session)
    assert stale.value.status == 403
    _, confirmed = sign_in(auth, spare)
    now[0] += 299
    after, new_session = auth.remove({"id": digest(b64(first.id))}, session_token=confirmed)
    assert after["passkey_count"] == 1 and auth.current(first_session) is None
    assert auth.current(confirmed) is None and auth.current(other_session) is None
    with pytest.raises(AuthError):
        sign_in(auth, first)
    with pytest.raises(AuthError):
        auth.close({"alias": "wrong"}, session_token=new_session)
    now[0] += 2
    with pytest.raises(AuthError) as stale:
        auth.close({"alias": "member"}, session_token=new_session)
    assert stale.value.status == 403
    _, new_session = sign_in(auth, spare, new_session)
    auth.close({"alias": "member"}, session_token=new_session)
    assert auth.current(new_session) is None
    with pytest.raises(AuthError):
        sign_in(auth, spare)
    assert join(auth, Device(), "member")[0]["user_id"] != old_uid


def test_signed_out_session_cannot_commit_pending_key_addition(monkeypatch):
    store = Memory()
    auth = Auth(store, ORIGIN)
    device, pending = Device(), Device()
    account, session = join(auth, device, "member")
    options, flow = auth.begin("add", {}, session_token=session)
    change = store.change_passkey

    def after_logout(*args, **kwargs):
        auth.logout(session)
        return change(*args, **kwargs)

    monkeypatch.setattr(store, "change_passkey", after_logout)
    with pytest.raises(AuthError) as conflict:
        auth.finish("add", pending.response(options), ceremony_token=flow, session_token=session)
    assert conflict.value.status == 409
    assert store.get("auth:key:" + digest(b64(pending.id))) is None
    assert sign_in(auth, device)[0] == account


def test_session_expiration_alias_validation_and_rate_quota():
    now = [2_000_000]
    auth = Auth(Memory(), ORIGIN, clock=lambda: now[0])
    _, token = join(auth, Device(), "member")
    now[0] += 43200
    assert auth.current(token) is None
    with pytest.raises(AuthError) as e:
        auth.begin("register", {"alias": "имя"})
    assert e.value.status == 400
    with pytest.raises(AuthError) as e:
        for _ in range(25):
            auth.begin("register", {"alias": "newmember"})
    assert e.value.status == 429
