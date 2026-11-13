import hashlib
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.security import (
    JWT_REFRESH_TOKEN_EXPIRE_DAYS,
    create_refresh_token,
    decode_refresh_token,
)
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
) -> bool:
    now = datetime.now(timezone.utc)

    result = db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.id == token_id,
            RefreshToken.token_hash == hash_refresh_token(token),
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > now,
        )
        .values(revoked_at=now)
    )

    return result.rowcount == 1