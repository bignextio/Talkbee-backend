
"""Authentication suspension tests for BIGNEXT-35."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.api.routes import auth
from app.core.database import get_db
from app.main import app
from app.models.user import User
from app.services import google_user_service
from app.services.google_user_service import (
    InactiveUserError,
    SuspendedUserError,
    get_or_create_google_user,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

LOCALES_DIR = (
    Path(__file__).resolve().parents[1] / "app" / "locales"
)


def expected_message(language, key):
    path = LOCALES_DIR / f"{language}.json"

    messages = json.loads(
        path.read_text(encoding="utf-8-sig")
    )

    return messages[key]


@pytest.fixture
def google_claims():
    return {
        "google_id": "suspension-test-google-id",
        "email": "suspension@example.test",
        "name": "Suspension Test User",
        "profile_picture": None,
    }


@pytest.fixture
def make_user(google_claims):
    def factory(
        *,
        is_active=True,
        suspended_until=None,
    ):
        return User(
            id=uuid4(),
            google_id=google_claims["google_id"],
            email=google_claims["email"],
            name=google_claims["name"],
            profile_picture=None,
            is_active=is_active,
            role="user",
            suspended_until=suspended_until,
        )

    return factory


@pytest.fixture
def client_and_db(monkeypatch):
    db = MagicMock()

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    client = TestClient(app)

    try:
        yield client, db
    finally:
        client.close()


@pytest.fixture
def wallet_mock(monkeypatch):
    wallet = Mock()

    monkeypatch.setattr(
        google_user_service,
        "get_or_create_wallet",
        wallet,
    )

    return wallet


@pytest.fixture
def token_mocks(monkeypatch):
    create_access = Mock(
        return_value="test-access-token"
    )

    register_refresh = Mock(
        return_value="test-refresh-token"
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        create_access,
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        register_refresh,
    )

    return create_access, register_refresh


# ---------------------------------------------------------
# Google user service tests
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "lookup_path",
    ["existing_user", "concurrent_registration"],
)
def test_google_service_rejects_suspended_user(
    google_claims,
    make_user,
    wallet_mock,
    lookup_path,
):
    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            + timedelta(hours=1)
        )
    )

    db = MagicMock()

    if lookup_path == "existing_user":
        db.scalar.return_value = user

    else:
        db.scalar.side_effect = [
            None,
            None,
            user,
        ]

        db.flush.side_effect = IntegrityError(
            "INSERT INTO users",
            {},
            Exception("Concurrent user registration"),
        )

    with pytest.raises(SuspendedUserError):
        get_or_create_google_user(
            db,
            google_claims,
        )

    wallet_mock.assert_not_called()
    db.commit.assert_not_called()

    if lookup_path == "existing_user":
        db.add.assert_not_called()
        db.flush.assert_not_called()
        db.scalar.assert_called_once()

    else:
        db.begin_nested.assert_called_once()
        db.add.assert_called_once()
        db.flush.assert_called_once()

        assert db.scalar.call_count == 3


@pytest.mark.parametrize(
    "lookup_path",
    ["existing_user", "concurrent_registration"],
)
def test_google_service_allows_expired_suspension(
    google_claims,
    make_user,
    wallet_mock,
    lookup_path,
):
    expired_at = (
        datetime.now(timezone.utc)
        - timedelta(hours=1)
    )

    user = make_user(
        suspended_until=expired_at,
    )

    db = MagicMock()

    if lookup_path == "existing_user":
        db.scalar.return_value = user

    else:
        db.scalar.side_effect = [
            None,
            None,
            user,
        ]

        db.flush.side_effect = IntegrityError(
            "INSERT INTO users",
            {},
            Exception("Concurrent user registration"),
        )

    result, is_new_user = get_or_create_google_user(
        db,
        google_claims,
    )

    assert result is user
    assert is_new_user is False
    assert result.is_active is True
    assert result.suspended_until == expired_at

    wallet_mock.assert_called_once_with(
        db,
        user.id,
    )

    db.commit.assert_not_called()


@pytest.mark.parametrize(
    "suspension_state",
    ["none", "expired", "future"],
)
@pytest.mark.parametrize(
    "lookup_path",
    ["existing_user", "concurrent_registration"],
)
def test_google_service_rejects_inactive_user(
    google_claims,
    make_user,
    wallet_mock,
    suspension_state,
    lookup_path,
):
    now = datetime.now(timezone.utc)

    suspended_until = {
        "none": None,
        "expired": now - timedelta(hours=1),
        "future": now + timedelta(hours=1),
    }[suspension_state]

    user = make_user(
        is_active=False,
        suspended_until=suspended_until,
    )

    db = MagicMock()

    if lookup_path == "existing_user":
        db.scalar.return_value = user

    else:
        db.scalar.side_effect = [
            None,
            None,
            user,
        ]

        db.flush.side_effect = IntegrityError(
            "INSERT INTO users",
            {},
            Exception("Concurrent user registration"),
        )

    with pytest.raises(InactiveUserError):
        get_or_create_google_user(
            db,
            google_claims,
        )

    wallet_mock.assert_not_called()
    db.commit.assert_not_called()

    assert user.is_active is False


# ---------------------------------------------------------
# Google login API tests
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_google_login_rejects_suspended_user(
    client_and_db,
    monkeypatch,
    google_claims,
    make_user,
    wallet_mock,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            + timedelta(hours=1)
        )
    )

    db.scalar.return_value = user

    verify_google = Mock(
        return_value=google_claims
    )

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        verify_google,
    )

    response = client.post(
        "/api/v1/auth/google",
        json={
            "id_token": "mock-google-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 403

    assert response.json() == {
        "detail": expected_message(
            language,
            "auth.account_suspended",
        )
    }

    verify_google.assert_called_once()
    wallet_mock.assert_not_called()

    create_access.assert_not_called()
    register_refresh.assert_not_called()

    db.commit.assert_not_called()
    db.rollback.assert_called_once()
    db.refresh.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_google_login_allows_expired_suspension(
    client_and_db,
    monkeypatch,
    google_claims,
    make_user,
    wallet_mock,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    expired_at = (
        datetime.now(timezone.utc)
        - timedelta(hours=1)
    )

    user = make_user(
        suspended_until=expired_at,
    )

    db.scalar.return_value = user

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        Mock(return_value=google_claims),
    )

    response = client.post(
        "/api/v1/auth/google",
        json={
            "id_token": "mock-google-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["is_new_user"] is False

    assert body["message"] == expected_message(
        language,
        "auth.login_success",
    )

    assert body["user"]["id"] == str(user.id)

    assert body["tokens"]["access_token"] == (
        "test-access-token"
    )

    assert body["tokens"]["refresh_token"] == (
        "test-refresh-token"
    )

    assert body["tokens"]["token_type"] == "bearer"

    create_access.assert_called_once_with(
        user.id
    )

    register_refresh.assert_called_once_with(
        db,
        user.id,
    )

    wallet_mock.assert_called_once_with(
        db,
        user.id,
    )

    db.commit.assert_called_once()
    db.refresh.assert_called_once_with(user)
    db.rollback.assert_not_called()

    assert user.is_active is True
    assert user.suspended_until == expired_at


# ---------------------------------------------------------
# Refresh token API tests
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_refresh_rejects_suspended_user(
    client_and_db,
    monkeypatch,
    make_user,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            + timedelta(hours=1)
        )
    )

    token_id = uuid4()

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(
            return_value=(
                user.id,
                str(token_id),
            )
        ),
    )

    revoke = Mock(return_value=True)

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    response = client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": "mock-refresh-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 401

    assert response.json() == {
        "detail": expected_message(
            language,
            "auth.invalid_refresh_token",
        )
    }

    db.get.assert_called_once_with(
        User,
        user.id,
        with_for_update=True,
        populate_existing=True,
    )

    revoke.assert_not_called()
    create_access.assert_not_called()
    register_refresh.assert_not_called()

    db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_refresh_allows_expired_suspension(
    client_and_db,
    monkeypatch,
    make_user,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    expired_at = (
        datetime.now(timezone.utc)
        - timedelta(hours=1)
    )

    user = make_user(
        suspended_until=expired_at,
    )

    token_id = uuid4()

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(
            return_value=(
                user.id,
                str(token_id),
            )
        ),
    )

    revoke = Mock(return_value=True)

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    response = client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": "mock-refresh-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    body = response.json()

    assert body["access_token"] == (
        "test-access-token"
    )

    assert body["refresh_token"] == (
        "test-refresh-token"
    )

    assert body["token_type"] == "bearer"

    revoke.assert_called_once_with(
        db,
        token_id,
        "mock-refresh-token",
        rotation=True,
    )

    create_access.assert_called_once_with(
        user.id
    )

    register_refresh.assert_called_once_with(
        db,
        user.id,
    )

    db.commit.assert_called_once()
    db.rollback.assert_not_called()

    assert user.is_active is True
    assert user.suspended_until == expired_at


@pytest.mark.parametrize("language", LANGUAGES)
def test_refresh_rejects_inactive_user_with_expired_suspension(
    client_and_db,
    monkeypatch,
    make_user,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    user = make_user(
        is_active=False,
        suspended_until=(
            datetime.now(timezone.utc)
            - timedelta(hours=1)
        ),
    )

    token_id = uuid4()

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(
            return_value=(
                user.id,
                str(token_id),
            )
        ),
    )

    revoke = Mock(return_value=True)

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    response = client.post(
        "/api/v1/auth/refresh",
        json={
            "refresh_token": "mock-refresh-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 401

    assert response.json() == {
        "detail": expected_message(
            language,
            "auth.invalid_refresh_token",
        )
    }

    revoke.assert_not_called()
    create_access.assert_not_called()
    register_refresh.assert_not_called()

    db.commit.assert_not_called()

    assert user.is_active is False


# ---------------------------------------------------------
# Logout must remain available to suspended accounts
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_suspended_user_can_logout(
    client_and_db,
    monkeypatch,
    make_user,
    token_mocks,
    language,
):
    client, db = client_and_db

    create_access, register_refresh = token_mocks

    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            + timedelta(hours=1)
        )
    )

    token_id = uuid4()

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(
            return_value=(
                user.id,
                str(token_id),
            )
        ),
    )

    revoke = Mock(return_value=True)

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    response = client.post(
        "/api/v1/auth/logout",
        json={
            "refresh_token": "mock-refresh-token",
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    revoke.assert_called_once_with(
        db,
        token_id,
        "mock-refresh-token",
    )

    create_access.assert_not_called()
    register_refresh.assert_not_called()

    db.commit.assert_called_once()
    db.rollback.assert_not_called()
