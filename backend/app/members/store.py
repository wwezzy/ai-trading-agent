"""Encrypted per-key records in a dedicated, persistent Upstash database."""

import base64
import binascii
import hashlib
import hmac
import http.client
import json
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class StoreUnavailable(RuntimeError):
    pass


_CAS = """
if #KEYS > 1 and redis.call('EXISTS',KEYS[2]) == 0 then return 0 end
local current = redis.call('GET', KEYS[1])
if current then
  if string.sub(current,1,64) ~= ARGV[1] then return 0 end
elseif ARGV[1] ~= '' then return 0 end
if ARGV[3] ~= '' then redis.call('SET',KEYS[1],ARGV[2],'EX',ARGV[3])
else redis.call('SET',KEYS[1],ARGV[2]) end
return 1
"""
_LIMIT = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end
return n
"""
_CHANGE_PASSKEY = """
local user = redis.call('GET',KEYS[1])
if not user or string.sub(user,1,64) ~= ARGV[1] then return 0 end
if redis.call('EXISTS',KEYS[2]) == 0 then return 0 end
local idx = redis.call('GET',KEYS[3])
if ARGV[3] == 'remove' then
  if not idx or string.sub(idx,1,64) ~= ARGV[4] then return 0 end
  redis.call('SET',KEYS[1],ARGV[2])
  redis.call('DEL',KEYS[3])
else
  if idx then return 0 end
  redis.call('MSET',KEYS[1],ARGV[2],KEYS[3],ARGV[4])
end
return 1
"""
_CLOSE = """
local user = redis.call('GET',KEYS[1])
local alias = redis.call('GET',KEYS[2])
if not user or string.sub(user,1,64) ~= ARGV[1] then return 0 end
if not alias or string.sub(alias,1,64) ~= ARGV[2] then return 0 end
if redis.call('EXISTS',KEYS[3]) == 0 then return 0 end
redis.call('DEL',KEYS[1],KEYS[2],KEYS[3],KEYS[4])
for i=5,#KEYS do
  local idx = redis.call('GET',KEYS[i])
  if idx and string.sub(idx,1,64) == ARGV[i-2] then redis.call('DEL',KEYS[i]) end
end
return 1
"""


class MemberStore:
    def __init__(self, endpoint, token, master):
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.upstash\.io", endpoint) or not token:
            raise ValueError("Invalid member database settings")
        if len(master) != 32:
            raise ValueError("Invalid member encryption key")
        self.endpoint = endpoint
        self.token = token
        self.cipher = AESGCM(hmac.digest(master, b"kontur/encryption/v1", "sha256"))
        self.index_key = hmac.digest(master, b"kontur/index/v1", "sha256")
        self.tag_key = hmac.digest(master, b"kontur/cas/v1", "sha256")

    @classmethod
    def from_env(cls):
        key = os.environ["MEMBER_DATA_KEY"]
        return cls(
            os.environ["MEMBER_REDIS_HOST"],
            os.environ["MEMBER_REDIS_TOKEN"],
            base64.b64decode(key, altchars=b"-_", validate=True),
        )

    def _key(self, logical):
        return "m1:" + hmac.new(self.index_key, logical.encode(), hashlib.sha256).hexdigest()

    def _tag(self, key, plain):
        return hmac.new(self.tag_key, key.encode() + b"\0" + plain, hashlib.sha256).hexdigest()

    def _seal(self, key, value):
        plain = value.encode("utf-8")
        nonce = os.urandom(12)
        ciphertext = self.cipher.encrypt(nonce, plain, key.encode())
        return self._tag(key, plain) + ":" + base64.b64encode(nonce + ciphertext).decode("ascii")

    def _open(self, key, record):
        if record is None:
            return None
        try:
            tag, raw = record.split(":", 1)
            raw = base64.b64decode(raw, validate=True)
            plain = self.cipher.decrypt(raw[:12], raw[12:], key.encode())
            if not hmac.compare_digest(tag, self._tag(key, plain)):
                raise ValueError
            return plain.decode("utf-8")
        except (ValueError, AttributeError, TypeError, InvalidTag, binascii.Error):
            raise StoreUnavailable("Protected record unavailable") from None

    def _command(self, *args):
        conn = http.client.HTTPSConnection(self.endpoint, timeout=5)
        try:
            conn.request(
                "POST",
                "/",
                body=json.dumps(args).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.token,
                },
            )
            res = conn.getresponse()
            data = res.read(1024 * 1024 + 1)
            if res.status != 200 or len(data) > 1024 * 1024:
                raise StoreUnavailable("Member database unavailable")
            return json.loads(data)["result"]
        except (ValueError, KeyError, OSError, http.client.HTTPException):
            raise StoreUnavailable("Member database unavailable") from None
        finally:
            conn.close()

    def get(self, key):
        key = self._key(key)
        return self._open(key, self._command("GET", key))

    def set(self, key, value, ttl=None, nx=False):
        key = self._key(key)
        options = ["EX", int(ttl)] if ttl is not None else []
        if nx:
            options.append("NX")
        return self._command("SET", key, self._seal(key, value), *options) == "OK"

    def take(self, key):
        key = self._key(key)
        return self._open(key, self._command("GETDEL", key))

    def delete(self, key):
        return self._command("DEL", self._key(key)) == 1

    def cas(self, key, expected, value, ttl=None):
        return self._cas([self._key(key)], expected, value, ttl)

    def cas_portfolio(self, uid, expected, value):
        return self._cas(
            [self._key("member:portfolio:" + uid), self._key("auth:user:" + uid)], expected, value, None
        )

    def _cas(self, keys, expected, value, ttl):
        previous = self._tag(keys[0], expected.encode()) if expected is not None else ""
        return self._command("EVAL", _CAS, len(keys), *keys, previous, self._seal(keys[0], value), ttl or "") == 1

    def close_member(self, uid, alias, expected_user_json, session_key, fingerprints):
        keys = [
            self._key(k)
            for k in ("auth:user:" + uid, "auth:alias:" + alias, session_key, "member:portfolio:" + uid)
        ]
        indexes = [self._key("auth:key:" + fp) for fp in fingerprints]
        tags = [self._tag(keys[0], expected_user_json.encode()), self._tag(keys[1], uid.encode())]
        tags.extend(self._tag(key, uid.encode()) for key in indexes)
        return self._command("EVAL", _CLOSE, len(keys) + len(indexes), *keys, *indexes, *tags) == 1

    def limit(self, key, maximum, seconds):
        n = self._command("EVAL", _LIMIT, 1, self._key("quota:" + key), seconds)
        return type(n) is int and 0 < n <= maximum

    def claim_member(self, uid, alias, user_json, fingerprint):
        """Publish the first verified credential and both unique identifiers in one transaction."""
        pairs = []
        for logical, value in (
            ("auth:user:" + uid, user_json),
            ("auth:alias:" + alias, uid),
            ("auth:key:" + fingerprint, uid),
        ):
            key = self._key(logical)
            pairs.extend((key, self._seal(key, value)))
        return self._command("MSETNX", *pairs) == 1

    def change_passkey(self, uid, prior, updated, session_key, fingerprint, *, remove=False):
        user = self._key("auth:user:" + uid)
        index = self._key("auth:key:" + fingerprint)
        index_value = self._tag(index, uid.encode()) if remove else self._seal(index, uid)
        return (
            self._command(
                "EVAL",
                _CHANGE_PASSKEY,
                3,
                user,
                self._key(session_key),
                index,
                self._tag(user, prior.encode()),
                self._seal(user, updated),
                "remove" if remove else "add",
                index_value,
            )
            == 1
        )
