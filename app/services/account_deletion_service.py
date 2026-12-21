"""Business logic for account deletion and account recovery."""

import math

import jwt
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.recovery_security import (
    RECOVERY_TOKEN_EXPIRE_SECONDS,
    create_recovery_token,
    decode_recovery_token,
)
from app.services.account_deletion_otp_service import (
    AccountDeletionOTPService,
)

from app.models.call import Call
from app.models.device_push_token import DevicePushToken
from app.models.host import Host
from app.models.user import User
from app.schemas.account_deletion import (
    AccountDeletionData,
    AccountDeletionReason,
    AccountDeletionRequest,
    AccountDeletionStatus,
    AccountRecoveryData,
    AccountRecoveryStatusData,
)
from app.services.account_deletion_notification_service import (
    queue_deletion_request_notifications,
    queue_recovery_notification,
    queue_deletion_completed_notification,
)
from app.services.kyc_verification_service import delete_pan_documents_for_user
from app.services.refresh_token_service import (
    revoke_all_refresh_tokens,
)


ACCOUNT_RECOVERY_DAYS = 30

ACTIVE_CALL_STATUSES = (
    "initiated",
    "ringing",
    "accepted",
)


# ==================================================
# Service exceptions
# ==================================================


class AccountDeletionError(Exception):
    """Base exception for account deletion errors."""


class AccountDeletionUserNotFoundError(AccountDeletionError):
    """The requested user does not exist."""


class AccountAlreadyDeletedError(AccountDeletionError):
    """The account has already been deleted."""


class AccountDeletionNotRequestedError(AccountDeletionError):
    """The account does not have a pending deletion request."""


class AccountRecoveryExpiredError(AccountDeletionError):
    """The account recovery period has expired."""


class AccountDeletionNotAllowedError(AccountDeletionError):
    """The account is not eligible for the requested operation."""


class AccountDeletionActiveCallError(AccountDeletionError):
    """Account deletion is blocked by an ongoing call."""


class InvalidRecoveryTokenError(AccountDeletionError):
    """The recovery authorization is invalid or expired."""


class StaleGoogleTokenError(AccountDeletionError):
    """A fresh Google ID token is required for recovery."""


class AccountDeletionStateError(AccountDeletionError):
    """The stored account deletion state is inconsistent."""


# ==================================================
# Internal helper functions
# ==================================================


def _utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def _get_user(
    db: Session,
    user_id: UUID,
    *,
    lock: bool = False,
) -> User:
    """Retrieve a user, optionally locking the database row."""

    statement = select(User).where(User.id == user_id)

    if lock:
        statement = statement.with_for_update()

    statement = statement.execution_options(
        populate_existing=True
    )

    user = db.execute(statement).scalar_one_or_none()

    if user is None:
        raise AccountDeletionUserNotFoundError(
            "User not found."
        )

    return user


def _ensure_no_active_calls(
    db: Session,
    user_id: UUID,
) -> None:
    """Reject deletion while the user participates in an active call.

    The caller must hold the user row lock.
    Call creation must coordinate using participant account locks.
    """

    host_ids = select(Host.id).where(
        Host.user_id == user_id
    )

    active_call_id = db.scalar(
        select(Call.id)
        .where(
            Call.status.in_(ACTIVE_CALL_STATUSES),
            or_(
                Call.caller_id == user_id,
                Call.host_id.in_(host_ids),
            ),
        )
        .limit(1)
    )

    if active_call_id is not None:
        raise AccountDeletionActiveCallError(
            "Account deletion is not allowed during an ongoing call."
        )


def _validate_account_eligibility(
    user: User,
    *,
    now: datetime,
) -> None:
    """Prevent operations on inactive or suspended accounts."""

    if not user.is_active:
        raise AccountDeletionNotAllowedError(
            "Account is inactive."
        )

    if (
        user.suspended_until is not None
        and user.suspended_until > now
    ):
        raise AccountDeletionNotAllowedError(
            "Account is suspended."
        )


# ==================================================
# Account deletion status
# ==================================================


def build_account_deletion_data(
    user: User,
    *,
    now: datetime | None = None,
) -> AccountDeletionData:
    """Build the current account deletion lifecycle status."""

    if now is None:
        now = _utc_now()

    status = AccountDeletionStatus.ACTIVE
    days_remaining = None
    can_recover = False

    if user.deleted_at is not None:
        status = AccountDeletionStatus.DELETED

    elif user.is_deletion_requested:

        if (
            user.deletion_requested_at is None
            or user.scheduled_deletion_at is None
        ):
            raise AccountDeletionStateError(
                "Deletion timestamps are missing."
            )

        remaining_seconds = (
            user.scheduled_deletion_at - now
        ).total_seconds()

        if remaining_seconds <= 0:
            status = AccountDeletionStatus.RECOVERY_EXPIRED
            days_remaining = 0

        else:
            status = AccountDeletionStatus.PENDING_DELETION

            days_remaining = min(
                ACCOUNT_RECOVERY_DAYS,
                math.ceil(remaining_seconds / 86400),
            )

            can_recover = (
                user.is_active
                and (
                    user.suspended_until is None
                    or user.suspended_until <= now
                )
            )

    deletion_reason = (
        AccountDeletionReason(user.deletion_reason)
        if user.deletion_reason is not None
        else None
    )

    return AccountDeletionData(
        status=status,
        is_deletion_requested=user.is_deletion_requested,
        deletion_requested_at=user.deletion_requested_at,
        scheduled_deletion_at=user.scheduled_deletion_at,
        deletion_reason=deletion_reason,
        deleted_at=user.deleted_at,
        days_remaining=days_remaining,
        can_recover=can_recover,
    )


def get_account_deletion_status(
    db: Session,
    user_id: UUID,
) -> AccountDeletionData:
    """Return the current account deletion status."""

    user = _get_user(db, user_id)

    return build_account_deletion_data(user)


# ==================================================
# Request account deletion
# ==================================================


def request_account_deletion(
    db: Session,
    user_id: UUID,
    request: AccountDeletionRequest,
    *,
    otp_service: AccountDeletionOTPService,
) -> AccountDeletionData:
    """Schedule account deletion with a 30-day recovery period.

    Repeated requests do not extend the original deadline.

    The caller is responsible for committing or rolling back
    the database transaction.
    """

    user = _get_user(
        db,
        user_id,
        lock=True,
    )

    now = _utc_now()

    if user.deleted_at is not None:
        raise AccountAlreadyDeletedError(
            "Account has already been deleted."
        )

    _validate_account_eligibility(user, now=now)

    # Preserve the original deadline for repeated requests.
    if user.is_deletion_requested:

        existing_data = build_account_deletion_data(
            user,
            now=now,
        )

        if (
            existing_data.status
            == AccountDeletionStatus.RECOVERY_EXPIRED
        ):
            raise AccountRecoveryExpiredError(
                "Account recovery period has expired."
            )

        return existing_data

    # Prevent deletion during an ongoing caller or host call.
    _ensure_no_active_calls(db, user.id)

    # Consume mandatory email verification authorization
    # while holding the PostgreSQL user row lock.
    otp_service.consume_authorization(
        user=user,
        authorization_token=(
            request.deletion_authorization_token.get_secret_value()
        ),
    )

    now = _utc_now()

    # Schedule deletion exactly 30 days from now.
    user.is_deletion_requested = True

    user.deletion_requested_at = now

    user.scheduled_deletion_at = now + timedelta(
        days=ACCOUNT_RECOVERY_DAYS
    )

    user.deletion_reason = request.reason.value

    user.deletion_feedback = request.feedback

    user.tokens_invalidated_at = now

    user.updated_at = now

    # Queue notifications in the same transaction.
    queue_deletion_request_notifications(
        db,
        user=user,
        requested_at=now,
        recovery_deadline=user.scheduled_deletion_at,
    )

    # Revoke all existing refresh tokens.
    revoke_all_refresh_tokens(
        db,
        user.id,
        now=now,
    )

    db.flush()

    return build_account_deletion_data(
        user,
        now=now,
    )


# ==================================================
# Recover account
# ==================================================


def _decode_recovery_authorization(token: str) -> tuple[UUID, datetime]:
    if not isinstance(token, str) or not token:
        raise InvalidRecoveryTokenError("Recovery token is required.")
    try:
        return decode_recovery_token(token)
    except jwt.InvalidTokenError as exc:
        raise InvalidRecoveryTokenError("Invalid or expired recovery token.") from exc


def cancel_account_deletion_with_token(
    db: Session,
    recovery_token: str,
) -> AccountRecoveryData:
    """Recover using verified request-bound authorization; caller owns transaction."""
    user_id, requested_at = _decode_recovery_authorization(recovery_token)

    user = _get_user(
        db,
        user_id,
        lock=True,
    )

    # Check expiry again after acquiring the row lock.
    if _decode_recovery_authorization(recovery_token) != (user_id, requested_at):
        raise InvalidRecoveryTokenError("Recovery authorization does not match.")

    now = _utc_now()

    if user.deleted_at is not None:
        raise AccountAlreadyDeletedError(
            "Account has already been deleted."
        )

    if not user.is_deletion_requested:
        raise AccountDeletionNotRequestedError(
            "No pending account deletion request."
        )

    if user.scheduled_deletion_at is None:
        raise AccountDeletionStateError(
            "Scheduled deletion timestamp is missing."
        )

    if user.scheduled_deletion_at <= now:
        raise AccountRecoveryExpiredError(
            "The 30-day account recovery period has expired."
        )

    _validate_account_eligibility(user, now=now)

    if user.deletion_requested_at != requested_at:
        raise InvalidRecoveryTokenError(
            "Recovery token belongs to another deletion request."
        )

    # Queue recovery confirmation before clearing timestamps.
    queue_recovery_notification(
        db,
        user=user,
        requested_at=requested_at,
        recovery_deadline=user.scheduled_deletion_at,
        recovered_at=now,
    )

    # Clear the pending deletion state.
    user.is_deletion_requested = False

    user.deletion_requested_at = None

    user.scheduled_deletion_at = None

    user.deletion_reason = None

    user.deletion_feedback = None

    user.updated_at = now

    # Preserve tokens_invalidated_at so previously issued
    # access tokens cannot become valid after recovery.

    # Do not modify is_active or suspended_until.
    # Administrative restrictions must remain unchanged.

    revoke_all_refresh_tokens(
        db,
        user.id,
        now=now,
    )

    db.flush()

    return AccountRecoveryData(
        is_deletion_requested=False,
        recovered_at=now,
        requires_login=True,
    )



# ==================================================
# Secure account recovery authorization
# ==================================================


def get_account_recovery_status(
    db: Session,
    user_id: UUID,
    *,
    google_issued_at: int | None,
) -> AccountRecoveryStatusData:
    """Issue recovery authorization for an eligible account."""

    user = _get_user(db, user_id, lock=True)
    now = _utc_now()

    data = build_account_deletion_data(
        user,
        now=now,
    )

    result = AccountRecoveryStatusData(
        **data.model_dump()
    )

    if not data.can_recover:
        return result

    requested_at = user.deletion_requested_at

    if requested_at is None:
        raise AccountDeletionStateError(
            "Deletion request timestamp is missing."
        )

    if (
        type(google_issued_at) is not int
        or google_issued_at < 0
    ):
        raise StaleGoogleTokenError(
            "Google token issuance timestamp is invalid."
        )

    # Google timestamps have second-level precision.
    # Reject tokens issued before or during the deletion second.
    if google_issued_at <= int(requested_at.timestamp()):
        raise StaleGoogleTokenError(
            "Obtain a new Google ID token after requesting deletion."
        )

    if google_issued_at > int(now.timestamp()):
        raise StaleGoogleTokenError(
            "Google token issuance timestamp is in the future."
        )

    result.recovery_token = create_recovery_token(
        user.id,
        requested_at,
    )

    result.recovery_token_expires_in = (
        RECOVERY_TOKEN_EXPIRE_SECONDS
    )

    return result


# ==================================================
# Finalize expired accounts (soft deletion)
# ==================================================

def finalize_expired_accounts(
    db: Session,
    *,
    batch_size: int = 50,
) -> int:
    """Deactivate expired accounts without deleting their data.

    Caller owns the transaction. Locked accounts are retried on later scans.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= 50:
        raise ValueError("batch_size must be an integer between 1 and 50.")

    now = _utc_now()
    statement = (
        select(User)
        .where(
            User.is_deletion_requested.is_(True),
            User.deleted_at.is_(None),
            User.scheduled_deletion_at <= now,
        )
        .order_by(User.scheduled_deletion_at, User.id)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    users = db.scalars(statement).all()
    for user in users:
        user.is_active = False
        user.is_deletion_requested = False
        user.deleted_at = now
        user.updated_at = now
        user.tokens_invalidated_at = max(
            now, user.tokens_invalidated_at or now
        )
        revoke_all_refresh_tokens(db, user.id, now=now)
        # A deleted account's phones must not ring or get notices.
        db.execute(delete(DevicePushToken).where(DevicePushToken.user_id == user.id))
        # Identity documents are not kept once the account is gone.
        delete_pan_documents_for_user(db, user.id)

        queue_deletion_completed_notification(
            db,
            user=user,
            requested_at=user.deletion_requested_at,
            recovery_deadline=user.scheduled_deletion_at,
            deleted_at=now,
        )

    db.flush()
    return len(users)
