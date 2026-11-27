import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.core.dependencies import get_current_user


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
def client_user_db(monkeypatch):
    db = Mock()

    user = SimpleNamespace(
        id=uuid4(),
        preferred_language="en",
        is_active=True,
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: user,
    )

    client = TestClient(app)

    try:
        yield client, user, db
    finally:
        client.close()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, expected_status, message_key",
    [
        ("success", 200, "auth.language_updated"),
        ("unsupported", 422, "auth.unsupported_language"),
        ("database_error", 500, "common.internal_error"),
    ],
)
def test_language_update_localization(
    client_user_db,
    language,
    scenario,
    expected_status,
    message_key,
):
    client, user, db = client_user_db

    selected_language = (
        "fr" if scenario == "unsupported" else "ml"
    )

    if scenario == "database_error":
        db.commit.side_effect = RuntimeError(
            "Test database failure"
        )

    response = client.patch(
        "/api/v1/auth/me/language",
        json={
            "preferred_language": selected_language,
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

    if scenario == "success":
        assert response.json() == {
            "message": expected,
            "preferred_language": selected_language,
        }

        assert user.preferred_language == selected_language

        db.add.assert_called_once_with(user)
        db.commit.assert_called_once()
        db.refresh.assert_called_once_with(user)
        db.rollback.assert_not_called()

    elif scenario == "unsupported":
        assert response.json() == {
            "detail": expected,
        }

        assert user.preferred_language == "en"

        db.add.assert_not_called()
        db.commit.assert_not_called()
        db.rollback.assert_not_called()

    else:
        assert response.json() == {
            "detail": expected,
        }

        db.commit.assert_called_once()
        db.rollback.assert_called_once()
        db.refresh.assert_not_called()


@pytest.mark.parametrize("selected_language", LANGUAGES)
def test_all_supported_language_preferences(
    client_user_db,
    selected_language,
):
    client, user, db = client_user_db

    response = client.patch(
        "/api/v1/auth/me/language",
        json={
            "preferred_language": selected_language,
        },
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 200

    assert response.json() == {
        "message": expected_message(
            "en",
            "auth.language_updated",
        ),
        "preferred_language": selected_language,
    }

    assert user.preferred_language == selected_language

    db.commit.assert_called_once()
