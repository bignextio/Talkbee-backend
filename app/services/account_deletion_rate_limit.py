"""Redis rate limits for the public account deletion endpoints.

Keys use the keyed email hash, never the raw email. Limits apply the same
way whether or not the email belongs to an account.
"""

from dataclasses import dataclass

from redis.asyncio import Redis

from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

PREFIX = "talkbee:account_deletion"
HOUR = 3600

REQUESTS_PER_EMAIL_PER_HOUR = 3
REQUESTS_PER_IP_PER_HOUR = 10
CONFIRMS_PER_IP_PER_HOUR = 20
RESEND_GAP_SECONDS = 60


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int = 0


async def _hit(redis: Redis, key: str, limit: int, window: int) -> Decision:
    allowed, ttl = await redis.eval(RATE_LIMIT_SCRIPT, 1, key, limit, window)
    allowed, ttl = int(allowed), max(1, int(ttl))
    if allowed not in (0, 1):
        raise ValueError("Invalid rate limiter result")
    return Decision(allowed=bool(allowed), retry_after=0 if allowed else ttl)


async def request_ip_limit(redis: Redis, ip: str | None) -> Decision:
    return await _hit(redis, f"{PREFIX}:request:ip:{ip or 'unknown'}", REQUESTS_PER_IP_PER_HOUR, HOUR)


async def request_email_limit(redis: Redis, email_hash: str) -> Decision:
    return await _hit(redis, f"{PREFIX}:request:email:{email_hash}", REQUESTS_PER_EMAIL_PER_HOUR, HOUR)


async def confirm_ip_limit(redis: Redis, ip: str | None) -> Decision:
    return await _hit(redis, f"{PREFIX}:confirm:ip:{ip or 'unknown'}", CONFIRMS_PER_IP_PER_HOUR, HOUR)


async def start_resend_gap(redis: Redis, email_hash: str) -> int:
    """Start the resend gap; returns 0, or the seconds left of a running gap."""
    key = f"{PREFIX}:request:gap:{email_hash}"
    if await redis.set(key, "1", ex=RESEND_GAP_SECONDS, nx=True):
        return 0
    ttl = int(await redis.ttl(key))
    return ttl if ttl > 0 else 1
