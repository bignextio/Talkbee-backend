"""Unit tests for report submission rate limiting."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException
from app.services.report_rate_limit_service import (
    RATE_LIMIT_SCRIPT,
    check_report_rate_limit,
    enforce_report_rate_limit,
    get_report_rate_limit_key,
)


@pytest.fixture
def user_id():
    return uuid4()


@pytest.fixture
def redis_client():
    return AsyncMock()


def test_rate_limit_key(user_id):
    assert get_report_rate_limit_key(user_id) == (
        f"talkbee:reports:rate_limit:{user_id}"
    )


def test_different_users_have_different_keys():
    assert get_report_rate_limit_key(uuid4()) != (
        get_report_rate_limit_key(uuid4())
    )


def test_request_within_limit(redis_client, user_id):
    redis_client.eval.return_value = [1, 3600]

    asyncio.run(
        check_report_rate_limit(redis_client, user_id)
    )

    redis_client.eval.assert_awaited_once_with(
        RATE_LIMIT_SCRIPT,
        1,
        get_report_rate_limit_key(user_id),
        settings.REPORT_RATE_LIMIT_MAX_REQUESTS,
        settings.REPORT_RATE_LIMIT_WINDOW_SECONDS,
    )


def test_rate_limit_exceeded(redis_client, user_id):
    redis_client.eval.return_value = [0, 1800]

    with pytest.raises(LocalizedHTTPException) as exc:
        asyncio.run(
            check_report_rate_limit(redis_client, user_id)
        )

    assert exc.value.status_code == 429
    assert exc.value.message_key == (
        "reports.rate_limit_exceeded"
    )
    assert exc.value.headers["Retry-After"] == "1800"


@pytest.mark.parametrize("ttl", [0, -1, -2])
def test_retry_after_minimum_one_second(
    redis_client,
    user_id,
    ttl,
):
    redis_client.eval.return_value = [0, ttl]

    with pytest.raises(LocalizedHTTPException) as exc:
        asyncio.run(
            check_report_rate_limit(redis_client, user_id)
        )

    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "1"


def test_redis_failure(redis_client, user_id):
    redis_client.eval.side_effect = RedisError(
        "Redis unavailable"
    )

    with pytest.raises(LocalizedHTTPException) as exc:
        asyncio.run(
            check_report_rate_limit(redis_client, user_id)
        )

    assert exc.value.status_code == 503
    assert exc.value.message_key == (
        "reports.rate_limit_unavailable"
    )


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        [1],
        [2, 3600],
        ["invalid", 3600],
        [1, "invalid"],
    ],
)
def test_invalid_redis_response(
    redis_client,
    user_id,
    result,
):
    redis_client.eval.return_value = result

    with pytest.raises(LocalizedHTTPException) as exc:
        asyncio.run(
            check_report_rate_limit(redis_client, user_id)
        )

    assert exc.value.status_code == 503


def test_missing_redis_connection(user_id):
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace()
        )
    )

    user = SimpleNamespace(id=user_id)

    with pytest.raises(LocalizedHTTPException) as exc:
        asyncio.run(
            enforce_report_rate_limit(request, user)
        )

    assert exc.value.status_code == 503
    assert exc.value.message_key == (
        "reports.rate_limit_unavailable"
    )


def test_dependency_uses_authenticated_user(
    redis_client,
    user_id,
):
    redis_client.eval.return_value = [1, 3600]

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                redis=redis_client
            )
        )
    )

    user = SimpleNamespace(id=user_id)

    asyncio.run(
        enforce_report_rate_limit(request, user)
    )

    redis_client.eval.assert_awaited_once_with(
        RATE_LIMIT_SCRIPT,
        1,
        get_report_rate_limit_key(user_id),
        settings.REPORT_RATE_LIMIT_MAX_REQUESTS,
        settings.REPORT_RATE_LIMIT_WINDOW_SECONDS,
    )


def test_custom_rate_limit_configuration(
    redis_client,
    user_id,
    monkeypatch,
):
    monkeypatch.setattr(
        settings,
        "REPORT_RATE_LIMIT_MAX_REQUESTS",
        10,
    )

    monkeypatch.setattr(
        settings,
        "REPORT_RATE_LIMIT_WINDOW_SECONDS",
        120,
    )

    redis_client.eval.return_value = [1, 120]

    asyncio.run(
        check_report_rate_limit(redis_client, user_id)
    )

    redis_client.eval.assert_awaited_once_with(
        RATE_LIMIT_SCRIPT,
        1,
        get_report_rate_limit_key(user_id),
        10,
        120,
    )