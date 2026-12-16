
'''Atomic Redis storage for account deletion verification.'''

from uuid import UUID

from redis import Redis

from app.services.account_deletion_otp_security import (
    OTP_TTL_SECONDS,
    OTP_RESEND_SECONDS,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_SENDS_PER_HOUR,
    OTP_RATE_LIMIT_WINDOW_SECONDS,
    AUTHORIZATION_TTL_SECONDS,
    hash_authorization_token,
)


class OTPStorageUnavailableError(RuntimeError):
    '''OTP storage could not be accessed safely.'''


class OTPRateLimitError(RuntimeError):
    '''OTP submission limit reached.'''

    def __init__(self, retry_after_seconds: int):
        super().__init__("OTP submission limit reached.")
        self.retry_after_seconds = retry_after_seconds


class InvalidDeletionOTPError(RuntimeError):
    '''OTP is invalid, expired or unavailable.'''


class InvalidDeletionAuthorizationError(RuntimeError):
    '''Deletion authorization is invalid or expired.'''


# All keys for one account share a Redis cluster hash slot.

def account_keys(user_id: UUID) -> tuple[str, str, str, str]:
    if not isinstance(user_id, UUID):
        raise ValueError("Invalid account identifier.")

    prefix = "talkbee:account-deletion:{" + str(user_id) + "}"

    return (
        prefix + ":challenge",
        prefix + ":resend",
        prefix + ":rate",
        prefix + ":authorization",
    )


ISSUE_SCRIPT = '''
local resend_ttl = redis.call("TTL", KEYS[2])

if resend_ttl == -1 then
    return -3600
end

if resend_ttl >= 0 then
    return -math.max(1, resend_ttl)
end

local count = tonumber(redis.call("GET", KEYS[3]) or "0")

if count >= tonumber(ARGV[7]) then
    local rate_ttl = redis.call("TTL", KEYS[3])
    if rate_ttl < 0 then
        return -3600
    end
    return -math.max(1, rate_ttl)
end

local updated = redis.call("INCR", KEYS[3])

if updated == 1 then
    redis.call("EXPIRE", KEYS[3], ARGV[8])
end

redis.call("SET", KEYS[2], "1", "EX", ARGV[6])

redis.call("DEL", KEYS[1], KEYS[4])

redis.call(
    "HSET", KEYS[1],
    "challenge_id", ARGV[1],
    "binding", ARGV[2],
    "digest", ARGV[3],
    "attempts", "0",
    "state", "pending"
)

redis.call("EXPIRE", KEYS[1], ARGV[5])

return 1
'''


ACTIVATE_SCRIPT = '''
if redis.call("HGET", KEYS[1], "challenge_id") ~= ARGV[1] then
    return 0
end

if redis.call("HGET", KEYS[1], "state") ~= "pending" then
    return 0
end

local remaining = redis.call("PTTL", KEYS[1])
if remaining < 1000 or remaining > tonumber(ARGV[2]) then
    return 0
end

redis.call("HSET", KEYS[1], "state", "active")

return remaining
'''


DISCARD_SCRIPT = '''
if redis.call("HGET", KEYS[1], "challenge_id") == ARGV[1] then
    redis.call("DEL", KEYS[1])
    return 1
end

return 0
'''


VERIFY_SCRIPT = '''
if redis.call("HGET", KEYS[1], "challenge_id") ~= ARGV[1] then
    return 0
end

if redis.call("HGET", KEYS[1], "binding") ~= ARGV[2] then
    return 0
end

if redis.call("HGET", KEYS[1], "state") ~= "active" then
    return 0
end

if redis.call("PTTL", KEYS[1]) <= 0 then
    return 0
end

local attempts = tonumber(
    redis.call("HGET", KEYS[1], "attempts") or "0"
)

if attempts >= tonumber(ARGV[4]) then
    redis.call("DEL", KEYS[1])
    return 0
end

if redis.call("HGET", KEYS[1], "digest") ~= ARGV[3] then
    attempts = redis.call("HINCRBY", KEYS[1], "attempts", 1)

    if attempts >= tonumber(ARGV[4]) then
        redis.call("DEL", KEYS[1])
    end

    return 0
end

redis.call(
    "SET", KEYS[2],
    ARGV[2] .. ":" .. ARGV[5],
    "EX", ARGV[6]
)

redis.call("DEL", KEYS[1])

return 1
'''


CONSUME_SCRIPT = '''
local stored = redis.call("GET", KEYS[1])

if not stored then
    return 0
end

if redis.call("PTTL", KEYS[1]) <= 0 then
    return 0
end

if stored ~= ARGV[1] then
    return 0
end

redis.call("DEL", KEYS[1])

return 1
'''


class AccountDeletionOTPStore:
    '''Redis-backed OTP lifecycle with atomic transitions.'''

    def __init__(self, redis_client: Redis):
        self.redis = redis_client

    def _eval(self, script, keys, *args):
        try:
            result = self.redis.eval(
                script,
                len(keys),
                *keys,
                *args,
            )

            if type(result) is not int:
                raise ValueError("Unexpected Redis response.")

            return result

        except Exception:
            raise OTPStorageUnavailableError(
                "OTP storage unavailable."
            ) from None

    def issue(
        self,
        *,
        user_id: UUID,
        challenge_id: str,
        binding: str,
        digest: str,
    ) -> None:
        result = self._eval(
            ISSUE_SCRIPT,
            account_keys(user_id),
            challenge_id,
            binding,
            digest,
            OTP_MAX_ATTEMPTS,
            OTP_TTL_SECONDS,
            OTP_RESEND_SECONDS,
            OTP_MAX_SENDS_PER_HOUR,
            OTP_RATE_LIMIT_WINDOW_SECONDS,
        )

        if result < 0:
            raise OTPRateLimitError(-result)

        if result != 1:
            raise OTPStorageUnavailableError(
                "OTP challenge could not be created."
            )

    def activate(
        self,
        user_id: UUID,
        challenge_id: str,
    ) -> int:
        result = self._eval(
            ACTIVATE_SCRIPT,
            (account_keys(user_id)[0],),
            challenge_id,
            OTP_TTL_SECONDS * 1000,
        )

        if result == 0:
            raise InvalidDeletionOTPError(
                "OTP challenge is unavailable."
            )
        if not 1000 <= result <= OTP_TTL_SECONDS * 1000:
            raise OTPStorageUnavailableError("Invalid challenge lifetime.")
        return result

    def discard(
        self,
        user_id: UUID,
        challenge_id: str,
    ) -> None:
        self._eval(
            DISCARD_SCRIPT,
            (account_keys(user_id)[0],),
            challenge_id,
        )

    def get_challenge_id(
        self,
        user_id: UUID,
    ) -> str:
        try:
            value = self.redis.hget(
                account_keys(user_id)[0],
                "challenge_id",
            )
        except Exception:
            raise OTPStorageUnavailableError(
                "OTP storage unavailable."
            ) from None

        if value is None:
            raise InvalidDeletionOTPError(
                "OTP is invalid or expired."
            )

        if (
            not isinstance(value, str)
            or len(value) != 32
            or any(c not in "0123456789abcdef" for c in value)
        ):
            raise OTPStorageUnavailableError(
                "Invalid OTP storage response."
            )

        return value

    def verify(
        self,
        *,
        user_id: UUID,
        challenge_id: str,
        binding: str,
        digest: str,
        authorization_token: str,
    ) -> None:
        keys = account_keys(user_id)

        result = self._eval(
            VERIFY_SCRIPT,
            (keys[0], keys[3]),
            challenge_id,
            binding,
            digest,
            OTP_MAX_ATTEMPTS,
            hash_authorization_token(
                authorization_token
            ),
            AUTHORIZATION_TTL_SECONDS,
        )

        if result != 1:
            raise InvalidDeletionOTPError(
                "OTP is invalid or expired."
            )

    def consume_authorization(
        self,
        *,
        user_id: UUID,
        binding: str,
        authorization_token: str,
    ) -> None:
        try:
            digest = hash_authorization_token(
                authorization_token
            )
        except ValueError:
            raise InvalidDeletionAuthorizationError(
                "Deletion authorization is invalid."
            ) from None

        result = self._eval(
            CONSUME_SCRIPT,
            (account_keys(user_id)[3],),
            binding + ":" + digest,
        )

        if result != 1:
            raise InvalidDeletionAuthorizationError(
                "Deletion authorization is invalid or expired."
            )
