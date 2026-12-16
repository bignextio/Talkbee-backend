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
