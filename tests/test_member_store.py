import secrets
from unittest.mock import Mock

import pytest

from backend.app.members.store import MemberStore, StoreUnavailable


def test_stored_holdings_are_encrypted_and_bound_to_their_owner():
    store = MemberStore("example.upstash.io", "fixture", secrets.token_bytes(32))
    store._command = Mock(return_value="OK")
    payload = '{"asset":"ETH","quantity":"12.25"}'
    assert store.set("member:portfolio:alice", payload, nx=True)
    _, key, record, option = store._command.call_args.args
    assert key.startswith("m1:") and "alice" not in key and payload not in record and option == "NX"
    store._command.return_value = record
    assert store.get("member:portfolio:alice") == payload
    with pytest.raises(StoreUnavailable):
        store.get("member:portfolio:bob")
    store._command.return_value = "0" * 64 + record[64:]
    with pytest.raises(StoreUnavailable):
        store.get("member:portfolio:alice")


def test_portfolio_conditional_write_is_bound_to_existing_identity():
    store = MemberStore("example.upstash.io", "fixture", secrets.token_bytes(32))
    store._command = Mock(return_value=1)
    assert store.cas_portfolio("alice", "previous", "updated")
    op, _, count, portfolio, user, previous, record, _ = store._command.call_args.args
    assert op == "EVAL" and count == 2 and portfolio == store._key("member:portfolio:alice")
    assert user == store._key("auth:user:alice")
    assert previous == store._tag(portfolio, b"previous") and store._open(portfolio, record) == "updated"
