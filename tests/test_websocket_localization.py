
"""Tests for multilingual Host Presence WebSocket responses."""
from threading import Event
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.api.routes import host_presence
from app.core.localization import (
    get_websocket_language,
    load_translations,
    translate,
)
from app.main import app
from app.services.presence_service import (
    PresenceConflict,
    PresenceStorageUnavailable,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

WS_KEYS = [
    "ws.presence_unavailable",
    "ws.invalid_ticket",
    "ws.active_host_required",
    "ws.authentication_failed",
    "ws.heartbeat_timeout",
    "ws.message_too_large",
    "ws.invalid_messages",
    "ws.rate_exceeded",
    "ws.connection_expired",
    "ws.connection_failed",
]

TICKET = "a" * 64
WS_URL = f"/api/v1/ws/host?ticket={TICKET}"


@pytest.fixture
def websocket_environment(monkeypatch):
    """Mock database authentication and Redis presence operations."""

    user_id = uuid4()
    host_id = uuid4()

    presence_data = {
        "status": "available",
        "accepting_calls": True,
        "current_call_id": None,
    }

    async def wait_for_server_event(**kwargs):
        await asyncio.sleep(1)
        return None

    pubsub = SimpleNamespace(
        get_message=AsyncMock(
            side_effect=wait_for_server_event
        ),
        unsubscribe=AsyncMock(),
        aclose=AsyncMock(),
    )

    connection_closed = Event()

    async def unregister_connection(*args, **kwargs):
        connection_closed.set()

    presence = SimpleNamespace(
        consume_websocket_ticket=AsyncMock(
            return_value=(user_id, None)
        ),
        subscribe_host_events=AsyncMock(
            return_value=pubsub
        ),
        register_connection=AsyncMock(
            return_value=presence_data
        ),
        unregister_connection=AsyncMock(
            side_effect=unregister_connection
        ),
        heartbeat=AsyncMock(
            return_value=presence_data
        ),
        set_host_availability=AsyncMock(
            return_value=presence_data
        ),
        set_host_away=AsyncMock(),
    )

    monkeypatch.setitem(
        app.state._state,
        "presence_service",
        presence,
    )

    monkeypatch.setattr(
        host_presence,
        "_active_host_ids",
        lambda requested_user_id, tokens_invalidated_at: (
            host_id,
            user_id,
        ),
    )

    client = TestClient(app)

    yield SimpleNamespace(
        client=client,
        presence=presence,
        pubsub=pubsub,
        user_id=user_id,
        host_id=host_id,
        connection_closed=connection_closed,
    )

    client.close()


def _graceful_disconnect(websocket, env):
    """Wait for server-side cleanup before exiting the test session."""
    websocket.close(code=1000)
    assert env.connection_closed.wait(timeout=5), (
        "WebSocket connection cleanup did not complete"
    )


@pytest.mark.parametrize(
    "query,header,expected",
    [
        ("ml", "en", "ml"),
        ("ta", "hi", "ta"),
        ("kn-IN", None, "kn"),
        ("fr", "te", "te"),
        (None, "hi", "hi"),
        (None, None, "en"),
        ("fr", None, "en"),
        ("ML", "en", "ml"),
        (None, "fr,ta;q=0.9,en;q=0.5", "ta"),
        ("en", "ml", "en"),
    ],
)
def test_websocket_language_detection(
    query,
    header,
    expected,
):
    websocket = SimpleNamespace(
        query_params=(
            {"language": query} if query else {}
        ),
        headers=(
            {"Accept-Language": header}
            if header
            else {}
        ),
    )

    assert get_websocket_language(websocket) == expected


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("key", WS_KEYS)
def test_localized_close_reason(language, key):
    messages = load_translations(language)

    assert key in messages

    reason = host_presence._localized_close_reason(
        key,
        language,
    )

    assert reason == messages[key]
    assert 0 < len(reason.encode("utf-8")) <= 123

    if language != "en":
        assert reason != load_translations("en")[key]


def test_oversized_translation_falls_back_to_english(
    monkeypatch,
):
    def fake_translate(key, language):
        if language == "ml":
            return "à´…" * 100

        return "Invalid or expired ticket"

    monkeypatch.setattr(
        host_presence,
        "translate",
        fake_translate,
    )

    reason = host_presence._localized_close_reason(
        "ws.invalid_ticket",
        "ml",
    )

    assert reason == "Invalid or expired ticket"


def test_oversized_english_reason_is_truncated(
    monkeypatch,
):
    monkeypatch.setattr(
        host_presence,
        "translate",
        lambda key, language: "à´…" * 100,
    )

    reason = host_presence._localized_close_reason(
        "ws.invalid_ticket",
        "ml",
    )

    assert 0 < len(reason.encode("utf-8")) <= 123


@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_ticket_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    env.presence.consume_websocket_ticket.return_value = None

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 4401
    assert exc.value.reason == translate(
        "ws.invalid_ticket",
        language,
    )

    env.presence.register_connection.assert_not_awaited()


@pytest.mark.parametrize("language", LANGUAGES)
def test_presence_unavailable_localization(
    websocket_environment,
    monkeypatch,
    language,
):
    env = websocket_environment

    monkeypatch.setitem(
        app.state._state,
        "presence_service",
        None,
    )

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 1011
    assert exc.value.reason == translate(
        "ws.presence_unavailable",
        language,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_inactive_host_localization(
    websocket_environment,
    monkeypatch,
    language,
):
    env = websocket_environment

    def inactive_host(user_id, tokens_invalidated_at):
        raise PermissionError("Inactive host")

    monkeypatch.setattr(
        host_presence,
        "_active_host_ids",
        inactive_host,
    )

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 4403
    assert exc.value.reason == translate(
        "ws.active_host_required",
        language,
    )

    env.presence.register_connection.assert_not_awaited()


@pytest.mark.parametrize("language", LANGUAGES)
def test_authentication_failure_localization(
    websocket_environment,
    monkeypatch,
    language,
):
    env = websocket_environment

    def authentication_failure(user_id, tokens_invalidated_at):
        raise RuntimeError("Internal database error")

    monkeypatch.setattr(
        host_presence,
        "_active_host_ids",
        authentication_failure,
    )

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 1011
    assert exc.value.reason == translate(
        "ws.authentication_failed",
        language,
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_message_too_large_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        websocket.send_text(
            "x" * (host_presence._MAX_MESSAGE_BYTES + 1)
        )

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1009
        assert exc.value.reason == translate(
            "ws.message_too_large",
            language,
        )


@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_messages_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        for _ in range(
            host_presence._MAX_INVALID_MESSAGES
        ):
            websocket.send_json(
                {"event": "unsupported_event"}
            )

            response = websocket.receive_json()

            assert response == {
                "event": "error",
                "data": {
                    "code": "invalid_message"
                },
            }

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1008
        assert exc.value.reason == translate(
            "ws.invalid_messages",
            language,
        )


@pytest.mark.parametrize("language", LANGUAGES)
def test_expired_connection_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    env.presence.heartbeat.side_effect = PresenceConflict(
        "WebSocket connection has expired",
        message_key="presence.connection_expired",
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        websocket.send_json(
            {"event": "heartbeat"}
        )

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1001
        assert exc.value.reason == translate(
            "ws.connection_expired",
            language,
        )


@pytest.mark.parametrize("language", LANGUAGES)
def test_availability_conflict_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    env.presence.set_host_availability.side_effect = (
        PresenceConflict(
            "Host is busy or unavailable",
            message_key="presence.host_busy_or_unavailable",
        )
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        websocket.send_json(
            {
                "event": "set_availability",
                "data": {
                    "accepting_calls": True
                },
            }
        )

        response = websocket.receive_json()

        assert response == {
            "event": "error",
            "data": {
                "code": "availability_conflict",
                "message": translate(
                    "presence.host_busy_or_unavailable",
                    language,
                ),
            },
        }

        _graceful_disconnect(websocket, env)



@pytest.mark.parametrize("language", LANGUAGES)
def test_dynamic_conflict_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    env.presence.set_host_availability.side_effect = (
        PresenceConflict(
            "Call does not own the host availability",
            message_key="presence.operation_not_owned",
            message_params={
                "operation": "availability"
            },
        )
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        websocket.send_json(
            {
                "event": "set_availability",
                "data": {
                    "accepting_calls": True
                },
            }
        )

        response = websocket.receive_json()

        expected_message = translate(
            "presence.operation_not_owned",
            language,
            operation="availability",
        )

        assert response == {
            "event": "error",
            "data": {
                "code": "availability_conflict",
                "message": expected_message,
            },
        }

        _graceful_disconnect(websocket, env)



@pytest.mark.parametrize("language", LANGUAGES)
def test_heartbeat_timeout_localization(
    websocket_environment,
    monkeypatch,
    language,
):
    env = websocket_environment

    monkeypatch.setattr(
        host_presence,
        "_next_websocket_activity",
        AsyncMock(return_value=(None, None)),
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1001
        assert exc.value.reason == translate(
            "ws.heartbeat_timeout",
            language,
        )


@pytest.mark.parametrize("language", LANGUAGES)
def test_connection_failure_localization(
    websocket_environment,
    language,
):
    env = websocket_environment

    env.presence.subscribe_host_events.side_effect = (
        RuntimeError("Internal connection error")
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1011
        assert exc.value.reason == translate(
            "ws.connection_failed",
            language,
        )


@pytest.mark.parametrize("language", LANGUAGES)
def test_message_rate_limit_localization(
    websocket_environment,
    monkeypatch,
    language,
):
    env = websocket_environment

    monkeypatch.setattr(
        host_presence,
        "_MAX_MESSAGES_PER_MINUTE",
        2,
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        connected = websocket.receive_json()

        assert connected["event"] == "presence_connected"

        for _ in range(2):
            websocket.send_json(
                {"event": "heartbeat"}
            )

            response = websocket.receive_json()

            assert response["event"] == "heartbeat_ack"

        websocket.send_json(
            {"event": "heartbeat"}
        )

        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_json()

        assert exc.value.code == 1008
        assert exc.value.reason == translate(
            "ws.rate_exceeded",
            language,
        )


@pytest.mark.parametrize(
    "query,header,expected",
    [
        ("ml", "en", "ml"),
        ("ta", "hi", "ta"),
        (None, "te", "te"),
        ("fr", "kn", "kn"),
        (None, None, "en"),
    ],
)
def test_websocket_endpoint_language_priority(
    websocket_environment,
    query,
    header,
    expected,
):
    env = websocket_environment

    env.presence.consume_websocket_ticket.return_value = None

    url = WS_URL

    if query:
        url += f"&language={query}"

    headers = (
        {"Accept-Language": header}
        if header
        else {}
    )

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            url,
            headers=headers,
        ):
            pass

    assert exc.value.code == 4401
    assert exc.value.reason == translate(
        "ws.invalid_ticket",
        expected,
    )


def test_successful_connection_preserves_event_structure(
    websocket_environment,
):
    env = websocket_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language=ml"
    ) as websocket:

        response = websocket.receive_json()

        assert response == {
            "event": "presence_connected",
            "data": {
                "status": "available",
                "accepting_calls": True,
                "current_call_id": None,
            },
        }

        websocket.send_json(
            {"event": "heartbeat"}
        )

        response = websocket.receive_json()

        assert response == {
            "event": "heartbeat_ack",
            "data": {
                "status": "available"
            },
        }

        _graceful_disconnect(websocket, env)

    env.presence.consume_websocket_ticket.assert_awaited_once_with(
        TICKET
    )
