"""Localization tests for call and incoming call APIs."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.routes import host_calls
from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    get_livekit_service,
    get_presence_service,
)
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import load_translations, translate
from app.main import app
from app.services import call_service


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

CALL_ID = "22222222-2222-4222-8222-222222222222"
HOST_ID = "11111111-1111-4111-8111-111111111111"
CALLER_ID = "33333333-3333-4333-8333-333333333333"

ROOM_NAME = f"talkbee_{CALL_ID}"

CALLS_ENDPOINT = "/api/v1/calls"
INCOMING_ENDPOINT = "/api/v1/hosts/me/calls/incoming"

CREATED_AT = "2026-11-18T10:30:00Z"
EXPIRES_AT = "2026-11-18T10:30:30Z"
ENDED_AT = "2026-11-18T10:35:25Z"
TOKEN_EXPIRES_AT = "2026-11-18T10:40:00Z"


@pytest.fixture
def call_environment():
    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        name="Test User",
    )

    db = MagicMock()
    presence = MagicMock()
    livekit = MagicMock()

    original_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_presence_service] = lambda: presence
    app.dependency_overrides[get_livekit_service] = lambda: livekit

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            user=user,
            db=db,
            presence=presence,
            livekit=livekit,
        )
    finally:
        client.close()

        app.dependency_overrides.clear()
        app.dependency_overrides.update(original_overrides)


SUCCESS_CASES = [
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/start",
        "start_call",
        "call.initiated_success",
        201,
        {
            "host_id": HOST_ID,
            "call_type": "audio",
        },
        {
            "call_id": CALL_ID,
            "room_name": ROOM_NAME,
            "host_id": HOST_ID,
            "call_type": "audio",
            "status": "ringing",
            "coins_per_minute": 10,
            "created_at": CREATED_AT,
        },
        id="start-call",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/accept",
        "accept_call",
        "call.accepted_success",
        200,
        None,
        {
            "call_id": CALL_ID,
            "status": "accepted",
            "call_type": "audio",
            "room_name": ROOM_NAME,
        },
        id="accept-call",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/reject",
        "reject_call",
        "call.rejected_success",
        200,
        {"reason": "host_rejected"},
        {
            "call_id": CALL_ID,
            "status": "rejected",
        },
        id="reject-call",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/cancel",
        "cancel_call",
        "call.cancelled_success",
        200,
        None,
        {
            "call_id": CALL_ID,
            "status": "cancelled",
        },
        id="cancel-call",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/end",
        "end_call",
        "call.ended_success",
        200,
        {"reason": "user_ended"},
        {
            "call_id": CALL_ID,
            "status": "ended",
            "duration_seconds": 325,
            "ended_at": ENDED_AT,
        },
        id="end-call",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/token",
        "generate_participant_token",
        "call.token_generated_success",
        200,
        None,
        {
            "call_id": CALL_ID,
            "room_name": ROOM_NAME,
            "call_type": "audio",
            "livekit_url": "wss://livekit.example.com",
            "participant": {
                "identity": CALLER_ID,
                "role": "caller",
            },
            "token": "mock-livekit-token",
            "expires_at": TOKEN_EXPIRES_AT,
        },
        id="generate-token",
    ),
    pytest.param(
        "GET",
        INCOMING_ENDPOINT,
        "get_incoming_calls",
        "call.incoming_retrieved_success",
        200,
        None,
        [
            {
                "call_id": CALL_ID,
                "caller_id": CALLER_ID,
                "caller_name": "Jordan",
                "caller_profile_image": None,
                "call_type": "audio",
                "coins_per_minute": 10,
                "status": "ringing",
                "created_at": CREATED_AT,
                "expires_at": EXPIRES_AT,
            },
        ],
        id="incoming-calls",
    ),
]


def patch_call_service(monkeypatch, service_name, mock):
    """Patch the service where the route resolves it."""

    if service_name == "get_incoming_calls":
        monkeypatch.setattr(
            host_calls,
            service_name,
            mock,
        )
    else:
        monkeypatch.setattr(
            call_service,
            service_name,
            mock,
        )


def send_request(client, method, endpoint, language, body=None):
    kwargs = {}

    if language is not None:
        kwargs["headers"] = {
            "Accept-Language": language,
        }

    if body is not None:
        kwargs["json"] = body

    return client.request(
        method,
        endpoint,
        **kwargs,
    )


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "method,endpoint,service_name,key,status_code,body,data",
    SUCCESS_CASES,
)
def test_call_success_all_languages(
    call_environment,
    monkeypatch,
    language,
    method,
    endpoint,
    service_name,
    key,
    status_code,
    body,
    data,
):
    env = call_environment

    assert key in load_translations(language)

    service_result = {
        "success": True,
        "message": translate(key, "en"),
        "data": deepcopy(data),
    }

    original_result = deepcopy(service_result)

    mock_service = AsyncMock(
        return_value=service_result,
    )

    patch_call_service(
        monkeypatch,
        service_name,
        mock_service,
    )

    response = send_request(
        env.client,
        method,
        endpoint,
        language,
        body,
    )

    expected_message = translate(key, language)

    assert response.status_code == status_code

    assert response.json() == {
        "success": True,
        "message": expected_message,
        "data": data,
    }

    if language != "en":
        assert expected_message != translate(key, "en")

    # The original service response must not be modified.
    assert service_result == original_result

    mock_service.assert_awaited_once()


ERROR_CASES = [
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/start",
        "start_call",
        404,
        "host.not_found",
        {},
        {"host_id": HOST_ID, "call_type": "audio"},
        id="host-not-found",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/start",
        "start_call",
        400,
        "wallet.insufficient_balance",
        {},
        {"host_id": HOST_ID, "call_type": "audio"},
        id="insufficient-balance",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/start",
        "start_call",
        400,
        "call.media_not_supported",
        {"call_type": "audio"},
        {"host_id": HOST_ID, "call_type": "audio"},
        id="unsupported-audio",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/start",
        "start_call",
        400,
        "call.media_not_supported",
        {"call_type": "video"},
        {"host_id": HOST_ID, "call_type": "video"},
        id="unsupported-video",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/accept",
        "accept_call",
        404,
        "call.not_found",
        {},
        None,
        id="call-not-found",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/accept",
        "accept_call",
        403,
        "call.not_assigned",
        {},
        None,
        id="call-not-assigned",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/reject",
        "reject_call",
        409,
        "call.expired",
        {},
        {"reason": "host_rejected"},
        id="call-expired",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/cancel",
        "cancel_call",
        409,
        "call.not_ringing",
        {},
        None,
        id="call-not-ringing",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/end",
        "end_call",
        403,
        "call.not_participant",
        {},
        {"reason": "user_ended"},
        id="not-participant",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/end",
        "end_call",
        409,
        "call.invalid_end_state",
        {"status": "ringing"},
        {"reason": "user_ended"},
        id="invalid-end-state",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/end",
        "end_call",
        403,
        "call.reserved_termination_reason",
        {},
        {"reason": "admin_terminated"},
        id="reserved-termination-reason",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/token",
        "generate_participant_token",
        503,
        "common.livekit_unavailable",
        {},
        None,
        id="livekit-unavailable",
    ),
    pytest.param(
        "POST",
        f"{CALLS_ENDPOINT}/{CALL_ID}/token",
        "generate_participant_token",
        409,
        "call.not_accepted",
        {},
        None,
        id="call-not-accepted",
    ),
    pytest.param(
        "GET",
        INCOMING_ENDPOINT,
        "get_incoming_calls",
        404,
        "host.profile_not_found",
        {},
        None,
        id="missing-host-profile",
    ),
    pytest.param(
        "GET",
        INCOMING_ENDPOINT,
        "get_incoming_calls",
        400,
        "call.host_inactive",
        {},
        None,
        id="inactive-host",
    ),
]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "method,endpoint,service_name,status_code,key,params,body",
    ERROR_CASES,
)
def test_call_errors_all_languages(
    call_environment,
    monkeypatch,
    language,
    method,
    endpoint,
    service_name,
    status_code,
    key,
    params,
    body,
):
    env = call_environment

    assert key in load_translations(language)

    exception = LocalizedHTTPException(
        status_code=status_code,
        message_key=key,
        message_params=params,
    )

    mock_service = AsyncMock(
        side_effect=exception,
    )

    patch_call_service(
        monkeypatch,
        service_name,
        mock_service,
    )

    response = send_request(
        env.client,
        method,
        endpoint,
        language,
        body,
    )

    expected_message = translate(
        key,
        language,
        **params,
    )

    assert response.status_code == status_code

    assert response.json() == {
        "detail": expected_message,
    }

    if language != "en":
        assert expected_message != translate(
            key,
            "en",
            **params,
        )

    mock_service.assert_awaited_once()


@pytest.mark.parametrize("language", LANGUAGES)
def test_real_token_service_missing_call(
    call_environment,
    language,
):
    """Exercise the actual service's missing-call exception."""

    env = call_environment

    env.db.scalar.return_value = None

    response = env.client.post(
        f"{CALLS_ENDPOINT}/{CALL_ID}/token",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404

    assert response.json() == {
        "detail": translate("call.not_found", language),
    }

    env.db.scalar.assert_called_once()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_real_incoming_service_missing_host(
    call_environment,
    language,
):
    """Exercise the actual incoming-call service."""

    env = call_environment

    env.db.scalar.return_value = None

    response = env.client.get(
        INCOMING_ENDPOINT,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404

    assert response.json() == {
        "detail": translate(
            "host.profile_not_found",
            language,
        ),
    }

    env.db.scalar.assert_called_once()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "language",
    [None, "fr", "unsupported"],
)
def test_call_success_english_fallback(
    call_environment,
    monkeypatch,
    language,
):
    env = call_environment

    mock_service = AsyncMock(
        return_value={
            "success": True,
            "message": "Incoming calls retrieved successfully",
            "data": [],
        }
    )

    patch_call_service(
        monkeypatch,
        "get_incoming_calls",
        mock_service,
    )

    response = send_request(
        env.client,
        "GET",
        INCOMING_ENDPOINT,
        language,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "message": "Incoming calls retrieved successfully",
        "data": [],
    }


@pytest.mark.parametrize(
    "language",
    [None, "fr", "unsupported"],
)
def test_call_error_english_fallback(
    call_environment,
    language,
):
    env = call_environment

    env.db.scalar.return_value = None

    response = send_request(
        env.client,
        "GET",
        INCOMING_ENDPOINT,
        language,
    )

    assert response.status_code == 404

    assert response.json() == {
        "detail": "Host profile not found",
    }


def test_localized_call_exception_compatibility():
    exception = LocalizedHTTPException(
        status_code=409,
        message_key="call.invalid_end_state",
        message_params={"status": "ringing"},
    )

    assert isinstance(exception, HTTPException)

    assert exception.status_code == 409

    assert exception.detail == (
        "A call in ringing state cannot be ended here"
    )