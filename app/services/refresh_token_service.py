import hashlib
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from app.core.security import (
    JWT_REFRESH_TOKEN_EXPIRE_DAYS,
    create_refresh_token,
    decode_refresh_token,
)
from app.core.config import settings
from app.models.refresh_token import RefreshToken


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_refresh_token(
    db: Session,
    user_id: UUID,
) -> str:
    token = create_refresh_token(user_id)
    decoded_user_id, token_id = decode_refresh_token(token)

    expires_at = datetime.now(timezone.utc) + timedelta(
        days=JWT_REFRESH_TOKEN_EXPIRE_DAYS
    )

    db_token = RefreshToken(
        id=UUID(token_id),
        user_id=decoded_user_id,
        token_hash=hash_refresh_token(token),
        expires_at=expires_at,
    )

    db.add(db_token)
    return token


def revoke_refresh_token(
    db: Session,
    token_id: UUID,
    token: str,
    *,
    rotation: bool = False,
) -> bool:
    """Revoke a live refresh token; True if it was live.

    With rotation=True (the /auth/refresh exchange) a token that was itself
    exchanged within REFRESH_TOKEN_REUSE_GRACE_SECONDS also counts, as long
    as the token it was exchanged for is still live: the phone that sent it
    never received, or is still waiting for, the replacement. A token ended
    by logout or an admin action never gets this grace.
    """
    now = datetime.now(timezone.utc)
    values = {"revoked_at": now}
    if rotation:
        # The database clock, so it matches the replacement's created_at.
        values["rotated_at"] = func.now()

    result = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == token_id,
            RefreshToken.token_hash == hash_refresh_token(token),
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > now,
        )
        .values(**values)
    )

    if result.rowcount == 1:
        return True
    return rotation and _recently_rotated(db, token_id, token, now)


def _recently_rotated(db: Session, token_id: UUID, token: str, now: datetime) -> bool:
    grace = settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS
    if grace <= 0:
        return False
    rotated = db.execute(
        select(RefreshToken.user_id, RefreshToken.rotated_at).where(
            RefreshToken.id == token_id,
            RefreshToken.token_hash == hash_refresh_token(token),
            RefreshToken.rotated_at.is_not(None),
            RefreshToken.rotated_at >= func.now() - timedelta(seconds=grace),
            RefreshToken.expires_at > now,
        )
    ).first()
    if rotated is None:
        return False
    user_id, rotated_at = rotated
    successor = select(RefreshToken.id).where(
        RefreshToken.user_id == user_id,
        RefreshToken.revoked_at.is_(None),
        RefreshToken.expires_at > now,
        RefreshToken.created_at >= rotated_at,
    )
    return bool(db.scalar(select(exists(successor))))


# ============================================================
# BIGNEXT-35: Account-wide refresh token revocation
# ============================================================

def revoke_all_refresh_tokens(
    db: Session,
    user_id: UUID,
    *,
    now: datetime | None = None,
) -> int:
    """Revoke all unrevoked refresh tokens for an account.

    Used by administrator moderation actions when an account
    is temporarily suspended or permanently deactivated.

    Existing revoked tokens remain unchanged.

    The calling service or route owns the database transaction.
    This function does not commit or roll back.

    Returns the number of refresh tokens revoked.
    """

    revoked_at = now if now is not None else datetime.now(
        timezone.utc
    )

    if (
        revoked_at.tzinfo is None
        or revoked_at.utcoffset() is None
    ):
        raise ValueError(
            "Revocation timestamp must include a timezone."
        )

    revoked_at = revoked_at.astimezone(timezone.utc)

    result = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=revoked_at)
    )

    return result.rowcount
