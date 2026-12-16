
"""Unit tests for shared email provider cooldown."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.services import email_provider_cooldown as module


@pytest.fixture
def config():
    return Settings(
        _env_file=None,
        database_url="postgresql://localhost/unit_test",
        REDIS_URL="rediss://localhost:6379/0",
        REDIS_DISABLE_SSL_VERIFY=False,
    )


@pytest.fixture
def client(monkeypatch):
    connection = Mock()

    factory = Mock(return_value=connection)

    monkeypatch.setattr(
        module.Redis,
        "from_url",
        factory,
    )

    return connection


@pytest.mark.parametrize(
    "ttl,expected",
    [
        (-2, 0),
        (-1, None),
        (0, 1),
        (1, 1),
        (999, 1),
        (1000, 1),
        (1001, 2),
        (60000, 60),
        (3600000, 3600),
    ],
)
def test_remaining_seconds(config, client, ttl, expected):
    client.pttl.return_value = ttl

    cooldown = module.EmailProviderCooldown(config)

    assert cooldown.remaining_seconds() == expected

    client.pttl.assert_called_once_with(
        module.COOLDOWN_KEY
    )

    client.close.assert_called_once()


@pytest.mark.parametrize(
    "seconds,redis_result,expected",
    [
        (60, 60000, 60),
        (60, 120000, 120),
        (3600, 3600000, 3600),
        (86400, 86400000, 86400),
        (60, -1, None),
    ],
)
def test_extend_cooldown(
    config, client, seconds, redis_result, expected
):
    client.eval.return_value = redis_result

    cooldown = module.EmailProviderCooldown(config)

    assert cooldown.extend(seconds) == expected

    client.eval.assert_called_once_with(
        module.EXTEND_COOLDOWN_SCRIPT,
        1,
        module.COOLDOWN_KEY,
        seconds * 1000,
    )

    client.close.assert_called_once()


def test_excessive_delay_creates_hold(config, client):
    client.eval.return_value = -1

    cooldown = module.EmailProviderCooldown(config)

    assert cooldown.extend(
        module.MAX_COOLDOWN_SECONDS + 1
    ) is None

    client.eval.assert_called_once_with(
        module.EXTEND_COOLDOWN_SCRIPT,
        1,
        module.COOLDOWN_KEY,
        -1,
    )


@pytest.mark.parametrize(
    "seconds",
    [0, -1, True, 1.5, "60", None],
)
def test_invalid_duration(config, client, seconds):
    cooldown = module.EmailProviderCooldown(config)

    with pytest.raises(ValueError):
        cooldown.extend(seconds)

    client.eval.assert_not_called()


@pytest.mark.parametrize("operation", ["read", "write"])
def test_redis_failure_is_sanitized(
    config, client, operation
):
    client.pttl.side_effect = RuntimeError(
        "Sensitive Redis credentials"
    )

    client.eval.side_effect = RuntimeError(
        "Sensitive Redis credentials"
    )

    cooldown = module.EmailProviderCooldown(config)

    with pytest.raises(
        module.EmailCooldownUnavailableError
    ) as exc:
        if operation == "read":
            cooldown.remaining_seconds()
        else:
            cooldown.extend(60)

    assert "Sensitive Redis credentials" not in str(
        exc.value
    )

    assert exc.value.__suppress_context__

    client.close.assert_called_once()


def test_missing_redis_configuration(
    config, client
):
    config.REDIS_URL = ""

    cooldown = module.EmailProviderCooldown(config)

    with pytest.raises(
        module.EmailCooldownUnavailableError
    ):
        cooldown.remaining_seconds()

    client.pttl.assert_not_called()


@pytest.mark.skipif(
    os.getenv("RUN_EMAIL_COOLDOWN_REDIS_TESTS") != "1",
    reason="Requires the isolated local Redis instance",
)
def test_concurrent_cooldowns_persist_across_clients(monkeypatch):
    url = "redis://127.0.0.1:6380/0"
    config = Settings(_env_file=None, database_url="postgresql://localhost/unit_test", REDIS_URL=url)
    key = f"test:email-cooldown:{uuid4().hex}"
    monkeypatch.setattr(module, "COOLDOWN_KEY", key)
    durations = (30, 60, 90, 120)
    barrier = Barrier(len(durations))

    def extend(seconds):
        client = module.EmailProviderCooldown(config)
        barrier.wait(timeout=10)
        return client.extend(seconds)

    with module.Redis.from_url(url, socket_timeout=3, socket_connect_timeout=3) as redis:
        assert not redis.exists(key)
        try:
            with ThreadPoolExecutor(max_workers=len(durations)) as pool:
                observed = list(pool.map(extend, durations))
            assert max(observed) == max(durations)
            fresh = module.EmailProviderCooldown(config)
            assert 110 <= fresh.remaining_seconds() <= 120
            assert fresh.extend(1) >= 110
            assert fresh.extend(module.MAX_COOLDOWN_SECONDS + 1) is None
            assert module.EmailProviderCooldown(config).extend(60) is None
            assert redis.pttl(key) == -1
        finally:
            redis.delete(key)
