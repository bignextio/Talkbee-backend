
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    get_presence_service,
)
from app.core.localization import load_translations, translate
from app.main import app
from app.services.presence_service import (
    PresenceConflict,
    PresenceStorageUnavailable,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

TICKET_URL = "/api/v1/hosts/me/presence/ws-ticket"
PRESENCE_URL = "/api/v1/hosts/me/presence"
AVAILABILITY_URL = "/api/v1/hosts/me/availability"


@pytest.fixture
def presence_context():
    """Mock authentication, database and Redis presence services."""

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        tokens_invalidated_at=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host = SimpleNamespace(
        id=uuid4(),
        user_id=user.id,
        is_active=True,
    )

    db = MagicMock()
    db.scalar.return_value = host

    presence = MagicMock()

    presence.ticket_ttl_seconds = 60

    presence.create_websocket_ticket = AsyncMock(
        return_value="a" * 64
    )

    presence.get_host_presence = AsyncMock(
        return_value={
            "status": "available",
            "accepting_calls": True,
            "current_call_id": None,
        }
    )

    presence.set_host_availability = AsyncMock(
        return_value={
            "status": "available",
            "accepting_calls": True,
            "current_call_id": None,
        }
    )

    previous_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_presence_service] = lambda: presence

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            user=user,
            host=host,
            db=db,
            presence=presence,
        )
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def assert_localized_message(
    response,
    expected_status,
    message_key,
    language,
    response_field="detail",
    **params,
):
    """Verify status code and localized response text."""

    assert response.status_code == expected_status

    translations = load_translations(language)

    assert message_key in translations
    assert translations[message_key].strip()

    actual_message = response.json()[response_field]

    expected_message = translate(
        message_key,
        language,
        **params,
    )

    assert actual_message == expected_message
    assert actual_message.strip()
    assert actual_message != message_key

    if language != "en":
        english_message = translate(
            message_key,
            "en",
            **params,
        )

        assert actual_message != english_message


# ---------------------------------------------------------
# SUCCESS RESPONSE LOCALIZATION
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_websocket_ticket_success_localization(
    presence_context,
    language,
):
    response = presence_context.client.post(
        TICKET_URL,
        headers={"Accept-Language": language},
    )

    assert_localized_message(
        response,
        201,
        "host.websocket_ticket_created",
        language,
        response_field="message",
    )

    body = response.json()

    assert body["success"] is True
    assert body["data"]["ticket"] == "a" * 64
    assert body["data"]["expires_in"] == 60
    assert body["data"]["websocket_path"] == "/api/v1/ws/host"

    presence_context.presence.create_websocket_ticket.assert_awaited_once_with(
        presence_context.user.id,
        tokens_invalidated_at=None,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_host_presence_success_localization(
    presence_context,
    language,
):
    response = presence_context.client.get(
        PRESENCE_URL,
        headers={"Accept-Language": language},
    )

    assert_localized_message(
        response,
        200,
        "host.presence_retrieved_success",
        language,
        response_field="message",
    )

    body = response.json()

    assert body["success"] is True
    assert body["data"]["status"] == "available"
    assert body["data"]["accepting_calls"] is True
    assert body["data"]["current_call_id"] is None

    presence_context.presence.get_host_presence.assert_awaited_once_with(
        presence_context.host.id,
        user_id=presence_context.user.id,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_host_availability_success_localization(
    presence_context,
    language,
):
    response = presence_context.client.patch(
        AVAILABILITY_URL,
        headers={"Accept-Language": language},
        json={"accepting_calls": True},
    )

    assert_localized_message(
        response,
        200,
        "host.availability_updated_success",
        language,
        response_field="message",
    )

    body = response.json()

    assert body["success"] is True
    assert body["data"]["status"] == "available"
    assert body["data"]["accepting_calls"] is True
    assert body["data"]["current_call_id"] is None

    presence_context.presence.set_host_availability.assert_awaited_once_with(
        presence_context.host.id,
        True,
        user_id=presence_context.user.id,
    )


# ---------------------------------------------------------
# ERROR RESPONSE LOCALIZATION
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_host_profile_not_found_localization(
    presence_context,
    language,
):
    presence_context.db.scalar.return_value = None

    response = presence_context.client.get(
        PRESENCE_URL,
        headers={"Accept-Language": language},
    )

    assert_localized_message(
        response,
        404,
        "host.profile_not_found_for_account",
        language,
    )

    presence_context.presence.get_host_presence.assert_not_awaited()


@pytest.mark.parametrize("language", LANGUAGES)
def test_inactive_host_localization(
    presence_context,
    language,
):
    presence_context.host.is_active = False

    response = presence_context.client.get(
        PRESENCE_URL,
        headers={"Accept-Language": language},
    )

    assert_localized_message(
        response,
        403,
        "host.account_inactive",
        language,
    )

    presence_context.presence.get_host_presence.assert_not_awaited()


@pytest.mark.parametrize("language", LANGUAGES)
def test_presence_conflict_localization(
    presence_context,
    language,
):
    presence_context.presence.set_host_availability.side_effect = (
        PresenceConflict(
            "Host is busy or unavailable",
            message_key="presence.host_busy_or_unavailable",
        )
    )

    response = presence_context.client.patch(
        AVAILABILITY_URL,
        headers={"Accept-Language": language},
        json={"accepting_calls": True},
    )

    assert_localized_message(
        response,
        409,
        "presence.host_busy_or_unavailable",
        language,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_presence_service_unavailable_localization(
    presence_context,
    language,
):
    presence_context.presence.get_host_presence.side_effect = (
        PresenceStorageUnavailable(
            "Simulated Redis connection failure"
        )
    )

    response = presence_context.client.get(
        PRESENCE_URL,
        headers={"Accept-Language": language},
    )

    assert_localized_message(
        response,
        503,
        "common.presence_unavailable",
        language,
    )

    assert "Simulated Redis connection failure" not in response.text


# ---------------------------------------------------------
# DYNAMIC PARAMETER LOCALIZATION
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_dynamic_operation_localization(
    presence_context,
    language,
):
    presence_context.presence.set_host_availability.side_effect = (
        PresenceConflict(
            "Call does not own the host reservation",
            message_key="presence.operation_not_owned",
            message_params={
                "operation": "reservation",
            },
        )
    )

    response = presence_context.client.patch(
        AVAILABILITY_URL,
        headers={"Accept-Language": language},
        json={"accepting_calls": True},
    )

    assert_localized_message(
        response,
        409,
        "presence.operation_not_owned",
        language,
        operation="reservation",
    )

    translated_operation = load_translations(language)[
        "presence.operation.reservation"
    ]

    assert translated_operation in response.json()["detail"]

    if language != "en":
        assert "reservation" not in response.json()["detail"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_dynamic_call_status_localization(
    presence_context,
    language,
):
    presence_context.presence.set_host_availability.side_effect = (
        PresenceConflict(
            "Call state 'accepted' does not allow this operation",
            message_key="presence.invalid_call_state",
            message_params={
                "status": "accepted",
            },
        )
    )

    response = presence_context.client.patch(
        AVAILABILITY_URL,
        headers={"Accept-Language": language},
        json={"accepting_calls": True},
    )

    assert_localized_message(
        response,
        409,
        "presence.invalid_call_state",
        language,
        status="accepted",
    )

    translated_status = load_translations(language)[
        "call.status.accepted"
    ]

    assert translated_status in response.json()["detail"]

    if language != "en":
        assert "accepted" not in response.json()["detail"]


def test_websocket_ticket_with_existing_authentication_cutoff(
    presence_context,
):
    from datetime import datetime, timezone

    env = presence_context
    cutoff = datetime.now(timezone.utc)

    env.user.tokens_invalidated_at = cutoff

    response = env.client.post(
        TICKET_URL,
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 201

    env.presence.create_websocket_ticket.assert_awaited_once_with(
        env.user.id,
        tokens_invalidated_at=cutoff,
    )


@pytest.mark.parametrize("existing_cutoff", [False, True])
def test_websocket_ticket_preserves_authentication_snapshot(
    presence_context,
    monkeypatch,
    existing_cutoff,
):
    from datetime import datetime, timedelta, timezone
    from app.api.routes import host_presence

    env = presence_context

    changed_cutoff = datetime.now(timezone.utc)

    original_cutoff = (
        changed_cutoff - timedelta(days=1)
        if existing_cutoff
        else None
    )

    env.user.tokens_invalidated_at = original_cutoff

    original_owned_host = host_presence._owned_host

    def owned_host_with_changed_cutoff(db, user_id):
        host = original_owned_host(db, user_id)

        env.user.tokens_invalidated_at = changed_cutoff

        return host

    monkeypatch.setattr(
        host_presence,
        "_owned_host",
        owned_host_with_changed_cutoff,
    )

    response = env.client.post(
        TICKET_URL,
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 201

    assert env.user.tokens_invalidated_at == changed_cutoff

    env.presence.create_websocket_ticket.assert_awaited_once_with(
        env.user.id,
        tokens_invalidated_at=original_cutoff,
    )
