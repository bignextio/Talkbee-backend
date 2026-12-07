import jwt
from fastapi import Depends, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import bearer_scheme
from app.core.exceptions import LocalizedHTTPException
from app.core.security import decode_admin_access_token
from app.models.admin_user import AdminUser


def get_current_admin(credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme), db: Session = Depends(get_db)) -> AdminUser:
    unauthorized = LocalizedHTTPException(status_code=status.HTTP_401_UNAUTHORIZED, message_key="auth.unauthorized", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized
    try:
        admin_id = decode_admin_access_token(credentials.credentials)
    except jwt.InvalidTokenError:
        raise unauthorized
    admin = db.get(AdminUser, admin_id)
    if admin is None:
        raise unauthorized
    if not admin.is_active:
        raise LocalizedHTTPException(status_code=status.HTTP_403_FORBIDDEN, message_key="auth.account_inactive")
    return admin
