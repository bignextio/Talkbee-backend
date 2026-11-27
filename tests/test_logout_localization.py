import json
from pathlib import Path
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
        ("success", 200, "auth.logout_success"),
        ("invalid_token", 401, "auth.invalid_refresh_token"),
        ("expired_token", 401, "auth.invalid_refresh_token"),
        ("revoked_token", 401, "auth.invalid_refresh_token"),
        ("internal_error", 500, "auth.logout_failed"),
        ("commit_failure", 500, "auth.logout_failed"),
    ],
)
def test_logout_localization(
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

    revoke = Mock(
        return_value=scenario != "revoked_token"
    )

    if scenario == "internal_error":
        revoke.side_effect = RuntimeError(
            "Test logout failure"
        )

    if scenario == "commit_failure":
        db.commit.side_effect = RuntimeError(
            "Test database commit failure"
        )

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

    assert response.status_code == expected_status

    expected = expected_message(
        language,
        message_key,
    )

    decoder.assert_called_once_with(
        "mock-refresh-token"
    )

    if scenario == "success":
        assert response.json() == {
            "message": expected,
        }

        db.commit.assert_called_once()
        db.rollback.assert_not_called()

    else:
        assert response.json() == {
            "detail": expected,
        }

        if scenario == "commit_failure":
            db.commit.assert_called_once()
        else:
            db.commit.assert_not_called()

        if scenario in (
            "revoked_token",
            "internal_error",
            "commit_failure",
        ):
            db.rollback.assert_called_once()
        else:
            db.rollback.assert_not_called()

    if scenario in ("invalid_token", "expired_token"):
        revoke.assert_not_called()
    else:
        revoke.assert_called_once_with(
            db,
            token_id,
            "mock-refresh-token",
        )
