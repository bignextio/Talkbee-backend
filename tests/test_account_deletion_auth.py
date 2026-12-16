
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.api.routes import auth
from app.core.database import get_db
from app.core.localization import translate
from app.models.user import User


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]


@pytest.fixture
def db():
    return Mock()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    test_client = TestClient(app)

    try:
        yield test_client
    finally:
        test_client.close()


@pytest.fixture
def user():
    return User(
        id=uuid4(),
        google_id="account-deletion-google-test",
        email="deletion-auth@example.test",
        name="Account Deletion Test",
        profile_picture=None,
        is_active=True,
        is_deletion_requested=False,
        suspended_until=None,
        deleted_at=None,
    )


def set_account_state(user, scenario):
    now = datetime.now(timezone.utc)

    if scenario == "pending":
        user.is_deletion_requested = True
        user.deletion_requested_at = now
        user.scheduled_deletion_at = (
            now + timedelta(days=30)
        )

    elif scenario == "expired":
        user.is_deletion_requested = True
        user.deletion_requested_at = (
            now - timedelta(days=31)
        )
        user.scheduled_deletion_at = (
            now - timedelta(days=1)
        )

    elif scenario == "deleted":
        user.is_deletion_requested = False
        user.is_active = False
        user.deleted_at = now


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, message_key",
    [
        ("pending", "account_deletion.pending"),
        ("expired", "account_deletion.recovery_expired"),
        ("deleted", "account_deletion.already_deleted"),
    ],
)
def test_google_login_blocks_deleted_accounts(
    client,
    db,
    user,
    monkeypatch,
    language,
    scenario,
    message_key,
):
    set_account_state(user, scenario)

    db.scalar.return_value = user

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        Mock(return_value={
            "google_id": user.google_id,
            "email": user.email,
            "name": user.name,
            "profile_picture": None,
        }),
    )

    access_token = Mock()
    refresh_token = Mock()
    wallet = Mock()

    monkeypatch.setattr(
        auth,
        "create_access_token",
        access_token,
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        refresh_token,
    )

    monkeypatch.setattr(
        "app.services.google_user_service.get_or_create_wallet",
        wallet,
    )

    response = client.post(
        "/api/v1/auth/google",
        json={"id_token": "mock-google-token"},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 403

    assert response.json() == {
        "detail": translate(message_key, language)
    }

    access_token.assert_not_called()
    refresh_token.assert_not_called()
    wallet.assert_not_called()

    db.commit.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario",
    ["pending", "expired", "deleted"],
)
def test_refresh_blocks_deleted_accounts(
    client,
    db,
    user,
    monkeypatch,
    language,
    scenario,
):
    set_account_state(user, scenario)

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(return_value=(
            user.id,
            str(uuid4()),
        )),
    )

    revoke = Mock()
    register = Mock()
    access_token = Mock()

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        register,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        access_token,
    )

    response = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": "mock-refresh-token"},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 401

    assert response.json() == {
        "detail": translate(
            "auth.invalid_refresh_token",
            language,
        )
    }

    db.get.assert_called_once_with(
        User,
        user.id,
        with_for_update=True,
        populate_existing=True,
    )

    revoke.assert_not_called()
    register.assert_not_called()
    access_token.assert_not_called()

    db.commit.assert_not_called()
    db.rollback.assert_called_once()


def test_recovered_user_can_login(
    client,
    db,
    user,
    monkeypatch,
):
    user.tokens_invalidated_at = datetime.now(
        timezone.utc
    ) - timedelta(minutes=5)

    db.scalar.return_value = user

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        Mock(return_value={
            "google_id": user.google_id,
            "email": user.email,
            "name": user.name,
            "profile_picture": None,
        }),
    )

    monkeypatch.setattr(
        "app.services.google_user_service.get_or_create_wallet",
        Mock(),
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        Mock(return_value="new-access-token"),
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        Mock(return_value="new-refresh-token"),
    )

    response = client.post(
        "/api/v1/auth/google",
        json={"id_token": "mock-google-token"},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["is_new_user"] is False

    assert body["tokens"]["access_token"] == (
        "new-access-token"
    )

    assert body["tokens"]["refresh_token"] == (
        "new-refresh-token"
    )

    db.commit.assert_called_once()
    db.rollback.assert_not_called()


def test_recovered_user_cannot_use_revoked_refresh_token(
    client,
    db,
    user,
    monkeypatch,
):
    user.tokens_invalidated_at = datetime.now(
        timezone.utc
    )

    db.get.return_value = user

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        Mock(return_value=(
            user.id,
            str(uuid4()),
        )),
    )

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        Mock(return_value=False),
    )

    register = Mock()
    access_token = Mock()

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        register,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        access_token,
    )

    response = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": "old-refresh-token"},
    )

    assert response.status_code == 401

    register.assert_not_called()
    access_token.assert_not_called()

    db.commit.assert_not_called()
    db.rollback.assert_called_once()
