import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.services import google_auth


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
def client(monkeypatch):
    db = Mock()

    monkeypatch.setenv(
        "GOOGLE_CLIENT_ID",
        "test-google-client-id",
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    with_client = TestClient(app)

    try:
        yield with_client
    finally:
        with_client.close()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, message_key",
    [
        (
            "invalid_token",
            "auth.invalid_google_token",
        ),
        (
            "unverified_email",
            "auth.google_email_not_verified",
        ),
        (
            "missing_google_id",
            "auth.google_user_info_missing",
        ),
        (
            "missing_email",
            "auth.google_user_info_missing",
        ),
    ],
)
def test_google_verification_localization(
    client,
    monkeypatch,
    language,
    scenario,
    message_key,
):
    payload = {
        "sub": "test-google-subject",
        "email": "user@example.test",
        "email_verified": True,
        "name": "Test User",
    }

    if scenario == "invalid_token":
        verifier = Mock(
            side_effect=ValueError("Invalid test token")
        )
    else:
        if scenario == "unverified_email":
            payload["email_verified"] = False

        elif scenario == "missing_google_id":
            payload.pop("sub")

        elif scenario == "missing_email":
            payload.pop("email")

        verifier = Mock(return_value=payload)

    monkeypatch.setattr(
        google_auth.id_token,
        "verify_oauth2_token",
        verifier,
    )

    response = client.post(
        "/api/v1/auth/google",
        json={"id_token": "mock-google-token"},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 401

    assert response.json() == {
        "detail": expected_message(
            language,
            message_key,
        )
    }

    verifier.assert_called_once()

@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, expected_status, message_key",
    [
        ("login", 200, "auth.login_success"),
        ("registration", 201, "auth.registration_success"),
        ("conflict", 409, "auth.account_exists"),
        ("inactive", 403, "auth.account_inactive"),
        ("internal_error", 500, "auth.google_auth_failed"),
    ],
)
def test_google_auth_response_localization(
    client,
    monkeypatch,
    language,
    scenario,
    expected_status,
    message_key,
):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.api.routes import auth

    db = Mock()

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    user = SimpleNamespace(
        id=uuid4(),
        google_id="test-google-subject",
        email="user@example.test",
        name="Test User",
        profile_picture=None,
        is_active=True,
    )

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

    if scenario == "conflict":
        user_service = Mock(
            side_effect=auth.GoogleAccountConflictError(
                "Test account conflict"
            )
        )

    elif scenario == "inactive":
        user_service = Mock(
            side_effect=auth.InactiveUserError(
                "Test inactive account"
            )
        )

    elif scenario == "internal_error":
        user_service = Mock(
            side_effect=RuntimeError("Test internal error")
        )

    else:
        user_service = Mock(
            return_value=(
                user,
                scenario == "registration",
            )
        )

    monkeypatch.setattr(
        auth,
        "get_or_create_google_user",
        user_service,
    )

    referral_code_service = Mock()

    monkeypatch.setattr(
        auth,
        "get_or_create_referral_code",
        referral_code_service,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        Mock(return_value="mock-access-token"),
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        Mock(return_value="mock-refresh-token"),
    )

    response = client.post(
        "/api/v1/auth/google",
        json={"id_token": "mock-google-token"},
        headers={"Accept-Language": language},
    )

    assert response.status_code == expected_status

    body = response.json()

    expected = expected_message(
        language,
        message_key,
    )

    if expected_status in (200, 201):
        assert body["message"] == expected
        assert body["success"] is True
        assert body["is_new_user"] == (
            scenario == "registration"
        )

        assert body["user"]["id"] == str(user.id)
        assert body["tokens"]["access_token"] == (
            "mock-access-token"
        )
        assert body["tokens"]["refresh_token"] == (
            "mock-refresh-token"
        )
        assert body["tokens"]["token_type"] == "bearer"
        assert body["tokens"]["expires_in"] == 900

        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(user)
        db.rollback.assert_not_called()

        if scenario == "registration":
            referral_code_service.assert_called_once_with(
                db,
                user.id,
            )
        else:
            referral_code_service.assert_not_called()

    else:
        assert body == {"detail": expected}

        db.rollback.assert_called_once()
        db.commit.assert_not_called()
