from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exceptions import LocalizedHTTPException
from app.core.exception_handlers import localized_http_exception_handler
from app.core.localization import load_translations
from app.services import host_availability_service
from app.services.presence_service import PresenceStorageUnavailable


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def mock_presence():
    presence = MagicMock()
    presence.get_available_host_ids = AsyncMock()
    return presence


@pytest.fixture
def client(mock_db, mock_presence):
    test_app = FastAPI()

    test_app.add_exception_handler(
        LocalizedHTTPException,
        localized_http_exception_handler,
    )

    @test_app.get("/test/invalid-sorting")
    async def invalid_sorting():
        return await host_availability_service.list_available_hosts(
            mock_db,
            mock_presence,
            sort_by="invalid",
        )

    @test_app.get("/test/invalid-pagination")
    async def invalid_pagination():
        return await host_availability_service.list_available_hosts(
            mock_db,
            mock_presence,
            limit=0,
        )

    @test_app.get("/test/availability-failure")
    async def availability_failure():
        return await host_availability_service.list_available_hosts(
            mock_db,
            mock_presence,
        )

    with TestClient(test_app) as test_client:
        yield test_client


def assert_localized_response(
    response,
    expected_status,
    message_key,
    language,
):
    translations = load_translations(language)

    assert message_key in translations

    expected_message = translations[message_key]

    assert response.status_code == expected_status
    assert response.json()["detail"] == expected_message
    assert expected_message.strip()
    assert expected_message != message_key

    if language != "en":
        english_message = load_translations("en")[message_key]

        assert expected_message != english_message


# =========================================================
# TEST 1: INVALID SORTING PARAMETERS
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_host_sorting(
    client,
    mock_db,
    mock_presence,
    language,
):
    response = client.get(
        "/test/invalid-sorting",
        headers={"Accept-Language": language},
    )

    assert_localized_response(
        response,
        422,
        "host.invalid_sorting",
        language,
    )

    mock_db.scalars.assert_not_called()
    mock_presence.get_available_host_ids.assert_not_awaited()


# =========================================================
# TEST 2: INVALID PAGINATION PARAMETERS
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_host_pagination(
    client,
    mock_db,
    mock_presence,
    language,
):
    response = client.get(
        "/test/invalid-pagination",
        headers={"Accept-Language": language},
    )

    assert_localized_response(
        response,
        422,
        "host.invalid_pagination",
        language,
    )

    mock_db.scalars.assert_not_called()
    mock_presence.get_available_host_ids.assert_not_awaited()


# =========================================================
# TEST 3: REDIS AVAILABILITY FAILURE
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_host_availability_failure(
    client,
    mock_presence,
    monkeypatch,
    language,
):
    host = SimpleNamespace(
        id=uuid4(),
        display_name="Test Host",
        profile_picture=None,
        audio_enabled=True,
        video_enabled=False,
        audio_coins_per_minute=10,
        video_coins_per_minute=None,
        is_active=True,
    )

    monkeypatch.setattr(
        host_availability_service,
        "_fetch_active_host_batch",
        lambda *_args, **_kwargs: [host],
    )

    mock_presence.get_available_host_ids.side_effect = (
        PresenceStorageUnavailable(
            "Simulated Redis availability failure"
        )
    )

    response = client.get(
        "/test/availability-failure",
        headers={"Accept-Language": language},
    )

    assert_localized_response(
        response,
        503,
        "host.availability_unavailable",
        language,
    )

    mock_presence.get_available_host_ids.assert_awaited_once_with(
        [host.id]
    )