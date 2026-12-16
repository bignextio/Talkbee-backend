"""Account deletion: email codes, the deletion itself and the retention purge.

"Delete" means deactivate and hide. The users row stays (payments, the
wallet ledger and call records point at it) but loses its email and Google
ID, so the person can sign up again. The original identifiers go to
deleted_accounts_vault. After the retention period the purge anonymises
the row in place, so the remaining records point at an anonymous
tombstone. Ledger rows are immutable and are never changed or deleted.

Callers own the transaction: nothing here commits.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, inspect, select, update
from sqlalchemy.orm import Session

from app.core.account_status import is_account_suspended
from app.core.config import settings
from app.models.account_deletion import AccountDeletionEvent, AccountDeletionOtp, DeletedAccountVault
from app.models.admin_audit_log import AdminAuditLog
from app.models.host import Host
from app.models.host_earning import HostEarning
from app.models.host_rating import HostRating
from app.models.refresh_token import RefreshToken
from app.models.support_ticket import SupportTicket
from app.models.user import User
from app.models.user_profile import UserProfile
from app.models.user_report import UserReport
from app.models.wallet import Wallet
from app.services.email_service import OutgoingEmail, mask_email
from app.services.moderation_call_service import terminate_calls_for_account
from app.services.refresh_token_service import revoke_all_refresh_tokens
from app.services.wallet_service import record_locked_wallet_change

logger = logging.getLogger(__name__)

OTP_DIGITS = 6
OTP_ATTEMPTS = 5
MAX_EMAIL_LENGTH = 254
TOMBSTONE_EMAIL_DOMAIN = "deleted.invalid"
PURGED_TEXT = "[removed after the account deletion retention period]"

# Deliberately simple: one @, no spaces, a dot in the domain.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_OTP_RE = re.compile(r"^[0-9]{6}$")


class AccountDeletionUnavailable(RuntimeError):
    """The flow is not configured (no OTP secret)."""


class AccountAlreadyDeleted(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(value: object) -> str | None:
    """Trimmed, lower-cased email, or None when it isn't a plausible address."""
    if not isinstance(value, str):
        return None
    email = value.strip().casefold()
    if not email or len(email) > MAX_EMAIL_LENGTH or not _EMAIL_RE.match(email):
        return None
    return email


def is_valid_otp(value: object) -> bool:
    return isinstance(value, str) and bool(_OTP_RE.match(value))


def _otp_secret() -> bytes:
    secret = settings.ACCOUNT_DELETION_OTP_SECRET
    if not secret:
        raise AccountDeletionUnavailable("ACCOUNT_DELETION_OTP_SECRET is not configured")
    return secret.encode()


def _identifier_secret() -> bytes:
    return (settings.ACCOUNT_DELETION_IDENTIFIER_SECRET or settings.ACCOUNT_DELETION_OTP_SECRET).encode()


def email_hash(email: str) -> str:
    """Stable keyed hash of a normalised email (no raw emails in logs or Redis)."""
    return hmac.new(_identifier_secret(), f"email:{email}".encode(), hashlib.sha256).hexdigest()


def _otp_hash(otp_id: uuid.UUID, user_id: uuid.UUID | None, code: str) -> str:
    message = f"{otp_id}:{user_id}:{code}".encode()
    return hmac.new(_otp_secret(), message, hashlib.sha256).hexdigest()


def add_years(moment: datetime, years: int) -> datetime:
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:  # 29 February
        return moment.replace(year=moment.year + years, day=28)


def tombstone_email(user_id: uuid.UUID) -> str:
    return f"deleted+{user_id.hex}@{TOMBSTONE_EMAIL_DOMAIN}"


def _active_user_by_email(db: Session, email: str, *, lock: bool = False) -> User | None:
    query = select(User).where(User.email == email, User.deleted_at.is_(None))
    if lock:
        query = query.with_for_update()
    return db.scalar(query)


# --- codes ------------------------------------------------------------------------


@dataclass
class IssuedCode:
    email: str
    code: str
    expires_at: datetime


def request_code(
    db: Session, email: str, *, ip: str | None, user_agent: str | None, now: datetime | None = None,
) -> IssuedCode | None:
    """Create a code for the account with this email, if there is one.

    Returns None for unknown emails after doing comparable work, so callers
    can answer identically either way.
    """
    now = now or utcnow()
    hashed_email = email_hash(email)
    user = _active_user_by_email(db, email, lock=True)
    if user is None:
        _otp_hash(uuid.uuid4(), None, f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}")
        logger.info("Account deletion code requested for unknown email %s", mask_email(email))
        return None

    db.execute(
        update(AccountDeletionOtp)
        .where(
            AccountDeletionOtp.user_id == user.id,
            AccountDeletionOtp.used_at.is_(None),
            AccountDeletionOtp.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
    code = f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"
    otp = AccountDeletionOtp(
        id=uuid.uuid4(),
        user_id=user.id,
        email_hash=hashed_email,
        expires_at=now + timedelta(seconds=settings.ACCOUNT_DELETION_OTP_TTL_SECONDS),
        attempts_left=OTP_ATTEMPTS,
        ip=ip,
        user_agent=(user_agent or "")[:500] or None,
        created_at=now,
    )
    otp.otp_hash = _otp_hash(otp.id, user.id, code)
    db.add(otp)
    db.flush()
    logger.info("Account deletion code issued for %s", mask_email(email))
    return IssuedCode(email=email, code=code, expires_at=otp.expires_at)


@dataclass
class ConfirmResult:
    deleted: bool
    attempts_left: int = 0
    deletion: DeletionResult | None = None


def confirm_code(
    db: Session, email: str, code: str, *, ip: str | None, user_agent: str | None, now: datetime | None = None,
) -> ConfirmResult:
    """Check a code; the right one deletes the account in this transaction."""
    now = now or utcnow()
    user = _active_user_by_email(db, email, lock=True)
    otp = None
    if user is not None:
        otp = db.scalar(
            select(AccountDeletionOtp)
            .where(
                AccountDeletionOtp.user_id == user.id,
                AccountDeletionOtp.used_at.is_(None),
                AccountDeletionOtp.cancelled_at.is_(None),
                AccountDeletionOtp.expires_at > now,
                AccountDeletionOtp.attempts_left > 0,
            )
            .order_by(AccountDeletionOtp.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    if user is None or otp is None:
        # Same work as a real comparison, same answer.
        hmac.compare_digest(_otp_hash(uuid.uuid4(), None, code), "0" * 64)
        return ConfirmResult(deleted=False, attempts_left=0)

    if not hmac.compare_digest(_otp_hash(otp.id, user.id, code), otp.otp_hash):
        otp.attempts_left -= 1
        db.flush()
        logger.info("Wrong account deletion code for %s (%d left)", mask_email(email), otp.attempts_left)
        return ConfirmResult(deleted=False, attempts_left=otp.attempts_left)

    otp.used_at = now
    deletion = delete_account(db, user, source="web_otp", ip=ip, user_agent=user_agent, now=now)
    return ConfirmResult(deleted=True, deletion=deletion)


# --- deletion -----------------------------------------------------------------------


@dataclass
class DeletionResult:
    user_id: uuid.UUID
    original_email: str
    host_id: uuid.UUID | None
    details: dict = field(default_factory=dict)


def delete_account(
    db: Session,
    user: User,
    *,
    source: str,
    ip: str | None = None,
    user_agent: str | None = None,
    now: datetime | None = None,
) -> DeletionResult:
    """Deactivate, hide and sign out an account. Nothing is hard-deleted."""
    now = now or utcnow()
    user = db.scalar(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    )
    if user is None or user.deleted_at is not None:
        raise AccountAlreadyDeleted()

    original_email = user.email
    restricted = not user.is_active or is_account_suspended(user, now=now)

    db.add(DeletedAccountVault(
        user_id=user.id, email=original_email, google_id=user.google_id, name=user.name,
        account_created_at=user.created_at, deleted_at=now,
    ))

    # Deactivate and free the identifiers for a new sign-up.
    user.is_active = False
    user.deleted_at = now
    user.deletion_source = source
    user.purge_after = add_years(now, settings.ACCOUNT_DELETION_RETENTION_YEARS)
    user.restricted_at_deletion = restricted
    user.deleted_email_hash = email_hash(original_email)
    user.email = tombstone_email(user.id)
    user.google_id = None
    user.password_hash = None
    user.name = None
    user.profile_picture = None
    user.updated_at = now

    # Sign out everywhere and end live calls (LiveKit rooms are closed by the
    # outbox worker). Access tokens stop working because the user is inactive.
    revoked = revoke_all_refresh_tokens(db=db, user_id=user.id, now=now)
    calls_ended = terminate_calls_for_account(db=db, user_id=user.id, now=now)

    details: dict = {
        "refresh_tokens_revoked": revoked,
        "calls_terminated": calls_ended,
        "restricted_at_deletion": restricted,
    }

    host = db.scalar(select(Host).where(Host.user_id == user.id).with_for_update())
    if host is not None:
        host.is_active = False
        unpaid = db.scalar(
            select(func.coalesce(func.sum(HostEarning.coins_earned), 0)).where(
                HostEarning.host_id == host.id, HostEarning.status.in_(("pending", "available")),
            )
        ) or 0
        # No payouts exist yet; record what finance must review instead of
        # cancelling anything.
        details["host_unpaid_coins"] = int(unpaid)
        details["finance_review_required"] = unpaid > 0

    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update())
    forfeited = 0
    if wallet is not None and wallet.balance_coins > 0:
        forfeited = wallet.balance_coins
        record_locked_wallet_change(
            db, wallet, forfeited, "forfeit_on_deletion", f"account-deletion-forfeit:{user.id}",
            description="Unused coins forfeited on account deletion",
        )
    details["coins_forfeited"] = forfeited

    db.execute(
        update(AccountDeletionOtp)
        .where(
            AccountDeletionOtp.user_id == user.id,
            AccountDeletionOtp.used_at.is_(None),
            AccountDeletionOtp.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
    db.add(AccountDeletionEvent(
        user_id=user.id, source=source, result="deleted", ip=ip,
        user_agent=(user_agent or "")[:500] or None, details=details, created_at=now,
    ))
    db.flush()
    logger.info("Account %s deleted (source=%s)", user.id, source)
    return DeletionResult(
        user_id=user.id, original_email=original_email, host_id=host.id if host else None, details=details,
    )


def is_banned_returning_email(db: Session, email: str) -> bool:
    """Whether this email belonged to an account deleted while banned or suspended."""
    if not (settings.ACCOUNT_DELETION_IDENTIFIER_SECRET or settings.ACCOUNT_DELETION_OTP_SECRET):
        return False
    return db.scalar(
        select(User.id).where(
            User.deleted_email_hash == email_hash(email.strip().casefold()),
            User.restricted_at_deletion.is_(True),
        ).limit(1)
    ) is not None


# --- retention purge ------------------------------------------------------------------


def purge_due_accounts(db: Session, *, now: datetime | None = None, limit: int = 100) -> int:
    """Anonymise deleted accounts whose retention period has ended.

    Skips accounts on legal hold. Payments, purchases and the ledger hold no
    personal fields and stay (they now point at an anonymous tombstone).
    """
    now = now or utcnow()
    users = db.scalars(
        select(User)
        .where(
            User.deleted_at.is_not(None),
            User.purged_at.is_(None),
            User.legal_hold.is_(False),
            User.purge_after <= now,
        )
        .order_by(User.purge_after)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    for user in users:
        _purge(db, user, now)
    db.flush()
    return len(users)


def _purge(db: Session, user: User, now: datetime) -> None:
    user_id = user.id
    user.name = None
    user.profile_picture = None
    user.google_id = None
    user.password_hash = None
    user.email = tombstone_email(user_id)
    user.deleted_email_hash = None
    user.languages = []
    user.purged_at = now
    user.updated_at = now

    # No migration creates user_profiles yet; skip it where it doesn't exist.
    if inspect(db.connection()).has_table(UserProfile.__tablename__):
        db.execute(delete(UserProfile).where(UserProfile.user_id == user_id))
    db.execute(delete(DeletedAccountVault).where(DeletedAccountVault.user_id == user_id))
    db.execute(delete(AccountDeletionOtp).where(AccountDeletionOtp.user_id == user_id))
    db.execute(delete(RefreshToken).where(RefreshToken.user_id == user_id))
    db.execute(
        update(Host).where(Host.user_id == user_id).values(display_name=None, profile_picture=None)
    )
    # Text the person wrote; the records themselves stay for statistics.
    db.execute(update(SupportTicket).where(SupportTicket.user_id == user_id).values(message=PURGED_TEXT))
    db.execute(update(UserReport).where(UserReport.reporter_id == user_id).values(description=None))
    db.execute(update(HostRating).where(HostRating.user_id == user_id).values(review=None))
    db.execute(
        update(AccountDeletionEvent)
        .where(AccountDeletionEvent.user_id == user_id)
        .values(ip=None, user_agent=None)
    )
    db.execute(
        update(AdminAuditLog)
        .where(AdminAuditLog.target_id == str(user_id))
        .values(before_json=None, after_json=None, ip_address=None)
    )
    logger.info("Deleted account %s purged", user_id)


# --- emails ---------------------------------------------------------------------------


def code_email(issued: IssuedCode) -> OutgoingEmail:
    minutes = settings.ACCOUNT_DELETION_OTP_TTL_SECONDS // 60
    support = settings.SUPPORT_EMAIL
    text = (
        f"Your code is {issued.code}. It expires in {minutes} minutes. "
        "Enter it on emotalker.com to delete your EmoTalker account.\n\n"
        "If you didn't ask to delete your account, ignore this email; your account is safe.\n"
        f"Questions: {support}\n"
    )
    html = (
        f"<p>Your code is <strong style=\"font-size:20px;letter-spacing:2px\">{issued.code}</strong>. "
        f"It expires in {minutes} minutes. Enter it on emotalker.com to delete your EmoTalker account.</p>"
        "<p>If you didn't ask to delete your account, ignore this email; your account is safe.</p>"
        f"<p>Questions: <a href=\"mailto:{support}\">{support}</a></p>"
    )
    return OutgoingEmail(to=issued.email, subject="Your EmoTalker account deletion code", text=text, html=html)


def deleted_email(email: str) -> OutgoingEmail:
    support = settings.SUPPORT_EMAIL
    years = settings.ACCOUNT_DELETION_RETENTION_YEARS
    text = (
        "Your EmoTalker account has been deleted. You have been signed out everywhere, "
        "and your profile is no longer visible to anyone.\n\n"
        f"As described on emotalker.com, some records are kept for up to {years} years "
        f"(payment records for {settings.FINANCIAL_RETENTION_YEARS} years) for legal, fraud and tax "
        "reasons, and are then removed or anonymised.\n\n"
        f"If you didn't ask for this, contact {support} right away.\n"
    )
    html = "".join(f"<p>{paragraph}</p>" for paragraph in text.strip().split("\n\n"))
    return OutgoingEmail(to=email, subject="Your EmoTalker account has been deleted", text=text, html=html)
"""Business logic for account deletion and account recovery."""

import math

import jwt
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select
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

        queue_deletion_completed_notification(
            db,
            user=user,
            requested_at=user.deletion_requested_at,
            recovery_deadline=user.scheduled_deletion_at,
            deleted_at=now,
        )

    db.flush()
    return len(users)
