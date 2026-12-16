
"""Short-lived authorization tokens for account recovery."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt

from app.core.security import (
    JWT_SECRET_KEY,
    JWT_ALGORITHM,
    JWT_ISSUER,
    JWT_AUDIENCE,
)


RECOVERY_TOKEN_EXPIRE_SECONDS = 300
RECOVERY_TOKEN_AUDIENCE = f"{JWT_AUDIENCE}:account-recovery"
RECOVERY_TOKEN_TYPE = "account_recovery"


def _normalize_timestamp(value: datetime) -> str:
    """Preserve the exact deletion request timestamp."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")

    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def create_recovery_token(
    user_id: UUID,
    deletion_requested_at: datetime,
) -> str:
    """Create a token bound to a specific deletion request."""

    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(
            seconds=RECOVERY_TOKEN_EXPIRE_SECONDS
        ),
        "iss": JWT_ISSUER,
        "aud": RECOVERY_TOKEN_AUDIENCE,
        "token_type": RECOVERY_TOKEN_TYPE,
        "deletion_requested_at": _normalize_timestamp(
            deletion_requested_at
        ),
    }

    return jwt.encode(
        payload,
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM,
    )


def decode_recovery_token(
    token: str,
) -> tuple[UUID, datetime]:
    """Verify a recovery token and extract its request binding."""

    payload = jwt.decode(
        token,
        JWT_SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=RECOVERY_TOKEN_AUDIENCE,
        options={
            "require": [
                "sub",
                "iat",
                "exp",
                "iss",
                "aud",
                "token_type",
                "deletion_requested_at",
            ],
            "strict_aud": True,
        },
    )

    if payload["token_type"] != RECOVERY_TOKEN_TYPE:
        raise jwt.InvalidTokenError(
            "Invalid recovery token type."
        )

    try:
        user_id = UUID(payload["sub"])

        requested_at = datetime.fromisoformat(
            payload["deletion_requested_at"]
        )

        _normalize_timestamp(requested_at)

        issued_at = payload["iat"]
        expires_at = payload["exp"]

        if (
            type(issued_at) is not int
            or type(expires_at) is not int
            or expires_at <= issued_at
            or expires_at - issued_at
            > RECOVERY_TOKEN_EXPIRE_SECONDS
        ):
            raise ValueError("Invalid token lifetime.")

    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise jwt.InvalidTokenError(
            "Invalid recovery token payload."
        ) from exc

    return (
        user_id,
        requested_at.astimezone(timezone.utc),
    )
