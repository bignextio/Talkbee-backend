
"""Application-scoped asynchronous Redis connection management."""

from redis.asyncio import Redis
from app.core.config import settings


class RedisConnectionManager:
    """Own one Redis client and its shared asynchronous connection pool."""

    def __init__(self, redis_url: str | None = None) -> None:
        self._redis_url = (
            redis_url if redis_url is not None else settings.REDIS_URL
        )
        self.client: Redis | None = None

    async def connect(self) -> Redis:
        """Create the shared pool and verify Redis connectivity."""

        if not self._redis_url.strip():
            raise RuntimeError("REDIS_URL is required for host presence")

        if (
            settings.HOST_PRESENCE_TTL_SECONDS
            <= settings.HOST_PRESENCE_HEARTBEAT_SECONDS
            + settings.HOST_PRESENCE_RECONNECT_GRACE_SECONDS
        ):
            raise RuntimeError(
                "HOST_PRESENCE_TTL_SECONDS must exceed heartbeat plus reconnect grace"
            )

        client = None

        try:
            redis_options = {
                "decode_responses": True,
                "socket_connect_timeout": 5,
                "socket_timeout": 5,
                "health_check_interval": 30,
            }

            # TEMPORARY: Disable certificate verification only
            # for local development against the current self-signed endpoint.
            if settings.REDIS_DISABLE_SSL_VERIFY:
                redis_options["ssl_cert_reqs"] = "none"

            client = Redis.from_url(
                self._redis_url,
                **redis_options,
            )

            await client.ping()

        except Exception as exc:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass

            raise RuntimeError(
                f"Unable to connect to Redis: {type(exc).__name__}: {exc}"
            ) from exc

        self.client = client
        return client

    async def close(self) -> None:
        """Close the Redis client and its connection pool."""

        if self.client is not None:
            await self.client.aclose()
            self.client = None
