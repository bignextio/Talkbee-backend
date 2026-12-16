
"""Cryptographic helpers for account deletion email verification."""

import hashlib
import hmac
import json
import secrets

from datetime import datetime, timezone
from uuid import UUID


OTP_LENGTH = 6
OTP_TTL_SECONDS = 300
OTP_RESEND_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
OTP_MAX_SENDS_PER_HOUR = 5
OTP_RATE_LIMIT_WINDOW_SECONDS = 3600

AUTHORIZATION_TTL_SECONDS = 300

PURPOSE = "account-deletion-email-verification-v1"


def normalize_email(email: str) -> str:
    """Match the normalization used by the User model."""

    if not isinstance(email, str):
        raise ValueError("Invalid email address.")

    normalized = email.strip().casefold()

    if (
        not normalized
        or len(normalized) > 255
        or "@" not in normalized
        or any(char.isspace() for char in normalized)
        or any(ord(char) < 32 for char in normalized)
        or chr(127) in normalized
    ):
        raise ValueError("Invalid email address.")

    return normalized


def generate_otp() -> str:
    """Generate a cryptographically secure six-digit OTP."""

    return f"{secrets.randbelow(10 ** OTP_LENGTH):06d}"


def generate_challenge_id() -> str:
    """Generate a unique challenge identifier."""

    return secrets.token_hex(16)


def generate_authorization_token() -> str:
    """Generate a 256-bit opaque authorization token."""

    return secrets.token_urlsafe(32)


def build_account_binding(
    user_id: UUID,
    email: str,
    tokens_invalidated_at: datetime | None,
) -> str:
    """Bind verification to account identity and token lifecycle."""

    if not isinstance(user_id, UUID):
        raise ValueError("Invalid account identifier.")

    cutoff = None

    if tokens_invalidated_at is not None:
        if (
            tokens_invalidated_at.tzinfo is None
            or tokens_invalidated_at.utcoffset() is None
        ):
            raise ValueError("Invalid token cutoff.")

        cutoff = tokens_invalidated_at.astimezone(
            timezone.utc
        ).isoformat(timespec="microseconds")

    payload = json.dumps(
        [
            PURPOSE,
            str(user_id),
            normalize_email(email),
            cutoff,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()


def hash_otp(
    *,
    secret: bytes,
    account_binding: str,
    challenge_id: str,
    otp: str,
) -> str:
    """Create a keyed OTP digest without storing plaintext."""

    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValueError("OTP signing secret is invalid.")

    if (
        not isinstance(otp, str)
        or len(otp) != OTP_LENGTH
        or not otp.isascii()
        or not otp.isdigit()
    ):
        raise ValueError("Invalid OTP format.")

    payload = json.dumps(
        [
            PURPOSE,
            "otp",
            account_binding,
            challenge_id,
            otp,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )

    return hmac.new(
        secret,
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def hash_authorization_token(token: str) -> str:
    """Hash a high-entropy authorization token for storage."""

    if (
        not isinstance(token, str)
        or len(token) != 43
        or not token.isascii()
        or any(
            not (char.isalnum() or char in "-_")
            for char in token
        )
    ):
        raise ValueError("Invalid authorization token.")

    return hashlib.sha256(
        (PURPOSE + ":authorization:" + token).encode("ascii")
    ).hexdigest()
