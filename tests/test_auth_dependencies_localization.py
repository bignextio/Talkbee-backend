
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.core import dependencies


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
    "endpoint",
    [
        "/api/v1/auth/me",
        "/api/v1/profile",
    ],
)
@pytest.mark.parametrize(
    "scenario",
    [
        "missing_token",
        "invalid_token",
        "expired_token",
        "wrong_scheme",
    ],
)
def test_unauthorized_localization(
    client_and_db,
    monkeypatch,
    language,
    endpoint,
    scenario,
):
    client, db = client_and_db

    headers = {"Accept-Language": language}

    decoder = Mock()

    if scenario == "invalid_token":
        headers["Authorization"] = "Bearer invalid-token"
        decoder.side_effect = jwt.InvalidTokenError(
            "Invalid token"
        )

    elif scenario == "expired_token":
        headers["Authorization"] = "Bearer expired-token"
        decoder.side_effect = jwt.ExpiredSignatureError(
            "Expired token"
        )

    elif scenario == "wrong_scheme":
        headers["Authorization"] = "Basic invalid-token"

    monkeypatch.setattr(
        dependencies,
        "decode_access_token_claims",
        decoder,
    )

    response = client.get(
        endpoint,
        headers=headers,
    )

    assert response.status_code == 401

    assert response.json() == {
        "detail": expected_message(
            language,
            "auth.unauthorized",
        )
    }

    assert response.headers["WWW-Authenticate"] == "Bearer"

    db.get.assert_not_called()

    if scenario in ("missing_token", "wrong_scheme"):
        decoder.assert_not_called()
    else:
        decoder.assert_called_once()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario",
    ["missing_user", "inactive_user"],
)
def test_current_user_account_localization(
    client_and_db,
    monkeypatch,
    language,
    scenario,
):
    client, db = client_and_db

    user_id = uuid4()

    monkeypatch.setattr(
        dependencies,
        "decode_access_token_claims",
        Mock(return_value={"sub": str(user_id), "iat": 0, "ver": 0}),
    )

    if scenario == "missing_user":
        db.get.return_value = None
    else:
        db.get.return_value = SimpleNamespace(
            id=user_id,
            is_active=False,
            is_deletion_requested=False,
            deleted_at=None,
            scheduled_deletion_at=None,
            tokens_invalidated_at=None,
        )

    response = client.get(
        "/api/v1/auth/me",
        headers={
            "Authorization": "Bearer mock-token",
            "Accept-Language": language,
        },
    )

    assert response.status_code == (403 if scenario == "inactive_user" else 401)

    assert response.json() == {
        "detail": expected_message(
            language,
            "auth.account_inactive" if scenario == "inactive_user" else "auth.unauthorized",
        )
    }

    if scenario == "missing_user":
        assert response.headers["WWW-Authenticate"] == "Bearer"

    db.get.assert_called_once_with(
        dependencies.User,
        user_id,
    )

@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, expected_status, message_key",
    [
        ("success", 200, "profile.retrieved_success"),
        ("missing_user", 404, "common.user_not_found"),
        ("inactive_user", 403, "auth.account_inactive"),
    ],
)
def test_profile_response_localization(
    client_and_db,
    monkeypatch,
    language,
    scenario,
    expected_status,
    message_key,
):
    from datetime import datetime, timezone

    client, db = client_and_db

    user_id = uuid4()

    user = SimpleNamespace(
        id=user_id,
        email="user@example.test",
        name="Test User",
        profile_picture=None,
        is_active=scenario != "inactive_user",
        is_deletion_requested=False,
        deleted_at=None,
        scheduled_deletion_at=None,
        tokens_invalidated_at=None,
        suspended_until=None,
        created_at=datetime.now(timezone.utc),
        languages=[],
    )

    monkeypatch.setattr(
        dependencies,
        "decode_access_token_claims",
        Mock(return_value={"sub": str(user_id), "iat": 0, "ver": 0}),
    )

    db.get.return_value = (
        None if scenario == "missing_user" else user
    )

    response = client.get(
        "/api/v1/profile",
        headers={
            "Authorization": "Bearer mock-token",
            "Accept-Language": language,
        },
    )

    assert response.status_code == expected_status

    body = response.json()

    expected = expected_message(
        language,
        message_key,
    )

    if scenario == "success":
        assert body["message"] == expected
        assert body["data"]["id"] == str(user_id)
        assert body["data"]["email"] == user.email
        assert body["data"]["name"] == user.name
        assert body["data"]["profile_picture"] is None
        assert body["data"]["is_active"] is True
        assert "created_at" in body["data"]

    else:
        assert body == {"detail": expected}

    db.get.assert_called_once_with(
        dependencies.User,
        user_id,
    )

    db.commit.assert_not_called()
    db.delete.assert_not_called()

@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "service_name, dependency, message_key",
    [
        (
            "livekit_service",
            dependencies.get_livekit_service,
            "common.livekit_unavailable",
        ),
        (
            "presence_service",
            dependencies.get_presence_service,
            "common.presence_unavailable",
        ),
    ],
)
def test_unavailable_service_localization(
    language,
    service_name,
    dependency,
    message_key,
):
    from fastapi import Depends, FastAPI

    from app.core.exceptions import LocalizedHTTPException
    from app.core.exception_handlers import (
        localized_http_exception_handler,
    )

    test_app = FastAPI()

    test_app.add_exception_handler(
        LocalizedHTTPException,
        localized_http_exception_handler,
    )

    setattr(test_app.state, service_name, None)

    @test_app.get("/service")
    def service_endpoint(service=Depends(dependency)):
        return {"available": True}

    with TestClient(test_app) as client:
        response = client.get(
            "/service",
            headers={"Accept-Language": language},
        )

    assert response.status_code == 503

    assert response.json() == {
        "detail": expected_message(
            language,
            message_key,
        )
    }


@pytest.mark.parametrize(
    "service_name, dependency",
    [
        (
            "livekit_service",
            dependencies.get_livekit_service,
        ),
        (
            "presence_service",
            dependencies.get_presence_service,
        ),
    ],
)
def test_available_service_dependency(
    service_name,
    dependency,
):
    service = Mock()

    state = SimpleNamespace()
    setattr(state, service_name, service)

    request = SimpleNamespace(
        app=SimpleNamespace(state=state)
    )

    assert dependency(request) is service
