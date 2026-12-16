
import pytest
from fastapi.testclient import TestClient
from datetime import datetime, timezone

from app.main import app
from app.core.localization import detect_language, translate


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_supported_languages(language):
    assert detect_language(language) == language


@pytest.mark.parametrize(
    "header, expected",
    [
        ("hi-IN", "hi"),
        ("en-US", "en"),
        ("fr", "en"),
        ("hi-IN,hi;q=0.9,en;q=0.8", "hi"),
        ("en;q=0.5,ta;q=0.9", "ta"),
    ],
)
def test_language_detection(header, expected):
    assert detect_language(header) == expected


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_translation(language):
    message = translate("auth.login_success", language)

    assert isinstance(message, str)
    assert message.strip()


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_refresh_token_localization(language):
    client = TestClient(app)

    response = client.post(
        "/api/v1/auth/refresh",
        headers={"Accept-Language": language},
        json={"refresh_token": "invalid-test-token"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == translate(
        "auth.invalid_refresh_token",
        language,
    )
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.localization import detect_language, translate
from app.core.database import get_db
from app.core.security import create_access_token
from app.models.user import User


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_supported_languages(language):
    assert detect_language(language) == language


@pytest.mark.parametrize(
    "header, expected",
    [
        ("hi-IN", "hi"),
        ("en-US", "en"),
        ("fr", "en"),
        ("hi-IN,hi;q=0.9,en;q=0.8", "hi"),
        ("en;q=0.5,ta;q=0.9", "ta"),
    ],
)
def test_language_detection(header, expected):
    assert detect_language(header) == expected


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_translation(language):
    message = translate("auth.login_success", language)

    assert isinstance(message, str)
    assert message.strip()


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_refresh_token_localization(language):
    client = TestClient(app)

    response = client.post(
        "/api/v1/auth/refresh",
        headers={"Accept-Language": language},
        json={"refresh_token": "invalid-test-token"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == translate(
        "auth.invalid_refresh_token",
        language,
    )


@pytest.fixture
def language_api():
    db = MagicMock()
    db.scalar.return_value = None

    user = User(
        id=uuid4(),
        email="language-test@example.com",
        is_active=True,
        preferred_language="en",
        created_at=datetime.now(timezone.utc),
    )

    db.get.return_value = user

    token = create_access_token(user.id)

    app.dependency_overrides[get_db] = lambda: db

    try:
        headers = {
            "Authorization": f"Bearer {token}"
        }

        yield TestClient(app), db, user, headers

    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_update_preferred_language(language_api, language):
    client, db, user, headers = language_api

    response = client.patch(
        "/api/v1/auth/me/language",
        headers={
            **headers,
            "Accept-Language": language,
        },
        json={"preferred_language": language},
    )

    assert response.status_code == 200
    assert response.json()["preferred_language"] == language
    assert response.json()["message"] == translate(
        "auth.language_updated",
        language,
    )

    assert user.preferred_language == language
    db.commit.assert_called_once()


def test_unsupported_preferred_language(language_api):
    client, db, user, headers = language_api

    response = client.patch(
        "/api/v1/auth/me/language",
        headers={
            **headers,
            "Accept-Language": "hi",
        },
        json={"preferred_language": "fr"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == translate(
        "auth.unsupported_language",
        "hi",
    )

    assert user.preferred_language == "en"
    db.commit.assert_not_called()


def test_update_language_without_authentication(language_api):
    client, db, user, headers = language_api

    response = client.patch(
        "/api/v1/auth/me/language",
        json={"preferred_language": "ml"},
    )

    assert response.status_code == 401
    db.commit.assert_not_called()


def test_get_preferred_language(language_api):
    from datetime import datetime, timezone

    client, db, user, headers = language_api

    user.preferred_language = "ml"
    user.created_at = datetime.now(timezone.utc)

    # The account has no wallet or host profile.
    db.scalar.return_value = None

    response = client.get(
        "/api/v1/auth/me",
        headers=headers,
    )

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["preferred_language"] == "ml"
    assert data["wallet"] is None
    assert data["host"] is None
