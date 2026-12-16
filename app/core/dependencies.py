from uuid import UUID

import jwt

from fastapi import Depends, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.account_status import (
    is_account_suspended,
    is_account_pending_deletion,
    is_account_deleted,
    is_account_recovery_expired,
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
    """Return a localized authentication error."""

    return LocalizedHTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        message_key="auth.unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _get_verified_access_claims(
    credentials: HTTPAuthorizationCredentials | None,
) -> dict:
    """Validate the supplied Bearer access token."""

    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
    ):
        raise _unauthorized()

    try:
        return decode_access_token_claims(
            credentials.credentials
        )

    except jwt.InvalidTokenError as exc:
        raise _unauthorized() from exc


def _enforce_account_deletion_restrictions(
    user: User,
    claims: dict,
) -> None:
    """Block deleted accounts and invalidated sessions."""

    if is_account_deleted(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="account_deletion.already_deleted",
        )

    if is_account_pending_deletion(user):

        if is_account_recovery_expired(user):
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                message_key="account_deletion.recovery_expired",
            )

        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="account_deletion.pending",
        )

    if is_access_token_invalidated(
        claims,
        user.tokens_invalidated_at,
    ):
        raise _unauthorized()


# ==================================================
# GET CURRENT USER
# ==================================================


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        bearer_scheme
    ),
    db: Session = Depends(get_db),
) -> User:
    """Require an authenticated and eligible user."""

    claims = _get_verified_access_claims(
        credentials
    )

    user_id = UUID(claims["sub"])

    user = db.get(User, user_id)

    if user is None:
        raise _unauthorized()

    _enforce_account_deletion_restrictions(
        user,
        claims,
    )

    if not user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_inactive",
        )

    # BIGNEXT-35: Temporary suspension enforcement.
    if is_account_suspended(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_suspended",
        )

    return user


# ==================================================
# GET AUTHENTICATED USER
# ==================================================


def get_authenticated_user(
    credentials: HTTPAuthorizationCredentials | None = Security(
        bearer_scheme
    ),
    db: Session = Depends(get_db),
) -> User | None:
    """Validate the Bearer access token and look up its subject."""

    claims = _get_verified_access_claims(
        credentials
    )

    user_id = UUID(claims["sub"])

    user = db.get(User, user_id)

    if user is not None:

        _enforce_account_deletion_restrictions(
            user,
            claims,
        )

        # Preserve existing BIGNEXT-35 behaviour.
        if (
            user.is_active
            and is_account_suspended(user)
        ):
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                message_key="auth.account_suspended",
            )

    return user


def get_current_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Require an active, non-suspended administrator."""

    # BIGNEXT-35: Administrator authorization
    if current_user.role != "admin":
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.admin_required",
        )

    return current_user