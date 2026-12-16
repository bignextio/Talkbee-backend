'''Shared Redis cooldown for email provider delivery.'''

from contextlib import contextmanager
from urllib.parse import urlsplit

from redis import Redis

from app.core.config import Settings


MAX_COOLDOWN_SECONDS = 100 * 365 * 24 * 60 * 60

COOLDOWN_KEY = "talkbee:email:resend:cooldown"


class EmailCooldownUnavailableError(RuntimeError):
    '''Shared cooldown storage is unavailable.'''


EXTEND_COOLDOWN_SCRIPT = '''
local current = redis.call("PTTL", KEYS[1])
local requested = tonumber(ARGV[1])

-- Preserve an existing indefinite operator hold.
if current == -1 then
    return -1
end

-- A negative requested duration creates an indefinite hold.
if requested == -1 then
    redis.call("SET", KEYS[1], "hold")
    return -1
end

-- Never shorten an existing cooldown.
if current >= requested then
    return current
end

redis.call("SET", KEYS[1], "cooldown", "PX", requested)
return requested
'''


class EmailProviderCooldown:
    '''Coordinate provider restrictions across processes.'''

    def __init__(self, config: Settings):
        self.config = config

    @contextmanager
    def _connection(self):
        client = None

        try:
            url = self.config.REDIS_URL

            if not url.strip():
                raise ValueError("Redis configuration missing.")

            scheme = urlsplit(url).scheme

            if scheme not in ("redis", "rediss"):
                raise ValueError("Unsupported Redis scheme.")

            options = {
                "decode_responses": True,
                "socket_connect_timeout": 5,
                "socket_timeout": 5,
            }

            if scheme == "rediss":
                options["ssl_cert_reqs"] = (
                    "none"
                    if self.config.REDIS_DISABLE_SSL_VERIFY
                    else "required"
                )

            client = Redis.from_url(url, **options)

            yield client

        except Exception:
            raise EmailCooldownUnavailableError(
                "Email cooldown storage unavailable."
            ) from None

        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def remaining_seconds(self) -> int | None:
        '''Return zero if clear, None for an indefinite hold.'''

        with self._connection() as client:
            remaining = client.pttl(COOLDOWN_KEY)

            if remaining == -2:
                return 0

            if remaining == -1:
                return None

            if type(remaining) is not int or remaining < 0:
                raise ValueError("Invalid cooldown state.")

            return max(1, (remaining + 999) // 1000)

    def extend(self, seconds: int) -> int | None:
        '''Atomically extend a cooldown without shortening it.'''

        if type(seconds) is not int or seconds <= 0:
            raise ValueError("Invalid cooldown duration.")

        milliseconds = (
            -1
            if seconds > MAX_COOLDOWN_SECONDS
            else seconds * 1000
        )

        with self._connection() as client:
            remaining = client.eval(
                EXTEND_COOLDOWN_SCRIPT,
                1,
                COOLDOWN_KEY,
                milliseconds,
            )

            if remaining == -1:
                return None

            if type(remaining) is not int or remaining <= 0:
                raise ValueError("Invalid cooldown response.")

            return (remaining + 999) // 1000
