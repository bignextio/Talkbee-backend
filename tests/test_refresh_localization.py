import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.api.routes import auth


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
def client_and_db(monkeypatch):
    db = Mock()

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


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, expected_status, message_key",
    [
        ("invalid_token", 401, "auth.invalid_refresh_token"),
        ("expired_token", 401, "auth.invalid_refresh_token"),
        ("missing_user", 401, "auth.invalid_refresh_token"),
        ("inactive_user", 401, "auth.invalid_refresh_token"),
        ("pending_deletion", 401, "auth.invalid_refresh_token"),
        ("recovery_expired", 401, "auth.invalid_refresh_token"),
        ("deleted_account", 401, "auth.invalid_refresh_token"),
        ("revoked_token", 401, "auth.invalid_refresh_token"),
        ("internal_error", 500, "auth.refresh_failed"),
        ("success", 200, None),
    ],
)
def test_refresh_localization(
    client_and_db,
    monkeypatch,
    language,
    scenario,
    expected_status,
    message_key,
):
    client, db = client_and_db

    user_id = uuid4()
    token_id = uuid4()

    decoder = Mock(
        return_value=(user_id, str(token_id))
    )

    if scenario == "invalid_token":
        decoder.side_effect = jwt.InvalidTokenError(
            "Invalid test token"
        )

    elif scenario == "expired_token":
        decoder.side_effect = jwt.ExpiredSignatureError(
            "Expired test token"
        )

    monkeypatch.setattr(
        auth,
        "decode_refresh_token",
        decoder,
    )

    now = datetime.now(timezone.utc)

    db.get.return_value = (
        None
        if scenario == "missing_user"
        else SimpleNamespace(
            id=user_id,
            is_active=scenario not in (
                "inactive_user", "deleted_account"
            ),
            suspended_until=None,
            is_deletion_requested=scenario in (
                "pending_deletion", "recovery_expired"
            ),
            deletion_requested_at=(
                now - timedelta(days=1)
                if scenario == "pending_deletion"
                else now - timedelta(days=31)
                if scenario in ("recovery_expired", "deleted_account")
                else None
            ),
            scheduled_deletion_at=(
                now + timedelta(days=29)
                if scenario == "pending_deletion"
                else now - timedelta(days=1)
                if scenario in ("recovery_expired", "deleted_account")
                else None
            ),
            deleted_at=(
                now if scenario == "deleted_account" else None
            ),
            tokens_invalidated_at=(
                now - timedelta(days=1)
                if scenario == "pending_deletion"
                else now - timedelta(days=31)
                if scenario in ("recovery_expired", "deleted_account")
                else None
            ),
        )
    )

    revoke = Mock(
        return_value=scenario != "revoked_token"
    )

    if scenario == "internal_error":
        revoke.side_effect = RuntimeError(
            "Test refresh failure"
        )

    monkeypatch.setattr(
        auth,
        "revoke_refresh_token",
        revoke,
    )

    register = Mock(
        return_value="new-refresh-token"
    )

    create_access = Mock(
        return_value="new-access-token"
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        register,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        create_access,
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

    assert response.status_code == expected_status

    if scenario == "success":
        body = response.json()

        assert body["access_token"] == "new-access-token"
        assert body["refresh_token"] == "new-refresh-token"
        assert body["token_type"] == "bearer"

        revoke.assert_called_once_with(
            db,
            token_id,
            "mock-refresh-token",
            rotation=True,
        )

        register.assert_called_once_with(db, user_id)
        create_access.assert_called_once_with(user_id)

        db.commit.assert_called_once()
        db.rollback.assert_not_called()

    else:
        assert response.json() == {
            "detail": expected_message(
                language,
                message_key,
            )
        }

        db.commit.assert_not_called()
        register.assert_not_called()
        create_access.assert_not_called()

        if scenario in (
            "missing_user",
            "inactive_user",
            "pending_deletion",
            "recovery_expired",
            "deleted_account",
            "revoked_token",
            "internal_error",
        ):
            db.rollback.assert_called_once()
        else:
            db.rollback.assert_not_called()

        if scenario in (
            "invalid_token",
            "expired_token",
            "missing_user",
            "inactive_user",
            "pending_deletion",
            "recovery_expired",
            "deleted_account",
        ):
            revoke.assert_not_called()

        if scenario in ("invalid_token", "expired_token"):
            db.get.assert_not_called()
