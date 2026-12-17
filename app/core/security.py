import os
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
from dotenv import load_dotenv
from pwdlib import PasswordHash


load_dotenv()


JWT_SECRET_KEY = os.environ["JWT_SECRET_KEY"]
JWT_ALGORITHM = "HS256"
JWT_ISSUER = os.environ["JWT_ISSUER"]
JWT_AUDIENCE = os.environ["JWT_AUDIENCE"]
ADMIN_JWT_AUDIENCE = f"{JWT_AUDIENCE}:admin"

JWT_ACCESS_TOKEN_EXPIRE_MINUTES = int(
    os.environ["JWT_ACCESS_TOKEN_EXPIRE_MINUTES"]
)

if len(JWT_SECRET_KEY) < 32:
    raise ValueError("JWT_SECRET_KEY must be at least 32 characters")

if JWT_ACCESS_TOKEN_EXPIRE_MINUTES <= 0:
    raise ValueError("JWT expiration must be positive")

JWT_REFRESH_TOKEN_EXPIRE_DAYS = int(
    os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "7")
)


def create_access_token(user_id: UUID, token_version: int = 0) -> str:
    if isinstance(token_version, bool) or not isinstance(token_version, int) or token_version < 0:
        raise ValueError("token_version must be a non-negative integer")

    now = datetime.now(timezone.utc)

    expires_at = now + timedelta(
        minutes=JWT_ACCESS_TOKEN_EXPIRE_MINUTES
    )

    payload = {
        "sub": str(user_id),
        "iat": now,
        "iat_us": _datetime_to_microseconds(now),
        "exp": expires_at,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "token_type": "access",
        "ver": token_version,
    }

    return jwt.encode(
        payload,
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM,
    )

def _datetime_to_microseconds(value: datetime) -> int:
    """Convert an aware datetime to Unix microseconds."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            "Timestamp must include a timezone."
        )

    epoch = datetime(
        1970, 1, 1, tzinfo=timezone.utc
    )

    delta = value.astimezone(timezone.utc) - epoch

    return (
        delta.days * 86400 * 1_000_000
        + delta.seconds * 1_000_000
        + delta.microseconds
    )


def decode_access_token_claims(token: str) -> dict:
    """Validate a user access token and return its claims."""
    payload = jwt.decode(
        token,
        JWT_SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={
            "require": [
                "sub",
                "iat",
                "exp",
                "iss",
                "aud",
                "token_type",
            ]
        },
    )

    if payload["token_type"] != "access":
        raise jwt.InvalidTokenError(
            "Invalid token type"
        )

    try:
        UUID(payload["sub"])

    except (ValueError, TypeError, AttributeError) as exc:
        raise jwt.InvalidTokenError(
            "Invalid user identifier"
        ) from exc

    issued_at = payload["iat"]

    if type(issued_at) is not int or issued_at < 0:
        raise jwt.InvalidTokenError(
            "Invalid token issuance timestamp"
        )

    if "iat_us" in payload:
        issued_at_us = payload["iat_us"]

        if (
            type(issued_at_us) is not int
            or issued_at_us < 0
            or issued_at_us // 1_000_000 != issued_at
        ):
            raise jwt.InvalidTokenError(
                "Invalid precise token issuance timestamp"
            )

    token_version = payload.get("ver", 0)
    if type(token_version) is not int or token_version < 0:
        raise jwt.InvalidTokenError("Invalid access token version")

    return payload


def decode_access_token_state(token: str) -> tuple[UUID, int]:
    """Return the subject and token version from a verified app-user token."""

    payload = decode_access_token_claims(token)
    return UUID(payload["sub"]), payload.get("ver", 0)


def decode_access_token(token: str) -> UUID:
    """Validate an access token and return its user UUID."""

    payload = decode_access_token_claims(token)

    return UUID(payload["sub"])


def is_access_token_invalidated(
    payload: dict,
    tokens_invalidated_at: datetime | None,
) -> bool:
    """Check verified token claims against the account cutoff.

    Legacy tokens without microsecond timestamps are
    rejected when their issuance second is ambiguous.
    """

    if tokens_invalidated_at is None:
        return False

    cutoff_us = _datetime_to_microseconds(
        tokens_invalidated_at
    )

    issued_at_us = payload.get("iat_us")

    if issued_at_us is None:
        issued_at_us = payload["iat"] * 1_000_000

    return issued_at_us <= cutoff_us


def decode_admin_access_token(token: str) -> UUID:
    payload = jwt.decode(
        token,
        JWT_SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=ADMIN_JWT_AUDIENCE,
        options={"require": ["sub", "iat", "exp", "iss", "aud", "token_type", "scope"]},
    )

    if payload["token_type"] != "access" or payload["scope"] != "admin":
        raise jwt.InvalidTokenError("Expected an admin access token")

    try:
        return UUID(payload["sub"])
    except (ValueError, TypeError, AttributeError) as exc:
        raise jwt.InvalidTokenError("Invalid admin identifier") from exc


def create_refresh_token(user_id: UUID) -> str:
    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(days=JWT_REFRESH_TOKEN_EXPIRE_DAYS),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "token_type": "refresh",
        "jti": str(uuid4()),
    }

    return jwt.encode(
        payload,
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM,
    )

def decode_refresh_token(token: str) -> tuple[UUID, str]:
    payload = jwt.decode(
        token,
        JWT_SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={
            "require": [
                "sub",
                "iat",
                "exp",
                "iss",
                "aud",
                "token_type",
                "jti",
            ]
        },
    )

    if payload.get("token_type") != "refresh":
        raise jwt.InvalidTokenError("Not a refresh token")

    try:
        user_id = UUID(payload["sub"])
        token_id = UUID(payload["jti"])
    except (ValueError, TypeError, KeyError) as exc:
        raise jwt.InvalidTokenError(
            "Invalid refresh token payload"
        ) from exc

    return user_id, str(token_id)


password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    """Hash a password securely using Argon2."""
    validate_password(password)
    return password_hash.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its stored hash."""
    return password_hash.verify(plain_password, hashed_password)


def validate_password(password: str) -> bool:
    """Validate minimum password requirements."""
    if len(password) < 8:
        raise ValueError("Password must contain at least 8 characters.")

    if not any(char.isupper() for char in password):
        raise ValueError("Password must contain an uppercase letter.")

    if not any(char.islower() for char in password):
        raise ValueError("Password must contain a lowercase letter.")

    if not any(char.isdigit() for char in password):
        raise ValueError("Password must contain a number.")

    if not any(not char.isalnum() for char in password):
        raise ValueError("Password must contain a special character.")

    return True

def create_admin_access_token(admin_id: UUID) -> str:
    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(admin_id),
        "iat": now,
        "exp": now + timedelta(minutes=JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
        "iss": JWT_ISSUER,
        "aud": ADMIN_JWT_AUDIENCE,
        "scope": "admin",
        "token_type": "access",
    }

    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def create_admin_refresh_token(admin_id: UUID) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({
        "sub": str(admin_id), "iat": now,
        "exp": now + timedelta(days=JWT_REFRESH_TOKEN_EXPIRE_DAYS),
        "iss": JWT_ISSUER, "aud": ADMIN_JWT_AUDIENCE,
        "scope": "admin", "token_type": "refresh", "jti": str(uuid4()),
    }, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_admin_refresh_token(token: str) -> tuple[UUID, UUID]:
    payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER, audience=ADMIN_JWT_AUDIENCE,
        options={"require": ["sub", "iat", "exp", "iss", "aud", "token_type", "jti", "scope"]})
    if payload["token_type"] != "refresh" or payload["scope"] != "admin":
        raise jwt.InvalidTokenError("Expected an admin refresh token")
    try:
        return UUID(payload["sub"]), UUID(payload["jti"])
    except (ValueError, TypeError, KeyError) as exc:
        raise jwt.InvalidTokenError("Invalid admin refresh token payload") from exc
