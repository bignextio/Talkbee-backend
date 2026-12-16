"""Live Redis integration tests for WebSocket tickets."""

import asyncio
import json
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.core.config import settings
from app.services.presence_service import (
    PresenceService,
    TICKET_KEY_PREFIX,
)


TEST_REDIS_URL = "redis://127.0.0.1:6380/0"

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_WEBSOCKET_REDIS_TESTS") != "1",
    reason="Explicit opt-in required for live Redis tests",
)


def run_redis_test(scenario):
    assert str(settings.REDIS_URL) == TEST_REDIS_URL, (
        "Unsafe Redis configuration"
    )

    async def run():
        client = Redis.from_url(
            TEST_REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )

        keys = []
        presence = PresenceService(client)

        async def create_ticket(user_id, cutoff):
            ticket = await presence.create_websocket_ticket(
                user_id,
                tokens_invalidated_at=cutoff,
            )

            keys.append(f"{TICKET_KEY_PREFIX}{ticket}")

            return ticket

        try:
            assert await client.ping()

            await scenario(
                client,
                presence,
                create_ticket,
                keys,
            )

        finally:
            try:
                if keys:
                    await client.delete(*keys)
                    assert await client.exists(*keys) == 0
            finally:
                await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("with_cutoff", [False, True])
def test_live_ticket_payload_and_ttl(with_cutoff):
    async def scenario(client, presence, create_ticket, keys):
        user_id = uuid4()

        cutoff = (
            datetime.now(timezone.utc)
            if with_cutoff
            else None
        )

        ticket = await create_ticket(user_id, cutoff)

        key = f"{TICKET_KEY_PREFIX}{ticket}"

        raw = await client.get(key)

        assert raw is not None

        assert json.loads(raw) == {
            "user_id": str(user_id),
            "tokens_invalidated_at": (
                cutoff.isoformat()
                if cutoff is not None
                else None
            ),
        }

        ttl = await client.ttl(key)

        assert 0 < ttl <= presence.ticket_ttl_seconds

        assert await presence.consume_websocket_ticket(
            ticket
        ) == (user_id, cutoff)

        assert await client.exists(key) == 0

    run_redis_test(scenario)


def test_live_ticket_cannot_be_reused():
    async def scenario(client, presence, create_ticket, keys):
        user_id = uuid4()
        cutoff = datetime.now(timezone.utc)

        ticket = await create_ticket(user_id, cutoff)

        assert await presence.consume_websocket_ticket(
            ticket
        ) == (user_id, cutoff)

        assert await presence.consume_websocket_ticket(
            ticket
        ) is None

    run_redis_test(scenario)


def test_live_ticket_concurrent_consumption():
    async def scenario(client, presence, create_ticket, keys):
        user_id = uuid4()
        cutoff = datetime.now(timezone.utc)

        ticket = await create_ticket(user_id, cutoff)

        results = await asyncio.gather(
            *[
                presence.consume_websocket_ticket(ticket)
                for _ in range(20)
            ]
        )

        assert results.count((user_id, cutoff)) == 1
        assert results.count(None) == 19

    run_redis_test(scenario)


@pytest.mark.parametrize(
    "payload_type",
    ["legacy", "malformed", "missing_cutoff", "naive_cutoff"],
)
def test_live_invalid_ticket_rejected(payload_type):
    async def scenario(client, presence, create_ticket, keys):
        user_id = uuid4()

        ticket = uuid4().hex
        key = f"{TICKET_KEY_PREFIX}{ticket}"

        payloads = {
            "legacy": str(user_id),
            "malformed": "invalid-json",
            "missing_cutoff": json.dumps({
                "user_id": str(user_id),
            }),
            "naive_cutoff": json.dumps({
                "user_id": str(user_id),
                "tokens_invalidated_at": "2026-12-15T10:00:00",
            }),
        }

        assert await client.set(
            key,
            payloads[payload_type],
            ex=30,
            nx=True,
        )

        keys.append(key)

        assert await presence.consume_websocket_ticket(
            ticket
        ) is None

        assert await client.exists(key) == 0

    run_redis_test(scenario)


def test_live_expired_ticket_rejected():
    async def scenario(client, presence, create_ticket, keys):
        ticket = await create_ticket(
            uuid4(),
            datetime.now(timezone.utc),
        )

        key = f"{TICKET_KEY_PREFIX}{ticket}"

        assert await client.expire(key, 1)

        await asyncio.sleep(1.5)

        assert await client.exists(key) == 0

        assert await presence.consume_websocket_ticket(
            ticket
        ) is None

    run_redis_test(scenario)
