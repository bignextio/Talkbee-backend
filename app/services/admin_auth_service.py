import hashlib
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.security import JWT_REFRESH_TOKEN_EXPIRE_DAYS, create_admin_refresh_token, decode_admin_refresh_token
from app.models.admin_auth import AdminRefreshToken


def hash_admin_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def register_admin_refresh_token(db: Session, admin_id: UUID) -> str:
    token = create_admin_refresh_token(admin_id)
    decoded_admin_id, token_id = decode_admin_refresh_token(token)
    db.add(AdminRefreshToken(id=token_id, admin_id=decoded_admin_id,
        token_hash=hash_admin_refresh_token(token),
        expires_at=datetime.now(timezone.utc) + timedelta(days=JWT_REFRESH_TOKEN_EXPIRE_DAYS)))
    return token


def revoke_admin_refresh_token(db: Session, admin_id: UUID, token_id: UUID, token: str) -> bool:
    now = datetime.now(timezone.utc)
    result = db.execute(update(AdminRefreshToken).where(
        AdminRefreshToken.id == token_id, AdminRefreshToken.admin_id == admin_id,
        AdminRefreshToken.token_hash == hash_admin_refresh_token(token),
        AdminRefreshToken.revoked_at.is_(None), AdminRefreshToken.expires_at > now,
    ).values(revoked_at=now))
    return result.rowcount == 1
