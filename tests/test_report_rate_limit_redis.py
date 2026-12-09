"""Integration tests for report rate limiting using local Redis."""

import asyncio
import os
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException
from app.services.report_rate_limit_service import (
    check_report_rate_limit,
    get_report_rate_limit_key,
)


TEST_REDIS_URL = "redis://127.0.0.1:6380/0"


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_REPORT_REDIS_TESTS") != "1",
    reason="Explicit opt-in required for Redis integration tests",
)


@pytest.fixture(autouse=True)
def rate_limit_settings(monkeypatch):
    monkeypatch.setattr(
        settings,
        "REPORT_RATE_LIMIT_MAX_REQUESTS",
        5,
    )

    monkeypatch.setattr(
        settings,
        "REPORT_RATE_LIMIT_WINDOW_SECONDS",
        3600,
    )


def run_redis_test(scenario):
    """Run a scenario using isolated test user IDs."""

    async def run():
        client = Redis.from_url(
            TEST_REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )

        user_ids = [uuid4(), uuid4()]

        keys = [
            get_report_rate_limit_key(user_id)
            for user_id in user_ids
        ]

        try:
            assert await client.ping()
            await scenario(client, *user_ids)

        finally:
            try:
                await client.delete(*keys)
            finally:
                await client.aclose()

    asyncio.run(run())


# --------------------------------------------------
# Submission limit
# --------------------------------------------------


def test_first_five_requests_allowed():

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        key = get_report_rate_limit_key(user_id)

        assert int(await client.get(key)) == 5

    run_redis_test(scenario)


def test_sixth_request_rejected():

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        with pytest.raises(LocalizedHTTPException) as exc:
            await check_report_rate_limit(
                client,
                user_id,
            )

        assert exc.value.status_code == 429
        assert exc.value.message_key == (
            "reports.rate_limit_exceeded"
        )

        retry_after = int(
            exc.value.headers["Retry-After"]
        )

        assert 1 <= retry_after <= 3600

    run_redis_test(scenario)


# --------------------------------------------------
# Independent user counters
# --------------------------------------------------


def test_different_users_have_independent_limits():

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        with pytest.raises(LocalizedHTTPException) as exc:
            await check_report_rate_limit(
                client,
                user_id,
            )

        assert exc.value.status_code == 429

        await check_report_rate_limit(
            client,
            other_user_id,
        )

        first_key = get_report_rate_limit_key(user_id)

        second_key = get_report_rate_limit_key(
            other_user_id
        )

        assert int(await client.get(first_key)) == 5
        assert int(await client.get(second_key)) == 1

    run_redis_test(scenario)


# --------------------------------------------------
# Expiration
# --------------------------------------------------


def test_rate_limit_key_has_expiration():

    async def scenario(client, user_id, other_user_id):

        await check_report_rate_limit(
            client,
            user_id,
        )

        key = get_report_rate_limit_key(user_id)

        ttl = await client.ttl(key)

        assert 0 < ttl <= 3600

    run_redis_test(scenario)


def test_counter_resets_after_expiration(monkeypatch):

    monkeypatch.setattr(
        settings,
        "REPORT_RATE_LIMIT_WINDOW_SECONDS",
        2,
    )

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        key = get_report_rate_limit_key(user_id)

        assert int(await client.get(key)) == 5

        # Wait for Redis to expire the test key.
        for _ in range(50):
            if not await client.exists(key):
                break

            await asyncio.sleep(0.1)

        assert not await client.exists(key)

        await check_report_rate_limit(
            client,
            user_id,
        )

        assert int(await client.get(key)) == 1

    run_redis_test(scenario)


# --------------------------------------------------
# Rejected requests
# --------------------------------------------------


def test_rejected_requests_do_not_increase_counter():

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        for _ in range(3):

            with pytest.raises(LocalizedHTTPException) as exc:
                await check_report_rate_limit(
                    client,
                    user_id,
                )

            assert exc.value.status_code == 429

        key = get_report_rate_limit_key(user_id)

        assert int(await client.get(key)) == 5

    run_redis_test(scenario)


def test_rejected_requests_do_not_extend_expiration():

    async def scenario(client, user_id, other_user_id):

        for _ in range(5):
            await check_report_rate_limit(
                client,
                user_id,
            )

        key = get_report_rate_limit_key(user_id)

        # Shorten the test key's TTL to detect a reset.
        await client.expire(key, 120)

        ttl_before = await client.pttl(key)

        with pytest.raises(LocalizedHTTPException) as exc:
            await check_report_rate_limit(
                client,
                user_id,
            )

        assert exc.value.status_code == 429

        ttl_after = await client.pttl(key)

        assert 0 < ttl_after <= ttl_before

    run_redis_test(scenario)


# --------------------------------------------------
# Concurrent requests
# --------------------------------------------------


def test_concurrent_requests_cannot_bypass_limit():

    async def scenario(client, user_id, other_user_id):

        async def submit():

            try:
                await check_report_rate_limit(
                    client,
                    user_id,
                )

                return 200

            except LocalizedHTTPException as exc:
                return exc.status_code

        results = await asyncio.gather(
            *(submit() for _ in range(20))
        )

        assert results.count(200) == 5
        assert results.count(429) == 15

        key = get_report_rate_limit_key(user_id)

        assert int(await client.get(key)) == 5

    run_redis_test(scenario)


# --------------------------------------------------
# Missing expiration recovery
# --------------------------------------------------


def test_counter_without_expiration_is_repaired():

    async def scenario(client, user_id, other_user_id):

        key = get_report_rate_limit_key(user_id)

        await client.set(key, 2)

        assert await client.ttl(key) == -1

        await check_report_rate_limit(
            client,
            user_id,
        )

        assert int(await client.get(key)) == 3

        assert 0 < await client.ttl(key) <= 3600

    run_redis_test(scenario)