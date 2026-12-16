"""Tests for dedicated account recovery JWT authorization."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
import pytest

from app.core import recovery_security as recovery
from app.core.security import create_access_token, create_refresh_token


@pytest.fixture
def identity():
    return uuid4(), datetime.now(timezone.utc)


def test_round_trip(identity):
    assert recovery.decode_recovery_token(recovery.create_recovery_token(*identity)) == identity


def test_lifetime(identity):
    payload = jwt.decode(recovery.create_recovery_token(*identity), options={"verify_signature": False})
    assert payload["exp"] - payload["iat"] == 300


def _signed(identity, **changes):
    payload = jwt.decode(recovery.create_recovery_token(*identity), options={"verify_signature": False})
    payload.update(changes)
    return jwt.encode(payload, recovery.JWT_SECRET_KEY, algorithm=recovery.JWT_ALGORITHM)


def test_expired(identity):
    now = int(datetime.now(timezone.utc).timestamp())
    with pytest.raises(jwt.ExpiredSignatureError):
        recovery.decode_recovery_token(_signed(identity, iat=now-301, exp=now-1))


@pytest.mark.parametrize("changes", [
    {"aud": "wrong-audience"}, {"iss": "wrong-issuer"},
    {"token_type": "access"}, {"sub": "invalid-uuid"},
    {"deletion_requested_at": "2026-01-01T00:00:00"},
])
def test_invalid_claims(identity, changes):
    with pytest.raises(jwt.InvalidTokenError):
        recovery.decode_recovery_token(_signed(identity, **changes))


def test_modified_signature(identity):
    token = recovery.create_recovery_token(*identity)
    header, payload, signature = token.split(".")
    signature = ("A" if signature[0] != "A" else "B") + signature[1:]
    with pytest.raises(jwt.InvalidTokenError):
        recovery.decode_recovery_token(".".join((header, payload, signature)))


def test_access_token_rejected(identity):
    with pytest.raises(jwt.InvalidTokenError):
        recovery.decode_recovery_token(create_access_token(identity[0]))


def test_refresh_token_rejected(identity):
    token = create_refresh_token(identity[0])
    if isinstance(token, tuple):
        token = token[0]
    with pytest.raises(jwt.InvalidTokenError):
        recovery.decode_recovery_token(token)


def test_excessive_lifetime(identity):
    now = int(datetime.now(timezone.utc).timestamp())
    with pytest.raises(jwt.InvalidTokenError):
        recovery.decode_recovery_token(_signed(identity, iat=now, exp=now+301))
