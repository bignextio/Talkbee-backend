from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.models.refresh_token import RefreshToken
from app.models.referral import ReferralCode
from app.models.user import User
from app.models.user_profile import UserProfile
from app.models.wallet import Wallet
from app.schemas.admin_app_users import (
    AdminAppUserDetailResponse,
    AdminUserBlockRequest,
    AdminUserCallResponse,
    AdminUserDeleteResponse,
    AdminUserMutationResponse,
    AdminUserTransactionResponse,
    AdminUserUpdateRequest,
)
from app.services.admin_app_user_service import (
    get_admin_app_user_detail,
    get_admin_user_calls,
    get_admin_user_transactions,
    user_list_item,
)
from app.services.admin_audit_service import record_admin_write
from app.services.offer_behavior_service import _aware


router = APIRouter(prefix="/users", tags=["Admin"])


def _get_user_or_404(db: Session, user_id: UUID) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    return user


def _status(user: User) -> str:
    if user.deleted_at is not None:
        return "deleted"
    if user.blocked_at is not None:
        return "blocked"
    return "active" if user.is_active else "inactive"


def _user_response(db: Session, user: User) -> dict:
    balance = db.scalar(
        select(Wallet.balance_coins).where(Wallet.user_id == user.id)
    ) or 0
    return user_list_item(user, int(balance))


def _revoke_user_sessions(db: Session, user: User) -> None:
    """Invalidate existing access tokens and revoke every live refresh token."""
    user.token_version += 1
    db.query(RefreshToken).filter(
        RefreshToken.user_id == user.id,
        RefreshToken.revoked_at.is_(None),
    ).update(
        {"revoked_at": datetime.now(timezone.utc)},
        synchronize_session=False,
    )


def _apply_status(db: Session, user: User, new_status: str) -> None:
    old_status = _status(user)
    if old_status == new_status:
        return

    if new_status == "blocked":
        user.blocked_at = datetime.now(timezone.utc)
        user.is_active = True
    elif new_status == "inactive":
        user.blocked_at = None
        user.is_active = False
    elif new_status == "active":
        user.blocked_at = None
        user.is_active = True
    else:
        raise HTTPException(status_code=422, detail="Invalid user status.")

    # Versioning invalidates old access tokens after blocking and reactivation.
    _revoke_user_sessions(db, user)


def _apply_admin_deletion(db: Session, user_id: UUID) -> tuple[User, dict]:
    """Lock and terminally anonymise a user, leaving commit ownership to caller."""

    # Serialize terminal deletion with user deletion requests, recovery,
    # and the scheduled worker, all of which lock this same user row.
    user = db.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    if user.deleted_at is not None:
        raise HTTPException(status_code=409, detail="User is already deleted.")

    before = {
        "status": _status(user),
        "is_deletion_requested": user.is_deletion_requested,
    }
    deleted_at = datetime.now(timezone.utc)
    user.deleted_at = deleted_at
    user.is_active = False
    user.blocked_at = None
    # Admin deletion supersedes a pending recoverable request. Clearing the
    # request timestamps also makes any queued reminder ineligible for send.
    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None
    user.deletion_reason = None
    user.deletion_feedback = None
    user.tokens_invalidated_at = max(
        deleted_at,
        (_aware(user.tokens_invalidated_at) or deleted_at).astimezone(timezone.utc),
    )
    user.updated_at = deleted_at
    user.name = "Deleted user"
    user.email = f"deleted+{user.id}@invalid.talkbee"
    user.google_id = None
    user.password_hash = None
    user.phone = None
    user.profile_picture = None
    user.last_login_at = None

    profile = db.get(UserProfile, user.id)
    if profile is not None:
        profile.username = f"deleted-{user.id}"
        profile.date_of_birth = None
        profile.gender = None
        profile.bio = None

    # Disable the deleted user's referral code without removing referral history.
    db.query(ReferralCode).filter(ReferralCode.user_id == user.id).update(
        {"is_active": False}, synchronize_session=False
    )
    _revoke_user_sessions(db, user)
    return user, before


@router.get(
    "/{user_id}",
    response_model=AdminAppUserDetailResponse,
    summary="Get an app user profile",
    description=(
        "Returns profile, wallet balance, call totals, referral information, "
        "report count, and last login. Reports are counted from user_reports. "
        "Requires a Bearer access token and users.read permission. Request body: none."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.read."},
        404: {"description": "User not found."},
    },
)
def get_user(
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.read")),
):
    user = _get_user_or_404(db, user_id)
    response = AdminAppUserDetailResponse(
        message="User retrieved successfully",
        data=get_admin_app_user_detail(db, user),
    )
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.detail.read",
        target_type="user",
        target_id=user.id,
        after={"result": "found"},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return response


@router.get(
    "/{user_id}/calls",
    response_model=AdminUserCallResponse,
    summary="Get an app user's call history",
    description=(
        "Returns paginated calls where this user was the caller or host, without duplicates. "
        "Requires a Bearer access token and users.read permission. Request body: none."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.read."},
        404: {"description": "User not found."},
    },
)
def get_user_calls(
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Maximum calls to return, from 1 to 100."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.read")),
):
    user = _get_user_or_404(db, user_id)
    response = AdminUserCallResponse(
        message="User calls retrieved successfully",
        data=get_admin_user_calls(db, user, page=page, limit=limit),
    )
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.calls.read",
        target_type="user",
        target_id=user.id,
        after={"page": page, "limit": limit},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return response


@router.get(
    "/{user_id}/transactions",
    response_model=AdminUserTransactionResponse,
    summary="Get an app user's wallet transaction history",
    description=(
        "Returns this user's wallet transactions in reverse chronological order. "
        "Requires a Bearer access token and users.read permission. Request body: none."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.read."},
        404: {"description": "User not found."},
    },
)
def get_user_transactions(
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Maximum transactions to return, from 1 to 100."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.read")),
):
    user = _get_user_or_404(db, user_id)
    response = AdminUserTransactionResponse(
        message="User transactions retrieved successfully",
        data=get_admin_user_transactions(db, user, page=page, limit=limit),
    )
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.transactions.read",
        target_type="user",
        target_id=user.id,
        after={"page": page, "limit": limit},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return response


@router.post(
    "/{user_id}/block",
    response_model=AdminUserMutationResponse,
    summary="Block an app user",
    description=(
        "Requires users.block. Revokes refresh sessions and invalidates "
        "previously issued access tokens. Requires a Bearer access token. "
        "Request body: JSON containing a meaningful nonblank reason."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.block."},
        404: {"description": "User not found."},
        409: {"description": "Deleted users cannot be blocked."},
    },
)
def block_user(
    body: AdminUserBlockRequest,
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.block")),
):
    user = _get_user_or_404(db, user_id)
    if user.deleted_at is not None:
        raise HTTPException(status_code=409, detail="Deleted users cannot be blocked.")
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="A non-empty block reason is required.")

    before = {"status": _status(user)}
    _apply_status(db, user, "blocked")
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.block",
        target_type="user",
        target_id=user.id,
        before=before,
        after={"status": "blocked", "reason": reason},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    db.refresh(user)
    return AdminUserMutationResponse(
        message="User blocked; existing sessions were revoked.",
        data=_user_response(db, user),
    )


@router.post(
    "/{user_id}/unblock",
    response_model=AdminUserMutationResponse,
    summary="Unblock an app user",
    description=(
        "Clears the block. Previously revoked tokens remain invalid, so the "
        "user must sign in again. Requires a Bearer access token and users.block permission. Request body: none."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.block."},
        404: {"description": "User not found."},
        409: {"description": "User is not blocked or has been deleted."},
    },
)
def unblock_user(
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.block")),
):
    user = _get_user_or_404(db, user_id)
    if user.deleted_at is not None:
        raise HTTPException(status_code=409, detail="Deleted users cannot be unblocked.")
    if user.blocked_at is None:
        raise HTTPException(status_code=409, detail="User is not blocked.")

    before = {"status": "blocked"}
    _apply_status(db, user, "active")
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.unblock",
        target_type="user",
        target_id=user.id,
        before=before,
        after={"status": "active"},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    db.refresh(user)
    return AdminUserMutationResponse(
        message="User unblocked. A fresh login is required.",
        data=_user_response(db, user),
    )


@router.patch(
    "/{user_id}",
    response_model=AdminUserMutationResponse,
    summary="Update an app user",
    description=(
        "Only name, language, and status can be changed. Use the block endpoint "
        "to block (with a reason) and the unblock endpoint to unblock. "
        "Requires a Bearer access token and users.update permission. Request body: JSON with one or more allowed fields."
    ),
    dependencies=[Depends(require_permission("users.update"))],
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "The admin lacks users.update."},
        404: {"description": "User not found."},
        409: {"description": "Deleted users cannot be edited."},
        422: {"description": "Invalid fields, language, or status."},
    },
)
def update_user(
    body: AdminUserUpdateRequest,
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.update")),
):
    user = _get_user_or_404(db, user_id)
    if user.deleted_at is not None:
        raise HTTPException(status_code=409, detail="Deleted users cannot be edited.")

    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide at least one supported field.")

    requested_status = changes.pop("status", None)
    if "status" in body.model_fields_set and requested_status is None:
        raise HTTPException(status_code=422, detail="status cannot be null.")
    if "language" in changes:
        changes["preferred_language"] = changes.pop("language")

    before = {
        "name": user.name,
        "preferred_language": user.preferred_language,
        "status": _status(user),
    }
    for field, value in changes.items():
        setattr(user, field, value)

    if requested_status is not None:
        if requested_status == "blocked":
            raise HTTPException(
                status_code=422,
                detail="Use the block endpoint and provide a reason.",
            )
        if _status(user) == "blocked":
            raise HTTPException(
                status_code=422,
                detail="Use the unblock endpoint to restore a blocked account.",
            )
        _apply_status(db, user, requested_status)

    after = {
        "name": user.name,
        "preferred_language": user.preferred_language,
        "status": _status(user),
    }
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.update",
        target_type="user",
        target_id=user.id,
        before=before,
        after=after,
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    db.refresh(user)
    return AdminUserMutationResponse(
        message="User updated.",
        data=_user_response(db, user),
    )


@router.delete(
    "/{user_id}",
    response_model=AdminUserDeleteResponse,
    summary="Soft-delete and anonymise an app user",
    description=(
        "Super-admin only. Preserves wallet, call, and transaction records "
        "while anonymising direct account identifiers. Requires a Bearer access token and users.delete permission. Request body: none."
    ),
    responses={
        401: {"description": "Admin authentication required."},
        403: {"description": "Only super_admin may delete app users."},
        404: {"description": "User not found."},
        409: {"description": "User is already deleted."},
    },
)
def delete_user(
    request: Request,
    user_id: UUID = Path(description="App user UUID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("users.delete")),
):
    if admin.role != "super_admin":
        raise HTTPException(status_code=403, detail="Only super_admin may delete app users.")

    user, before = _apply_admin_deletion(db, user_id)
    record_admin_write(
        db,
        admin_id=admin.id,
        action="user.delete",
        target_type="user",
        target_id=user.id,
        before=before,
        after={"status": "deleted"},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return AdminUserDeleteResponse(
        success=True,
        message="User anonymised; financial and call records retained.",
    )
