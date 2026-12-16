from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import load_translations


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

BASE_URL = "/api/v1/hosts"


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def mock_user():
    return SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )


@pytest.fixture
def client(mock_db, mock_user):
    previous_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: mock_user

    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def assert_localized_response(
    response,
    expected_status,
    message_key,
    language,
    **params,
):
    translations = load_translations(language)

    assert message_key in translations

    expected_message = translations[message_key]

    if params:
        expected_message = expected_message.format(**params)

    assert response.status_code == expected_status
    assert response.json()["detail"] == expected_message
    assert expected_message.strip()
    assert expected_message != message_key

    if language != "en":
        english_message = load_translations("en")[message_key]

        if params:
            english_message = english_message.format(**params)

        assert expected_message != english_message


# =========================================================
# TEST 1: DUPLICATE HOST PROFILE
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_duplicate_host_profile(client, mock_db, language):
    mock_db.scalar.return_value = SimpleNamespace(id=uuid4())

    response = client.post(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
        json={
            "display_name": "Test Host",
            "audio_enabled": True,
            "video_enabled": False,
        },
    )

    assert_localized_response(
        response,
        409,
        "host.profile_exists",
        language,
    )

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 2: HOST CREATION DATABASE CONSTRAINT ERROR
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_host_creation_constraint_error(client, mock_db, language):
    mock_db.scalar.return_value = None

    mock_db.commit.side_effect = IntegrityError(
        "INSERT INTO hosts",
        {},
        Exception("Simulated database constraint violation"),
    )

    response = client.post(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
        json={
            "display_name": "Test Host",
            "audio_enabled": True,
            "video_enabled": False,
        },
    )

    assert_localized_response(
        response,
        409,
        "host.creation_failed",
        language,
    )

    mock_db.rollback.assert_called_once()


# =========================================================
# TEST 3: GET MISSING HOST PROFILE
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_get_missing_host_profile(client, mock_db, language):
    mock_db.scalar.return_value = None

    response = client.get(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
    )

    assert_localized_response(
        response,
        404,
        "host.profile_not_found",
        language,
    )


# =========================================================
# TEST 4: UPDATE MISSING HOST PROFILE
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_update_missing_host_profile(client, mock_db, language):
    mock_db.scalar.return_value = None

    response = client.patch(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
        json={"display_name": "Updated Host"},
    )

    assert_localized_response(
        response,
        404,
        "host.profile_not_found",
        language,
    )

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 5: NULL MEDIA FIELD
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_null_media_field(client, mock_db, language):
    mock_db.scalar.return_value = SimpleNamespace(
        id=uuid4(),
        audio_enabled=True,
        video_enabled=False,
        is_active=False,
    )

    response = client.patch(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
        json={"audio_enabled": None},
    )

    assert_localized_response(
        response,
        422,
        "validation.field_not_null",
        language,
        field="audio_enabled",
    )

    assert "audio_enabled" in response.json()["detail"]

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 6: ACTIVE HOST WITHOUT ENABLED MEDIA
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_active_host_requires_media(client, mock_db, language):
    mock_db.scalar.return_value = SimpleNamespace(
        id=uuid4(),
        audio_enabled=True,
        video_enabled=False,
        is_active=True,
    )

    response = client.patch(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
        json={
            "audio_enabled": False,
            "video_enabled": False,
        },
    )

    assert_localized_response(
        response,
        422,
        "host.media_required",
        language,
    )

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 7: ACTIVATE MISSING HOST PROFILE
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_activate_missing_host_profile(client, mock_db, language):
    mock_db.scalar.return_value = None

    response = client.patch(
        f"{BASE_URL}/me/activation",
        headers={"Accept-Language": language},
        json={"is_active": True},
    )

    assert_localized_response(
        response,
        404,
        "host.profile_not_found",
        language,
    )

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 8: ACTIVATE HOST WITHOUT ENABLED MEDIA
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_activate_host_without_media(client, mock_db, language):
    mock_db.scalar.return_value = SimpleNamespace(
        id=uuid4(),
        audio_enabled=False,
        video_enabled=False,
        is_active=False,
    )

    response = client.patch(
        f"{BASE_URL}/me/activation",
        headers={"Accept-Language": language},
        json={"is_active": True},
    )

    assert_localized_response(
        response,
        422,
        "host.media_required_online",
        language,
    )

    mock_db.commit.assert_not_called()


# =========================================================
# TEST 9: PUBLIC HOST PROFILE NOT FOUND
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_public_host_not_found(client, mock_db, language):
    mock_db.scalar.return_value = None

    response = client.get(
        f"{BASE_URL}/{uuid4()}",
        headers={"Accept-Language": language},
    )

    assert_localized_response(
        response,
        404,
        "host.not_found",
        language,
    )