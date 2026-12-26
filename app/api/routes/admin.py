import bcrypt
import jwt
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from datetime import date
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.admin_dependencies import get_current_admin
from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.security import JWT_ACCESS_TOKEN_EXPIRE_MINUTES, create_admin_access_token, decode_admin_refresh_token
from app.models.admin_auth import AdminRefreshToken
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.services.admin_auth_service import register_admin_refresh_token, revoke_admin_refresh_token
from app.services.admin_audit_service import record_admin_write
from app.schemas.admin_app_users import AdminAppUserListResponse

from app.services.admin_app_user_service import (
    export_admin_app_users_csv,
    list_admin_app_users,
)

router = APIRouter(prefix="/api/v1/admin", tags=["Admin"])
_login_attempts: dict[str, deque[datetime]] = defaultdict(deque)
_LOGIN_LIMIT = 5
_LOGIN_WINDOW = timedelta(minutes=1)
_ROLES = {"super_admin", "admin", "support", "finance"}
_TOKEN_EXAMPLE = {"description": "Token pair.", "content": {"application/json": {"example": {"access_token": "<access>", "refresh_token": "<refresh>", "token_type": "bearer", "expires_in": 900}}}}
_AUDIT_EXAMPLE = {
    "description": "Matching audit records.",
    "content": {
        "application/json": {
            "example": [{
                "id": "00000000-0000-0000-0000-000000000001",
                "admin_id": "00000000-0000-0000-0000-000000000002",
                "action": "admin.update",
                "target_type": "admin",
                "target_id": "00000000-0000-0000-0000-000000000003",
                "before_json": {"is_active": True},
                "after_json": {"is_active": False},
                "ip_address": "127.0.0.1",
                "created_at": "2026-12-07T00:00:00Z",
            }]
        }
    },
}


class AdminLogin(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "admin@example.com", "password": "<password>"}]})
    email: EmailStr = Field(description="Admin account email address.")
    password: str = Field(min_length=1, description="Admin account password.")


class AdminRefresh(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"refresh_token": "<admin_refresh_token>"}]})
    refresh_token: str = Field(min_length=1, description="Admin refresh token for this session.")


class AdminCreate(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "support@example.com", "password": "<password>", "name": "Support", "role": "support"}]})
    email: EmailStr = Field(description="Unique admin email address.")
    password: str = Field(min_length=8, description="Initial password for this admin.")
    name: str = Field(min_length=1, max_length=255, description="Admin display name.")
    role: str = Field(description="Role: super_admin, admin, support, or finance.")


class AdminUpdate(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"role": "finance", "is_active": True}]})
    role: str | None = Field(default=None, description="New admin role.")
    is_active: bool | None = Field(default=None, description="Whether this admin can sign in.")


class PasswordReset(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"password": "<new_password>"}]})
    password: str = Field(min_length=8, description="Replacement admin password.")


class AdminPublic(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{"id": "00000000-0000-0000-0000-000000000001", "email": "admin@example.com", "name": "Admin", "role": "support", "is_active": True, "last_login_at": None}]})
    id: UUID
    email: str
    name: str
    role: str
    is_active: bool
    last_login_at: datetime | None


class TokenPair(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"access_token": "<access>", "refresh_token": "<refresh>", "token_type": "bearer", "expires_in": 900}]})
    access_token: str = Field(description="Admin audience access token.")
    refresh_token: str = Field(description="Admin refresh token for this session.")
    token_type: str = Field(description="Token type; always bearer.")
    expires_in: int = Field(description="Access token lifetime in seconds.")


class MessageResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"message": "Operation completed"}]})
    message: str = Field(description="Operation result message.")


class AuditEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [_AUDIT_EXAMPLE["content"]["application/json"]["example"][0]]})
    id: UUID
    admin_id: UUID
    action: str
    target_type: str
    target_id: str | None
    before_json: dict | None
    after_json: dict | None
    ip_address: str | None
    created_at: datetime


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode("ascii")


def _verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode("ascii"))
    except (ValueError, TypeError):
        return False


def _token_pair(db: Session, admin_id: UUID):
    return {"access_token": create_admin_access_token(admin_id), "refresh_token": register_admin_refresh_token(db, admin_id), "token_type": "bearer", "expires_in": JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60}


@router.post("/auth/login", response_model=TokenPair, summary="Log in an admin", description="Verifies an admin email and bcrypt password and returns admin scoped access and refresh tokens. Limited to five attempts per client IP per minute.", responses={401: {"description": "Invalid credentials or inactive account."}, 429: {"description": "Login rate limit exceeded."}})
def login(body: AdminLogin, request: Request, db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    key = request.client.host if request.client else "unknown"
    attempts = _login_attempts[key]
    while attempts and attempts[0] <= now - _LOGIN_WINDOW:
        attempts.popleft()
    if len(attempts) >= _LOGIN_LIMIT:
        raise HTTPException(429, "Too many login attempts")
    attempts.append(now)
    admin = db.scalar(select(AdminUser).where(AdminUser.email == body.email))
    if admin is None or not admin.is_active or not _verify_password(body.password, admin.hashed_password):
        raise HTTPException(401, "Invalid admin credentials")
    admin.last_login_at = now
    tokens = _token_pair(db, admin.id)
    db.commit()
    return tokens


@router.post("/auth/refresh", response_model=TokenPair, summary="Refresh admin tokens", description="Rotates a stored admin refresh token and returns a replacement admin token pair.", responses={401: {"description": "Invalid, expired, revoked, or inactive admin refresh token."}})
def refresh(body: AdminRefresh, db: Session = Depends(get_db)):
    try:
        admin_id, token_id = decode_admin_refresh_token(body.refresh_token)
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid admin refresh token")
    admin = db.get(AdminUser, admin_id)
    if admin is None or not admin.is_active or not revoke_admin_refresh_token(db, admin_id, token_id, body.refresh_token):
        db.rollback()
        raise HTTPException(401, "Invalid admin refresh token")
    tokens = _token_pair(db, admin.id)
    db.commit()
    return tokens


@router.post("/auth/logout", response_model=MessageResponse, summary="Log out an admin session", description="Revokes the supplied admin refresh token for this session.", responses={401: {"description": "Invalid or already revoked token."}})
def logout(body: AdminRefresh, db: Session = Depends(get_db)):
    try:
        admin_id, token_id = decode_admin_refresh_token(body.refresh_token)
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid admin refresh token")
    if not revoke_admin_refresh_token(db, admin_id, token_id, body.refresh_token):
        db.rollback()
        raise HTTPException(401, "Invalid admin refresh token")
    db.commit()
    return {"message": "Logged out"}


@router.get("/auth/me", response_model=AdminPublic, summary="Get the current admin", description="Returns the authenticated admin account identified by an admin access token.", responses={401: {"description": "Missing, invalid, or app-user token."}})
def me(admin: AdminUser = Depends(get_current_admin)):
    return admin


@router.get("/admins", response_model=list[AdminPublic], summary="List admin accounts", description="Lists admin accounts. Requires super_admin.", responses={403: {"description": "Super admin role required."}})
def list_admins(db: Session = Depends(get_db), _admin=Depends(require_permission("admins.read"))):
    return db.scalars(select(AdminUser).order_by(AdminUser.email)).all()


@router.post("/admins", response_model=AdminPublic, status_code=201, summary="Create an admin account", description="Creates a separate admin account with a bcrypt hashed password. Requires super_admin.", responses={403: {"description": "Super admin role required."}})
def create_admin(body: AdminCreate, request: Request, db: Session = Depends(get_db), current: AdminUser = Depends(require_permission("admins.create"))):
    if body.role not in _ROLES:
        raise HTTPException(422, "Invalid admin role")
    if db.scalar(select(AdminUser.id).where(AdminUser.email == body.email)):
        raise HTTPException(409, "Admin email already exists")
    admin = AdminUser(id=uuid4(), email=body.email, hashed_password=_hash_password(body.password), name=body.name, role=body.role, is_active=True)
    db.add(admin)
    record_admin_write(db, admin_id=current.id, action="admin.create", target_type="admin", target_id=admin.id, after={"email": admin.email, "name": admin.name, "role": admin.role, "is_active": True}, ip_address=request.client.host if request.client else None)
    db.commit()
    db.refresh(admin)
    return admin


@router.patch("/admins/{admin_id}", response_model=AdminPublic, summary="Update an admin account", description="Changes an admin role or active status. Deactivation revokes its refresh sessions. Requires super_admin.", responses={403: {"description": "Super admin role required."}, 404: {"description": "Admin not found."}})
def update_admin(admin_id: UUID = Path(description="Target admin account UUID."), body: AdminUpdate = ..., request: Request = ..., db: Session = Depends(get_db), current: AdminUser = Depends(require_permission("admins.update"))):
    admin = db.get(AdminUser, admin_id)
    if admin is None:
        raise HTTPException(404, "Admin not found")
    if body.role is not None and body.role not in _ROLES:
        raise HTTPException(422, "Invalid admin role")
    before = {"role": admin.role, "is_active": admin.is_active}
    if body.role is not None:
        admin.role = body.role
    if body.is_active is not None:
        admin.is_active = body.is_active
        if not admin.is_active:
            db.query(AdminRefreshToken).filter(AdminRefreshToken.admin_id == admin.id, AdminRefreshToken.revoked_at.is_(None)).update({"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False)
    record_admin_write(db, admin_id=current.id, action="admin.update", target_type="admin", target_id=admin.id, before=before, after={"role": admin.role, "is_active": admin.is_active}, ip_address=request.client.host if request.client else None)
    db.commit()
    db.refresh(admin)
    return admin


@router.post("/admins/{admin_id}/password-reset", response_model=MessageResponse, summary="Reset an admin password", description="Replaces an admin password with a bcrypt hash and revokes its refresh sessions. Requires super_admin.", responses={403: {"description": "Super admin role required."}, 404: {"description": "Admin not found."}})
def reset_admin_password(admin_id: UUID = Path(description="Target admin account UUID."), body: PasswordReset = ..., request: Request = ..., db: Session = Depends(get_db), current: AdminUser = Depends(require_permission("admins.reset_password"))):
    admin = db.get(AdminUser, admin_id)
    if admin is None:
        raise HTTPException(404, "Admin not found")
    admin.hashed_password = _hash_password(body.password)
    db.query(AdminRefreshToken).filter(AdminRefreshToken.admin_id == admin.id, AdminRefreshToken.revoked_at.is_(None)).update({"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False)
    record_admin_write(db, admin_id=current.id, action="admin.password_reset", target_type="admin", target_id=admin.id, ip_address=request.client.host if request.client else None)
    db.commit()
    return {"message": "Password reset"}


@router.get("/audit-logs", response_model=list[AuditEntry], summary="Search admin audit logs", description="Searches admin writes by actor, action, target, and UTC date range. Requires super_admin.", responses={403: {"description": "Super admin role required."}})
def audit_logs(admin_id: UUID | None = Query(None, description="Filter by acting admin UUID."), action: str | None = Query(None, description="Filter by action."), target_type: str | None = Query(None, description="Filter by target type."), target_id: str | None = Query(None, description="Filter by target identifier."), date_from: datetime | None = Query(None, description="Include records at or after this time."), date_to: datetime | None = Query(None, description="Include records at or before this time."), db: Session = Depends(get_db), _admin=Depends(require_permission("audit_logs.read"))):
    query = select(AdminAuditLog)
    if admin_id is not None: query = query.where(AdminAuditLog.admin_id == admin_id)
    if action is not None: query = query.where(AdminAuditLog.action == action)
    if target_type is not None: query = query.where(AdminAuditLog.target_type == target_type)
    if target_id is not None: query = query.where(AdminAuditLog.target_id == target_id)
    if date_from is not None: query = query.where(AdminAuditLog.created_at >= date_from)
    if date_to is not None: query = query.where(AdminAuditLog.created_at <= date_to)
    rows = db.scalars(query.order_by(AdminAuditLog.created_at.desc())).all()
    return [{"id": r.id, "admin_id": r.admin_id, "action": r.action, "target_type": r.target_type, "target_id": r.target_id, "before_json": r.before_json, "after_json": r.after_json, "ip_address": r.ip_address, "created_at": r.created_at} for r in rows]

@router.get(
    "/users",
    response_model=AdminAppUserListResponse,
    summary="List app users",
    description=(
        "Requires a Bearer access token and the users.read permission. Request body: none. "
        "Search and filters can be combined. "
        "Pagination totals count all matching users. The default order is newest "
        "signup first, with user ID used to break ties."
    ),
    responses={
        401: {"description": "A valid admin access token is required."},
        403: {"description": "The admin lacks the users.read permission."},
        422: {"description": "Invalid query parameter or signup date range."},
    },
)
def get_admin_app_users(
    request: Request,
    admin: AdminUser = Depends(require_permission("users.read")),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Users per page."),
    search: str | None = Query(
        default=None,
        description="Partial name, email, or phone, or an exact user UUID.",
    ),
    status: Literal["active", "inactive", "blocked", "deleted"] | None = Query(
        default=None,
        description="Filter by account status.",
    ),
    signup_from: date | None = Query(
        default=None,
        description="Include users who signed up on or after this UTC date.",
    ),
    signup_to: date | None = Query(
        default=None,
        description="Include users who signed up on or before this UTC date.",
    ),
    language: str | None = Query(
        default=None,
        description="Preferred language code, for example en or hi.",
    ),
    has_wallet_balance: bool | None = Query(
        default=None,
        description="True for a positive coin balance. False for zero coins or no wallet.",
    ),
    sort_by: Literal["created_at", "name", "email"] = Query(
        default="created_at",
        description="Field used to sort the results.",
    ),
    sort_order: Literal["asc", "desc"] = Query(
        default="desc",
        description="Sort direction.",
    ),
    db: Session = Depends(get_db),
) -> AdminAppUserListResponse:
    if signup_from and signup_to and signup_from > signup_to:
        raise HTTPException(
            status_code=422,
            detail="signup_from must be on or before signup_to.",
        )

    data = list_admin_app_users(
        db,
        page=page,
        limit=limit,
        search=search,
        status=status,
        signup_from=signup_from,
        signup_to=signup_to,
        language=language,
        has_wallet_balance=has_wallet_balance,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.list",
        target_type="user_search",
        after={
            "search": search,
            "status": status,
            "signup_from": signup_from.isoformat() if signup_from else None,
            "signup_to": signup_to.isoformat() if signup_to else None,
            "language": language,
            "has_wallet_balance": has_wallet_balance,
            "page": page,
            "limit": limit,
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
        ip_address=request.client.host if request and request.client else None,
    )
    db.commit()
    return AdminAppUserListResponse(message="Users retrieved successfully", data=data)


@router.get(
    "/users/export",
    summary="Export app users as CSV",
    description=(
        "Download all matching users in the selected order as CSV. Requires a Bearer access token "
        "and users.read permission. Request body: none. Signup dates are inclusive UTC dates."
    ),
    response_class=Response,
    responses={
        200: {
            "description": "CSV download of matching users.",
            "content": {
                "text/csv": {
                    "schema": {"type": "string"},
                    "example": "id,name,email,phone,status,preferred_language,created_at,has_wallet_balance\n",
                }
            },
        },
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.read."},
        422: {"description": "Invalid query parameter or signup date range."},
    },
)
def download_admin_app_users_csv(
    request: Request,
    admin: AdminUser = Depends(require_permission("users.read")),
    search: str | None = Query(default=None, description="Partial name, email, phone, or exact user UUID."),
    status: Literal["active", "inactive", "blocked", "deleted"] | None = Query(default=None, description="Filter by account status."),
    signup_from: date | None = Query(default=None, description="Inclusive earliest UTC signup date."),
    signup_to: date | None = Query(default=None, description="Inclusive latest UTC signup date."),
    language: str | None = Query(default=None, description="Preferred-language code, for example en or hi."),
    has_wallet_balance: bool | None = Query(default=None, description="True for positive balance; false for zero balance or no wallet."),
    sort_by: Literal["created_at", "name", "email"] = Query(default="created_at", description="Field used to sort the export."),
    sort_order: Literal["asc", "desc"] = Query(default="desc", description="Sort direction."),
    db: Session = Depends(get_db),
) -> Response:
    if signup_from and signup_to and signup_from > signup_to:
        raise HTTPException(status_code=422, detail="signup_from must be on or before signup_to.")

    content = export_admin_app_users_csv(
        db,
        search=search,
        status=status,
        signup_from=signup_from,
        signup_to=signup_to,
        language=language,
        has_wallet_balance=has_wallet_balance,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.export",
        target_type="user_export",
        after={
            "search": search,
            "status": status,
            "signup_from": signup_from.isoformat() if signup_from else None,
            "signup_to": signup_to.isoformat() if signup_to else None,
            "language": language,
            "has_wallet_balance": has_wallet_balance,
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
        ip_address=request.client.host if request and request.client else None,
    )
    db.commit()
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="talkbee-users.csv"'},
    )


from app.api.routes.admin_app_users import router as admin_app_users_router

router.include_router(admin_app_users_router)

from app.api.routes.admin_call_diagnostics import router as admin_call_diagnostics_router  # noqa: E402

router.include_router(admin_call_diagnostics_router)

from app.api.routes.admin_push_notifications import router as admin_push_notifications_router  # noqa: E402

router.include_router(admin_push_notifications_router)

from app.api.routes.admin_popups import router as admin_popups_router  # noqa: E402

router.include_router(admin_popups_router)

from app.api.routes.admin_app_versions import router as admin_app_versions_router  # noqa: E402

router.include_router(admin_app_versions_router)
