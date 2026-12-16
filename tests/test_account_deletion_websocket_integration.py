"""PostgreSQL and Redis integration tests for account deletion."""

from unittest.mock import Mock
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.api.routes import host_presence
from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.recovery_security import create_recovery_token
from app.core.security import create_access_token
from app.models.host import Host
from app.models.user import User
from app.schemas.account_deletion import AccountDeletionRequest
from app.services import account_deletion_service as service
from app.services.presence_service import (
    PresenceService,
    PRESENCE_KEY_PREFIX,
    CONNECTION_KEY_PREFIX,
    TICKET_KEY_PREFIX,
)


TEST_REDIS_URL = "redis://127.0.0.1:6380/0"

TICKET_URL = "/api/v1/hosts/me/presence/ws-ticket"
WS_URL = "/api/v1/ws/host"

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ACCOUNT_DELETION_WS_TESTS") != "1",
    reason="Explicit opt-in required for integration tests",
)


@pytest.fixture
def environment():
    url = make_url(settings.database_url)

    assert url.host in ("localhost", "127.0.0.1")
    assert url.port == 5432
    assert url.database == "talkbee_account_deletion_test"
    assert engine.url == url
    assert str(settings.REDIS_URL) == TEST_REDIS_URL

    with engine.connect() as connection:
        assert connection.scalar(
            text("SELECT current_database()")
        ) == "talkbee_account_deletion_test"

    redis = Redis.from_url(
        TEST_REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )

    assert redis.ping()

    uid = uuid4()
    hid = uuid4()

    email = f"deletion-websocket-{uid.hex}@example.test"

    tickets = []
    created = False

    test_app = FastAPI()
    test_app.include_router(host_presence.router)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        client = AsyncRedis.from_url(
            TEST_REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )

        try:
            assert await client.ping()

            app.state.presence_service = PresenceService(client)

            yield
        finally:
            await client.aclose()

    test_app.router.lifespan_context = lifespan

    try:
        with SessionLocal() as db:
            user = User(
                id=uid,
                email=email,
                name="Synthetic WebSocket deletion test",
                is_active=True,
                is_deletion_requested=False,
            )

            db.add(user)
            db.flush()

            host = Host(
                id=hid,
                user_id=uid,
                is_active=True,
                audio_enabled=True,
                video_enabled=False,
                audio_coins_per_minute=10,
            )

            db.add(host)
            db.commit()

            created = True

        with TestClient(test_app) as client:
            yield client, redis, uid, hid, tickets

    finally:
        try:
            base = f"{PRESENCE_KEY_PREFIX}{hid}"

            for key in list(redis.scan_iter(
                match=f"{base}:*"
            )) + [base]:
                redis.delete(key)

            for key in redis.scan_iter(
                match=f"{CONNECTION_KEY_PREFIX}*"
            ):
                raw = redis.get(key)

                if raw:
                    import json

                    try:
                        data = json.loads(raw)
                    except (ValueError, TypeError):
                        continue

                    if (
                        isinstance(data, dict)
                        and data.get("host_id") == str(hid)
                        and data.get("user_id") == str(uid)
                    ):
                        redis.delete(key)

            for ticket in tickets:
                redis.delete(f"{TICKET_KEY_PREFIX}{ticket}")

            assert not redis.exists(base)
            assert not list(redis.scan_iter(
                match=f"{base}:*"
            ))

        finally:
            redis.close()

            if created:
                with SessionLocal() as db:
                    user = db.get(User, uid)

                    assert user is not None
                    assert user.email == email
                    assert user.name == (
                        "Synthetic WebSocket deletion test"
                    )

                    host = db.get(Host, hid)

                    assert host is not None
                    assert host.user_id == uid

                    db.delete(host)
                    db.flush()

                    db.execute(
                        text(
                            "DELETE FROM referral_codes "
                            "WHERE user_id = :uid"
                        ),
                        {"uid": uid},
                    )

                    db.delete(user)
                    db.commit()

                    assert db.get(User, uid) is None
                    assert db.get(Host, hid) is None


def issue_ticket(env):
    client, redis, uid, hid, tickets = env

    token = create_access_token(uid)

    response = client.post(
        TICKET_URL,
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 201, response.text

    ticket = response.json()["data"]["ticket"]

    tickets.append(ticket)

    assert redis.exists(f"{TICKET_KEY_PREFIX}{ticket}")

    return ticket


def request_deletion(env):
    _, _, uid, _, _ = env

    with SessionLocal() as db:
        service.request_account_deletion(
            db,
            uid,
            AccountDeletionRequest(
                reason="privacy_concern",
                deletion_authorization_token="a" * 43,
            ),
            otp_service=Mock(spec_set=["consume_authorization"]),
        )

        db.commit()

        user = db.get(User, uid)

        assert user.is_deletion_requested is True
        assert user.tokens_invalidated_at is not None

        return user.deletion_requested_at


def recover_account(env, requested_at):
    _, _, uid, _, _ = env

    token = create_recovery_token(uid, requested_at)

    with SessionLocal() as db:
        service.cancel_account_deletion_with_token(
            db,
            token,
        )

        db.commit()

        user = db.get(User, uid)

        assert user.is_deletion_requested is False
        assert user.is_active is True
        assert user.tokens_invalidated_at is not None


def assert_rejected(env, ticket, expected_code=4403):
    client, redis, _, _, _ = env

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            f"{WS_URL}?ticket={ticket}&language=en"
        ) as socket:
            socket.receive_json()

    assert exc.value.code == expected_code

    assert not redis.exists(
        f"{TICKET_KEY_PREFIX}{ticket}"
    )


def test_active_host_connects(environment):
    env = environment
    client = env[0]

    ticket = issue_ticket(env)

    with client.websocket_connect(
        f"{WS_URL}?ticket={ticket}&language=en"
    ) as socket:
        message = socket.receive_json()

        assert message["event"] == "presence_connected"


def test_pending_deletion_rejects_old_ticket(environment):
    env = environment

    ticket = issue_ticket(env)

    request_deletion(env)

    assert_rejected(env, ticket)


def test_recovery_rejects_old_ticket(environment):
    env = environment

    ticket = issue_ticket(env)

    requested_at = request_deletion(env)

    recover_account(env, requested_at)

    assert_rejected(env, ticket)


def test_recovery_accepts_fresh_ticket(environment):
    env = environment
    client = env[0]

    requested_at = request_deletion(env)

    recover_account(env, requested_at)

    ticket = issue_ticket(env)

    with client.websocket_connect(
        f"{WS_URL}?ticket={ticket}&language=en"
    ) as socket:
        assert (
            socket.receive_json()["event"]
            == "presence_connected"
        )


@pytest.mark.parametrize("recover", [False, True])
def test_existing_socket_invalidated(environment, recover):
    env = environment
    client = env[0]

    ticket = issue_ticket(env)

    with client.websocket_connect(
        f"{WS_URL}?ticket={ticket}&language=en"
    ) as socket:
        assert (
            socket.receive_json()["event"]
            == "presence_connected"
        )

        requested_at = request_deletion(env)

        if recover:
            recover_account(env, requested_at)

        socket.send_json({"event": "heartbeat"})

        with pytest.raises(WebSocketDisconnect) as exc:
            for _ in range(10):
                socket.receive_json()

        assert exc.value.code == 4403


def test_finalized_account_rejects_ticket(environment):
    env = environment
    uid = env[2]

    ticket = issue_ticket(env)

    requested_at = request_deletion(env)

    with SessionLocal() as db:
        user = db.get(User, uid)

        user.deletion_requested_at = (
            requested_at - timedelta(days=31)
        )

        user.scheduled_deletion_at = (
            requested_at - timedelta(days=1)
        )

        db.commit()

        other_pending = db.scalar(
            select(User.id).where(
                User.is_deletion_requested.is_(True),
                User.id != uid,
            ).limit(1)
        )

        assert other_pending is None, (
            "Other pending accounts exist in the test database"
        )

        assert service.finalize_expired_accounts(db) == 1

        db.commit()

        user = db.get(User, uid)

        assert user.deleted_at is not None
        assert user.is_active is False

    assert_rejected(env, ticket)
