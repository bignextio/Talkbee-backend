import jwt

from fastapi import Depends, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.account_status import is_account_suspended
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.security import decode_access_token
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


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:

    unauthorized = LocalizedHTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        message_key="auth.unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized

    try:
        user_id = decode_access_token(credentials.credentials)
    except jwt.InvalidTokenError:
        raise unauthorized

    user = db.get(User, user_id)

    if user is None:
        raise unauthorized

    if not user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_inactive",
        )

    # BIGNEXT-35: Temporary account suspension enforcement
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
    """Validate the bearer access token and look up its subject."""

    unauthorized = LocalizedHTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        message_key="auth.unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized

    try:
        user_id = decode_access_token(credentials.credentials)
    except jwt.InvalidTokenError:
        raise unauthorized

    user = db.get(User, user_id)

    # BIGNEXT-35: Temporary account suspension enforcement
    if (
        user is not None
        and user.is_active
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