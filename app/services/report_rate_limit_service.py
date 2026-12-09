"""Redis-backed rate limiting for report submissions."""

import logging
from uuid import UUID

from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.user import User


logger = logging.getLogger(__name__)


RATE_LIMIT_SCRIPT = """
local key = KEYS[1]
local max_requests = tonumber(ARGV[1])
local window_seconds = tonumber(ARGV[2])

local current = tonumber(redis.call('GET', key) or '0')

if current >= max_requests then
    local ttl = redis.call('TTL', key)

    if ttl < 0 then
        redis.call('EXPIRE', key, window_seconds)
        ttl = window_seconds
    end

    return {0, ttl}
end

local count = redis.call('INCR', key)

if count == 1 or redis.call('TTL', key) < 0 then
    redis.call('EXPIRE', key, window_seconds)
end

return {1, redis.call('TTL', key)}
"""


def get_report_rate_limit_key(user_id: UUID) -> str:
    """Return the Redis key for an authenticated account."""

    return f"talkbee:reports:rate_limit:{user_id}"


async def check_report_rate_limit(
    redis_client: Redis,
    user_id: UUID,
) -> None:
    """Enforce the configured report submission limit."""

    key = get_report_rate_limit_key(user_id)

    try:
        result = await redis_client.eval(
            RATE_LIMIT_SCRIPT,
            1,
            key,
            settings.REPORT_RATE_LIMIT_MAX_REQUESTS,
            settings.REPORT_RATE_LIMIT_WINDOW_SECONDS,
        )

        allowed, retry_after = result

        allowed = int(allowed)
        retry_after = max(1, int(retry_after))

        if allowed not in (0, 1):
            raise ValueError("Invalid rate limiter result")

    except (RedisError, TypeError, ValueError) as exc:
        logger.error(
            "Report rate limiter unavailable: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.rate_limit_unavailable",
        ) from exc

    if allowed == 0:
        raise LocalizedHTTPException(
            status_code=429,
            message_key="reports.rate_limit_exceeded",
            headers={
                "Retry-After": str(retry_after),
            },
        )


async def enforce_report_rate_limit(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> None:
    """FastAPI dependency for authenticated report submissions."""

    redis_client = getattr(
        request.app.state,
        "redis",
        None,
    )

    if redis_client is None:
        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.rate_limit_unavailable",
        )

    await check_report_rate_limit(
        redis_client=redis_client,
        user_id=current_user.id,
    )