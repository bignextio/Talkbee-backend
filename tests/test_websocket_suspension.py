"""WebSocket account suspension tests for BIGNEXT-35."""

import asyncio
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.api.routes import host_presence
from app.main import app


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

TICKET = "a" * 64
WS_URL = f"/api/v1/ws/host?ticket={TICKET}"


@pytest.fixture
def suspension_environment(monkeypatch):
    """Mock database and Redis operations."""

    user_id = uuid4()
    host_id = uuid4()

    user = SimpleNamespace(
        id=user_id,
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
        tokens_invalidated_at=None,
    )

    host = SimpleNamespace(
        id=host_id,
        user_id=user_id,
        is_active=True,
    )

    db = MagicMock()
    db.get.return_value = user
    db.scalar.return_value = host

    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = db

    monkeypatch.setattr(
        host_presence,
        "SessionLocal",
        session_factory,
    )

    presence_data = {
        "status": "available",
        "accepting_calls": True,
        "current_call_id": None,
    }

    async def wait_for_server_event(**kwargs):
        await asyncio.sleep(0.05)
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

    client = TestClient(app)

    yield SimpleNamespace(
        client=client,
        user=user,
        host=host,
        user_id=user_id,
        host_id=host_id,
        db=db,
        presence=presence,
        pubsub=pubsub,
        connection_closed=connection_closed,
    )

    client.close()


def suspend_user(env):
    """Temporarily suspend the test account."""

    env.user.suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(hours=1)
    )


def expire_suspension(env):
    """Set the suspension expiry in the past."""

    env.user.suspended_until = (
        datetime.now(timezone.utc)
        - timedelta(hours=1)
    )


def assert_connection_cleanup(env):
    """Verify that WebSocket presence cleanup completed."""

    assert env.connection_closed.wait(timeout=5), (
        "WebSocket connection cleanup did not complete"
    )

    env.presence.unregister_connection.assert_awaited_once()
    env.pubsub.unsubscribe.assert_awaited_once()
    env.pubsub.aclose.assert_awaited_once()

    register_args = (
        env.presence.register_connection.await_args.args
    )

    unregister_args = (
        env.presence.unregister_connection.await_args.args
    )

    assert unregister_args == (
        env.host_id,
        register_args[2],
    )


def assert_socket_closed(
    websocket,
    env,
    code,
    message_key,
    language="en",
):
    """Verify connection rejection and localized close reason."""

    with pytest.raises(WebSocketDisconnect) as exc:
        websocket.receive_json()

    assert exc.value.code == code

    assert exc.value.reason == (
        host_presence._localized_close_reason(
            message_key,
            language,
        )
    )

    assert len(
        exc.value.reason.encode("utf-8")
    ) <= 123

    assert_connection_cleanup(env)


# ---------------------------------------------------------
# Database account validation
# ---------------------------------------------------------


def test_active_host_ids(suspension_environment):
    env = suspension_environment

    assert host_presence._active_host_ids(
        env.user_id
    ) == (
        env.host_id,
        env.user_id,
    )


def test_suspended_host_ids(suspension_environment):
    env = suspension_environment

    suspend_user(env)

    with pytest.raises(host_presence.SuspendedHostError):
        host_presence._active_host_ids(env.user_id)

    env.db.scalar.assert_not_called()


def test_expired_suspension_host_ids(
    suspension_environment,
):
    env = suspension_environment

    expire_suspension(env)

    assert host_presence._active_host_ids(
        env.user_id
    ) == (
        env.host_id,
        env.user_id,
    )


@pytest.mark.parametrize(
    "account_state",
    [
        "inactive",
        "inactive_expired",
        "missing_user",
        "missing_host",
    ],
)
def test_ineligible_host_ids(
    suspension_environment,
    account_state,
):
    env = suspension_environment

    if account_state == "inactive":
        env.user.is_active = False

    elif account_state == "inactive_expired":
        env.user.is_active = False
        expire_suspension(env)

    elif account_state == "missing_user":
        env.db.get.return_value = None

    elif account_state == "missing_host":
        env.db.scalar.return_value = None

    with pytest.raises(PermissionError) as exc:
        host_presence._active_host_ids(env.user_id)

    assert not isinstance(
        exc.value,
        host_presence.SuspendedHostError,
    )


# ---------------------------------------------------------
# Initial WebSocket authentication
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_suspended_host_connection_rejected(
    suspension_environment,
    language,
):
    env = suspension_environment

    suspend_user(env)

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 4403

    assert exc.value.reason == (
        host_presence._localized_close_reason(
            "auth.account_suspended",
            language,
        )
    )

    assert len(
        exc.value.reason.encode("utf-8")
    ) <= 123

    env.presence.register_connection.assert_not_awaited()
    env.presence.subscribe_host_events.assert_not_awaited()


@pytest.mark.parametrize(
    "expired_suspension",
    [False, True],
)
def test_eligible_host_connection_allowed(
    suspension_environment,
    expired_suspension,
):
    env = suspension_environment

    if expired_suspension:
        expire_suspension(env)

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        response = websocket.receive_json()

        assert response["event"] == "presence_connected"

        websocket.send_json(
            {"event": "heartbeat"}
        )

        response = websocket.receive_json()

        assert response["event"] == "heartbeat_ack"

        websocket.close(code=1000)

        assert_connection_cleanup(env)

    env.presence.register_connection.assert_awaited_once()
    env.presence.heartbeat.assert_awaited_once()


def test_deactivated_host_connection_rejected(
    suspension_environment,
):
    env = suspension_environment

    env.user.is_active = False
    expire_suspension(env)

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language=en"
        ):
            pass

    assert exc.value.code == 4403

    assert exc.value.reason == (
        host_presence._localized_close_reason(
            "ws.active_host_required",
            "en",
        )
    )

    env.presence.register_connection.assert_not_awaited()


# ---------------------------------------------------------
# Suspension during an existing connection
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_connected_host_suspended_before_heartbeat(
    suspension_environment,
    language,
):
    env = suspension_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language={language}"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        suspend_user(env)

        websocket.send_json(
            {"event": "heartbeat"}
        )

        assert_socket_closed(
            websocket,
            env,
            4403,
            "auth.account_suspended",
            language,
        )

    env.presence.heartbeat.assert_not_awaited()


@pytest.mark.parametrize(
    "client_event",
    [
        {
            "event": "set_availability",
            "data": {
                "accepting_calls": True,
            },
        },
        {
            "event": "set_availability",
            "data": {
                "accepting_calls": False,
            },
        },
        {
            "event": "set_away",
        },
    ],
)
def test_suspended_host_cannot_change_availability(
    suspension_environment,
    client_event,
):
    env = suspension_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        suspend_user(env)

        websocket.send_json(client_event)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "auth.account_suspended",
        )

    env.presence.set_host_availability.assert_not_awaited()
    env.presence.set_host_away.assert_not_awaited()


def test_connected_host_deactivated(
    suspension_environment,
):
    env = suspension_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        env.user.is_active = False

        websocket.send_json(
            {"event": "heartbeat"}
        )

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )

    env.presence.heartbeat.assert_not_awaited()


def test_connected_host_profile_changed(
    suspension_environment,
):
    env = suspension_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        env.host.id = uuid4()

        websocket.send_json(
            {"event": "heartbeat"}
        )

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )

    env.presence.heartbeat.assert_not_awaited()


# ---------------------------------------------------------
# Periodic account validation
# ---------------------------------------------------------


def test_idle_suspended_host_disconnected(
    suspension_environment,
    monkeypatch,
):
    env = suspension_environment

    monkeypatch.setattr(
        host_presence,
        "_ACCOUNT_RECHECK_SECONDS",
        0.1,
    )

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        suspend_user(env)

        # No heartbeat or availability event is sent.
        # Periodic account validation must close the socket.

        assert env.connection_closed.wait(timeout=5)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "auth.account_suspended",
        )

    env.presence.heartbeat.assert_not_awaited()
    env.presence.set_host_availability.assert_not_awaited()
    env.presence.set_host_away.assert_not_awaited()


# ---------------------------------------------------------
# Server event delivery
# ---------------------------------------------------------


def test_server_event_not_forwarded_to_suspended_host(
    suspension_environment,
):
    env = suspension_environment

    event_ready = Event()

    async def get_server_event(**kwargs):
        while not event_ready.is_set():
            await asyncio.sleep(0.01)

        return {
            "type": "message",
            "data": '{"event":"incoming_call","data":{}}',
        }

    env.pubsub.get_message.side_effect = get_server_event

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        suspend_user(env)

        event_ready.set()

        # The next received message must be a close event,
        # not the incoming call event.

        assert env.connection_closed.wait(timeout=5)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "auth.account_suspended",
        )


# ---------------------------------------------------------
# Database failure handling
# ---------------------------------------------------------


def test_connected_host_database_failure(
    suspension_environment,
):
    env = suspension_environment

    with env.client.websocket_connect(
        f"{WS_URL}&language=en"
    ) as websocket:

        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        env.db.get.side_effect = RuntimeError(
            "Database unavailable"
        )

        websocket.send_json(
            {"event": "heartbeat"}
        )

        assert_socket_closed(
            websocket,
            env,
            1011,
            "ws.connection_failed",
        )

    env.presence.heartbeat.assert_not_awaited()

# ---------------------------------------------------------
# Account deletion and WebSocket authentication
# ---------------------------------------------------------


def set_websocket_deletion_state(env, state):
    now = datetime.now(timezone.utc)

    env.user.tokens_invalidated_at = now
    env.user.is_deletion_requested = state in (
        "pending",
        "expired",
    )
    env.user.is_active = state != "deleted"
    env.user.deleted_at = now if state == "deleted" else None
    env.user.scheduled_deletion_at = (
        now - timedelta(days=1)
        if state == "expired"
        else now + timedelta(days=30)
    )


@pytest.mark.parametrize(
    "state",
    ["pending", "expired", "deleted"],
)
@pytest.mark.parametrize("language", LANGUAGES)
def test_account_deletion_websocket_rejected(
    suspension_environment,
    state,
    language,
):
    env = suspension_environment
    set_websocket_deletion_state(env, state)

    # Use the current cutoff to isolate account eligibility.
    env.presence.consume_websocket_ticket.return_value = (
        env.user_id,
        env.user.tokens_invalidated_at,
    )

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(
            f"{WS_URL}&language={language}"
        ):
            pass

    assert exc.value.code == 4403
    assert exc.value.reason == (
        host_presence._localized_close_reason(
            "ws.active_host_required",
            language,
        )
    )

    env.presence.register_connection.assert_not_awaited()
    env.presence.subscribe_host_events.assert_not_awaited()


@pytest.mark.parametrize(
    "state",
    ["pending", "expired", "deleted"],
)
@pytest.mark.parametrize(
    "client_event",
    [
        {"event": "heartbeat"},
        {
            "event": "set_availability",
            "data": {"accepting_calls": True},
        },
        {"event": "set_away"},
    ],
)
def test_account_deletion_connected_host_blocked(
    suspension_environment,
    state,
    client_event,
):
    env = suspension_environment

    with env.client.websocket_connect(WS_URL) as websocket:
        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        set_websocket_deletion_state(env, state)

        websocket.send_json(client_event)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )

    env.presence.heartbeat.assert_not_awaited()
    env.presence.set_host_availability.assert_not_awaited()
    env.presence.set_host_away.assert_not_awaited()


def test_account_deletion_idle_socket_disconnected(
    suspension_environment,
    monkeypatch,
):
    env = suspension_environment

    monkeypatch.setattr(
        host_presence,
        "_ACCOUNT_RECHECK_SECONDS",
        0.1,
    )

    with env.client.websocket_connect(WS_URL) as websocket:
        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        set_websocket_deletion_state(env, "pending")

        assert env.connection_closed.wait(timeout=5)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )


def test_account_deletion_recovered_old_ticket_rejected(
    suspension_environment,
):
    env = suspension_environment

    set_websocket_deletion_state(env, "pending")

    # Simulate recovery without resetting authentication cutoff.
    env.user.is_deletion_requested = False

    with pytest.raises(WebSocketDisconnect) as exc:
        with env.client.websocket_connect(WS_URL):
            pass

    assert exc.value.code == 4403
    env.presence.register_connection.assert_not_awaited()


def test_account_deletion_recovered_fresh_ticket_allowed(
    suspension_environment,
):
    env = suspension_environment

    set_websocket_deletion_state(env, "pending")
    env.user.is_deletion_requested = False

    env.presence.consume_websocket_ticket.return_value = (
        env.user_id,
        env.user.tokens_invalidated_at,
    )

    with env.client.websocket_connect(WS_URL) as websocket:
        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        websocket.send_json({"event": "heartbeat"})

        assert (
            websocket.receive_json()["event"]
            == "heartbeat_ack"
        )

        websocket.close(code=1000)

        assert_connection_cleanup(env)


def test_account_deletion_recovered_old_socket_rejected(
    suspension_environment,
):
    env = suspension_environment

    with env.client.websocket_connect(WS_URL) as websocket:
        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        set_websocket_deletion_state(env, "pending")

        # Account is recovered before the next socket check.
        env.user.is_deletion_requested = False

        websocket.send_json({"event": "heartbeat"})

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )

    env.presence.heartbeat.assert_not_awaited()


def test_account_deletion_server_event_blocked(
    suspension_environment,
):
    env = suspension_environment
    event_ready = Event()

    async def get_server_event(**kwargs):
        while not event_ready.is_set():
            await asyncio.sleep(0.01)

        return {
            "type": "message",
            "data": '{"event":"incoming_call","data":{}}',
        }

    env.pubsub.get_message.side_effect = get_server_event

    with env.client.websocket_connect(WS_URL) as websocket:
        assert (
            websocket.receive_json()["event"]
            == "presence_connected"
        )

        set_websocket_deletion_state(env, "pending")
        event_ready.set()

        assert env.connection_closed.wait(timeout=5)

        assert_socket_closed(
            websocket,
            env,
            4403,
            "ws.active_host_required",
        )
