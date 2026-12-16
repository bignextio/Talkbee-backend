"""Mock-based tests for host presence Redis behavior."""

import asyncio
import json
from datetime import datetime, timezone
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core import redis as redis_module
from app.core.redis import RedisConnectionManager
from app.models.call import Call
from app.services.presence_service import (
    PresenceConflict,
    PresenceService,
    PresenceStorageUnavailable,
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def fake_redis():
    client = MagicMock()
    client.eval = AsyncMock(return_value=[1, "available", "1", "", 1, 0])
    client.set = AsyncMock(return_value=True)
    client.publish = AsyncMock(return_value=1)
    client.ping = AsyncMock(return_value=True)
    client.info = AsyncMock(return_value={"run_id": "test-server", "redis_version": "7.2"})
    client.aclose = AsyncMock()
    return client


def test_redis_manager_pings_and_closes_shared_client(monkeypatch, fake_redis):
    monkeypatch.setattr(redis_module.settings, "REDIS_URL", "redis://fake.invalid")
    monkeypatch.setattr(
        redis_module.settings, "HOST_PRESENCE_HEARTBEAT_SECONDS", 25
    )
    monkeypatch.setattr(
        redis_module.settings, "HOST_PRESENCE_TTL_SECONDS", 75
    )
    monkeypatch.setattr(
        redis_module.settings, "HOST_PRESENCE_RECONNECT_GRACE_SECONDS", 10
    )
    monkeypatch.setattr(redis_module.Redis, "from_url", MagicMock(return_value=fake_redis))

    manager = RedisConnectionManager()
    assert run(manager.connect()) is fake_redis
    fake_redis.ping.assert_awaited_once()
    run(manager.close())
    fake_redis.aclose.assert_awaited_once()


def test_redis_startup_logs_safe_database_and_server_identity(monkeypatch, fake_redis, caplog):
    fake_redis.info = AsyncMock(return_value={"run_id": "server-id", "redis_version": "7.2"})
    monkeypatch.setattr(redis_module.Redis, "from_url", MagicMock(return_value=fake_redis))
    with caplog.at_level(logging.INFO, logger="app.core.redis"):
        run(RedisConnectionManager("rediss://secret-user:secret-pass@redis.example:6380/4").connect())
    assert "db=4" in caplog.text
    assert "server=server-id" in caplog.text
    assert "rediss://" not in caplog.text
    assert "secret-user" not in caplog.text
    assert "secret-pass" not in caplog.text


def test_redis_manager_fails_clearly_when_ping_fails(monkeypatch, fake_redis):
    fake_redis.ping.side_effect = RedisConnectionError("connection unavailable")
    monkeypatch.setattr(redis_module.Redis, "from_url", MagicMock(return_value=fake_redis))
    manager = RedisConnectionManager("redis://private.invalid:6379/0")
    with pytest.raises(RuntimeError, match="configured Redis service") as error:
        run(manager.connect())
    assert "private.invalid" not in str(error.value)
    fake_redis.aclose.assert_awaited_once()


def test_missing_redis_url_fails_before_client_creation(monkeypatch):
    monkeypatch.setattr(redis_module.settings, "REDIS_URL", "")
    with pytest.raises(RuntimeError, match="REDIS_URL is required"):
        run(RedisConnectionManager().connect())


def test_each_device_gets_an_independent_connection_key(fake_redis):
    service = PresenceService(fake_redis, ttl_seconds=75)
    host_id, user_id = uuid4(), uuid4()
    run(service.register_connection(host_id, user_id, "device-a"))
    first_call = fake_redis.eval.call_args
    run(service.register_connection(host_id, user_id, "device-b"))
    second_call = fake_redis.eval.call_args

    assert first_call.args[3] == second_call.args[3]  # shared host set
    assert first_call.args[4] != second_call.args[4]  # independent TTL key
    assert first_call.args[4].endswith("device-a")
    assert second_call.args[4].endswith("device-b")
    assert first_call.args[10] == 75


def test_heartbeat_renews_only_the_requested_connection(fake_redis):
    service = PresenceService(fake_redis, ttl_seconds=70)
    host_id = uuid4()
    run(service.heartbeat(host_id, "connection-2"))
    call = fake_redis.eval.call_args
    assert call.args[4].endswith("connection-2")
    assert call.args[9] == "connection-2"
    assert call.args[10] == 70


def test_presence_response_does_not_expose_redis_identifiers(fake_redis):
    service = PresenceService(fake_redis)
    value = run(service.get_host_presence(uuid4()))
    assert value == {
        "status": "available",
        "accepting_calls": True,
        "current_call_id": None,
    }


def test_availability_requires_live_connection(fake_redis):
    fake_redis.eval.return_value = [3, "offline", "0", "", 0, 0]
    service = PresenceService(fake_redis)
    with pytest.raises(PresenceConflict, match="active WebSocket"):
        run(service.set_host_availability(uuid4(), True, user_id=uuid4()))


def test_away_is_a_connected_presence_state(fake_redis):
    fake_redis.eval.return_value = [1, "away", "1", "", 1, 0]
    service = PresenceService(fake_redis)
    value = run(service.set_host_away(uuid4(), user_id=uuid4()))
    assert value == {
        "status": "away",
        "accepting_calls": True,
        "current_call_id": None,
    }


def test_redis_reservation_key_uses_required_prefix():
    host_id = uuid4()
    base, connections, reservation = PresenceService._keys(host_id)
    assert base == f"talkbee:presence:host:{host_id}"
    assert connections == f"talkbee:presence:host:{host_id}:connections"
    assert reservation == f"talkbee:presence:reservation:{host_id}"


def test_postgres_call_state_is_checked_before_reservation(fake_redis):
    host_id, call_id = uuid4(), uuid4()
    call = SimpleNamespace(host_id=host_id, status="initiated")
    host = SimpleNamespace(is_active=True)
    db = MagicMock()
    db.get.side_effect = lambda model, _identifier: call if model is Call else host
    service = PresenceService(fake_redis)
    assert run(service.reserve_host(db, host_id, call_id)) is True
    assert fake_redis.eval.await_count == 1

    call.status = "ended"
    with pytest.raises(PresenceConflict, match="does not allow"):
        run(service.reserve_host(db, host_id, call_id))
    assert fake_redis.eval.await_count == 1


def test_inactive_host_cannot_be_reserved(fake_redis):
    host_id, call_id = uuid4(), uuid4()
    call = SimpleNamespace(host_id=host_id, status="initiated")
    host = SimpleNamespace(is_active=False)
    db = MagicMock()
    db.get.side_effect = lambda model, _identifier: call if model is Call else host
    service = PresenceService(fake_redis)
    with pytest.raises(PresenceConflict, match="not active"):
        run(service.reserve_host(db, host_id, call_id))
    fake_redis.eval.assert_not_awaited()


def test_stale_reservation_release_cannot_change_newer_reservation(fake_redis):
    host_id, call_id = uuid4(), uuid4()
    call = SimpleNamespace(host_id=host_id, status="failed")
    host = SimpleNamespace(is_active=True)
    db = MagicMock()
    db.get.side_effect = lambda model, _identifier: call if model is Call else host
    fake_redis.eval.return_value = [4, "busy", True, str(uuid4()), 1, 0]
    service = PresenceService(fake_redis)
    assert run(service.release_host_reservation(db, host_id, call_id)) is False


def test_ticket_is_random_single_use_and_bound_to_user(fake_redis):
    service = PresenceService(fake_redis, ticket_ttl_seconds=30)
    user_id = uuid4()
    ticket = run(service.create_websocket_ticket(user_id, tokens_invalidated_at=None))
    key, value = fake_redis.set.call_args.args
    assert key.startswith("talkbee:presence:ws-ticket:")
    assert json.loads(value) == {
        "user_id": str(user_id),
        "tokens_invalidated_at": None,
    }
    assert fake_redis.set.call_args.kwargs == {"ex": 30, "nx": True}
    assert len(ticket) >= 40

    fake_redis.eval.return_value = value
    assert run(service.consume_websocket_ticket(ticket)) == (user_id, None)
    fake_redis.eval.return_value = None
    assert run(service.consume_websocket_ticket(ticket)) is None


def test_redis_errors_are_reported_without_connection_details(fake_redis):
    fake_redis.eval.side_effect = RedisConnectionError("secret-host:6380")
    service = PresenceService(fake_redis)
    with pytest.raises(PresenceStorageUnavailable) as error:
        run(service.get_host_presence(uuid4()))
    assert "secret-host" not in str(error.value)


@pytest.fixture
def presence_api():
    from app.core.database import get_db
    from app.core.dependencies import get_current_user, get_presence_service
    from app.main import app

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        tokens_invalidated_at=None,
        is_deletion_requested=False,
        deleted_at=None,
    )
    host = SimpleNamespace(id=uuid4(), is_active=True)
    db = MagicMock()
    db.scalar.return_value = host
    service = MagicMock()
    service.ticket_ttl_seconds = 60
    service.create_websocket_ticket = AsyncMock(return_value="single-use-ticket")
    service.get_host_presence = AsyncMock(
        return_value={
            "status": "available",
            "accepting_calls": True,
            "current_call_id": None,
        }
    )
    service.set_host_availability = AsyncMock(
        return_value={
            "status": "online",
            "accepting_calls": False,
            "current_call_id": None,
        }
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_presence_service] = lambda: service
    try:
        yield TestClient(app), user, host, db, service
    finally:
        app.dependency_overrides.clear()


def test_presence_http_endpoints_return_public_data(presence_api):
    client, user, host, _db, service = presence_api
    ticket = client.post("/api/v1/hosts/me/presence/ws-ticket")
    current = client.get("/api/v1/hosts/me/presence")
    availability = client.patch(
        "/api/v1/hosts/me/availability",
        json={"accepting_calls": False},
    )

    assert ticket.status_code == 201
    assert ticket.json()["data"]["ticket"] == "single-use-ticket"
    assert ticket.json()["data"]["expires_in"] == 60
    assert current.status_code == 200
    assert current.json()["data"] == {
        "status": "available",
        "accepting_calls": True,
        "current_call_id": None,
    }
    assert "connection_id" not in current.text
    assert availability.status_code == 200
    service.set_host_availability.assert_awaited_once_with(
        host.id,
        False,
        user_id=user.id,
    )


def test_presence_http_endpoints_require_owned_active_host(presence_api):
    client, _user, _host, db, service = presence_api
    db.scalar.return_value = None
    response = client.get("/api/v1/hosts/me/presence")
    assert response.status_code == 404
    service.get_host_presence.assert_not_awaited()

    db.scalar.return_value = SimpleNamespace(id=uuid4(), is_active=False)
    response = client.post("/api/v1/hosts/me/presence/ws-ticket")
    assert response.status_code == 403
    service.create_websocket_ticket.assert_not_awaited()


def test_application_lifespan_owns_and_closes_shared_services(monkeypatch):
    import app.main as main_module

    livekit = MagicMock()
    livekit.aclose = AsyncMock()
    manager = MagicMock()
    redis_client = MagicMock()
    manager.connect = AsyncMock(return_value=redis_client)
    manager.close = AsyncMock()

    class FakePresence:
        def __init__(self, _client):
            self.cleanup_started = asyncio.Event()

        async def cleanup_loop(self):
            self.cleanup_started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "LiveKitService", lambda: livekit)
    monkeypatch.setattr(main_module, "RedisConnectionManager", lambda: manager)
    monkeypatch.setattr(main_module, "PresenceService", FakePresence)

    async def exercise():
        async with main_module.app.router.lifespan_context(main_module.app):
            assert main_module.app.state.livekit_service is livekit
            assert main_module.app.state.redis is redis_client
            assert isinstance(main_module.app.state.presence_service, FakePresence)
            await main_module.app.state.presence_service.cleanup_started.wait()

    run(exercise())
    manager.connect.assert_awaited_once()
    manager.close.assert_awaited_once()
    livekit.aclose.assert_awaited_once()


def test_lifespan_closes_livekit_when_redis_startup_fails(monkeypatch):
    import app.main as main_module

    livekit = MagicMock()
    livekit.aclose = AsyncMock()
    manager = MagicMock()
    manager.connect = AsyncMock(side_effect=RuntimeError("Redis unavailable"))
    manager.close = AsyncMock()
    monkeypatch.setattr(main_module, "LiveKitService", lambda: livekit)
    monkeypatch.setattr(main_module, "RedisConnectionManager", lambda: manager)

    with pytest.raises(RuntimeError, match="Redis unavailable"):
        run(main_module.app.router.lifespan_context(main_module.app).__aenter__())
    manager.close.assert_awaited_once()
    livekit.aclose.assert_awaited_once()

def test_deletion_ticket_cutoff_round_trip(fake_redis):
    service = PresenceService(fake_redis)
    user_id = uuid4()
    cutoff = datetime.now(timezone.utc)

    ticket = run(
        service.create_websocket_ticket(
            user_id,
            tokens_invalidated_at=cutoff,
        )
    )

    _, value = fake_redis.set.call_args.args

    assert json.loads(value) == {
        "user_id": str(user_id),
        "tokens_invalidated_at": cutoff.isoformat(),
    }

    fake_redis.eval.return_value = value

    assert run(
        service.consume_websocket_ticket(ticket)
    ) == (user_id, cutoff)


def test_deletion_ticket_legacy_format_rejected(fake_redis):
    service = PresenceService(fake_redis)

    fake_redis.eval.return_value = str(uuid4())

    assert run(
        service.consume_websocket_ticket("a" * 64)
    ) is None


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "null",
        "[]",
        "{}",
        '{"user_id":"invalid","tokens_invalidated_at":null}',
        '{"user_id":null,"tokens_invalidated_at":null}',
        '{"user_id":"invalid","tokens_invalidated_at":123}',
        json.dumps({
            "user_id": str(uuid4()),
            "tokens_invalidated_at": "2026-12-14T10:00:00",
        }),
        json.dumps({
            "user_id": str(uuid4()),
            "tokens_invalidated_at": "invalid",
        }),
        json.dumps({
            "user_id": str(uuid4()),
        }),
        json.dumps({
            "user_id": str(uuid4()),
            "tokens_invalidated_at": None,
            "unexpected": True,
        }),
    ],
)
def test_deletion_ticket_malformed_payload_rejected(
    fake_redis,
    payload,
):
    service = PresenceService(fake_redis)

    fake_redis.eval.return_value = payload

    assert run(
        service.consume_websocket_ticket("a" * 64)
    ) is None
