from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.account_status import (
    is_account_deleted,
    is_account_pending_deletion,
    is_account_recovery_expired,
    is_account_suspended,
)
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.security import (
    decode_access_token_claims,
    is_access_token_invalidated,
)
from app.models.user import User
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService


bearer_scheme = HTTPBearer(auto_error=False)


def get_livekit_service(request: Request) -> LiveKitService:
    """Return the LiveKit client initialized by the application lifespan."""

    service = getattr(request.app.state, "livekit_service", None)
    if service is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message_key="common.livekit_unavailable",
        )
    return service


def get_presence_service(request: Request) -> PresenceService:
    """Return the Redis-backed presence service initialized by lifespan."""

    service = getattr(request.app.state, "presence_service", None)
    if service is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message_key="common.presence_unavailable",
        )
    return service


def _unauthorized() -> LocalizedHTTPException:
    return LocalizedHTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        message_key="auth.unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _get_verified_access_claims(
    credentials: HTTPAuthorizationCredentials | None,
) -> dict:
    """Validate the supplied Bearer app-user access token."""

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    try:
        return decode_access_token_claims(credentials.credentials)
    except jwt.InvalidTokenError as exc:
        raise _unauthorized() from exc


def _enforce_user_account_restrictions(user: User, claims: dict) -> None:
    """Enforce block, deletion, and both token-revocation mechanisms."""

    if getattr(user, "blocked_at", None) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is blocked.",
        )

    if is_account_deleted(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="account_deletion.already_deleted",
        )

    if is_account_pending_deletion(user):
        message_key = (
            "account_deletion.recovery_expired"
            if is_account_recovery_expired(user)
            else "account_deletion.pending"
        )
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key=message_key,
        )

    token_version = claims.get("ver", 0)
    current_token_version = getattr(user, "token_version", 0) or 0
    if token_version != current_token_version:
        raise _unauthorized()

    if is_access_token_invalidated(
        claims,
        getattr(user, "tokens_invalidated_at", None),
    ):
        raise _unauthorized()


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Require an authenticated, active, and eligible app user."""

    claims = _get_verified_access_claims(credentials)
    user = db.get(User, UUID(claims["sub"]))
    if user is None:
        raise _unauthorized()

    _enforce_user_account_restrictions(user, claims)

    if not user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_inactive",
        )
    if is_account_suspended(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_suspended",
        )
    return user


def get_authenticated_user(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """Authenticate the token and return its account when it still exists."""

    claims = _get_verified_access_claims(credentials)
    user = db.get(User, UUID(claims["sub"]))
    if user is None:
        return None

    _enforce_user_account_restrictions(user, claims)

    # Preserve the existing optional-user behavior for inactive accounts,
    # while continuing to reject active accounts under suspension.
    if user.is_active and is_account_suspended(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_suspended",
        )
    return user


def get_current_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Require an active, non-suspended app-user administrator."""

    if current_user.role != "admin":
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.admin_required",
        )
    return current_user
