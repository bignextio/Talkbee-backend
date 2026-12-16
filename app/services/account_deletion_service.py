"""Account deletion: email one-time code, then deactivate the account.

Deleting does not erase records. The account is deactivated (no sign-in, hidden
from hosts lists and calls), sessions are revoked, unused coins are cancelled
through the wallet ledger, and the account is kept until ``purge_after`` for
legal, fraud and tax purposes, as stated on https://emotalker.com/delete-account.html.
"""

import hashlib
import hmac
import logging
import os
import secrets

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address, ip_network

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.account_deletion import AccountDeletionEvent, AccountDeletionOtp, AccountDeletionRateHit
from app.models.host import Host
from app.models.user import User
from app.models.wallet import Wallet
from app.services.email_service import mask_email
from app.services.refresh_token_service import revoke_all_refresh_tokens
from app.services.wallet_service import record_locked_wallet_change

logger = logging.getLogger(__name__)
HOUR = timedelta(hours=1)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _secret() -> bytes:
    secret = settings.ACCOUNT_DELETION_OTP_SECRET or ("account-deletion:" + os.environ.get("JWT_SECRET_KEY", ""))
    return secret.encode()


def keyed_hash(value: str) -> str:
    return hmac.new(_secret(), value.encode(), hashlib.sha256).hexdigest()


def normalize_email(value: str) -> str:
    return value.strip().casefold()


def client_ip(peer: str | None, forwarded_for: str | None) -> str:
    """Use X-Forwarded-For only when the direct peer is a trusted proxy (Coolify/Traefik)."""
    peer = peer or "unknown"
    if not forwarded_for:
        return peer
    try:
        peer_ip = ip_address(peer)
    except ValueError:
        return peer
    trusted = [ip_network(n.strip(), strict=False) for n in settings.ACCOUNT_DELETION_TRUSTED_PROXIES.split(",") if n.strip()]
    if any(peer_ip in network for network in trusted):
        return forwarded_for.split(",")[0].strip()[:64]
    return peer


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__("rate limited")
        self.retry_after = retry_after


class InvalidCode(Exception):
    def __init__(self, attempts_left: int):
        super().__init__("invalid or expired code")
        self.attempts_left = attempts_left


@dataclass
class CodeRequestResult:
    resend_after: int
    code: str | None = None
    to: str | None = None


def _hit(db: Session, key: str, limit: int, window: timedelta, now: datetime) -> None:
    hits = db.scalars(
        select(AccountDeletionRateHit.created_at)
        .where(AccountDeletionRateHit.key == key, AccountDeletionRateHit.created_at > now - window)
        .order_by(AccountDeletionRateHit.created_at)
    ).all()
    if len(hits) >= limit:
        raise RateLimited(max(int((_aware(hits[0]) + window - now).total_seconds()) + 1, 1))
    db.add(AccountDeletionRateHit(key=key, created_at=now))


def request_code(db: Session, email: str, *, ip: str, user_agent: str | None) -> CodeRequestResult:
    """Create a code for an active account. The caller answers the same way whether or not it exists."""
    now = utcnow()
    email = normalize_email(email)
    email_hash = keyed_hash(email)
    _hit(db, f"req:ip:{ip}", settings.ACCOUNT_DELETION_REQUESTS_PER_IP_HOUR, HOUR, now)

    last = db.scalar(select(func.max(AccountDeletionOtp.created_at)).where(AccountDeletionOtp.email_hash == email_hash))
    gap = settings.ACCOUNT_DELETION_RESEND_AFTER_SECONDS
    if last is not None and (now - _aware(last)).total_seconds() < gap:
        db.commit()
        return CodeRequestResult(resend_after=gap - int((now - _aware(last)).total_seconds()))

    _hit(db, f"req:email:{email_hash}", settings.ACCOUNT_DELETION_REQUESTS_PER_EMAIL_HOUR, HOUR, now)
    db.execute(delete(AccountDeletionRateHit).where(AccountDeletionRateHit.created_at < now - timedelta(days=2)))

    user = db.scalar(select(User).where(func.lower(User.email) == email, User.is_active.is_(True)))
    code = f"{secrets.randbelow(10**6):06d}"
    code_hash = keyed_hash(code)  # computed either way so timing is similar
    if user is None:
        logger.info("Account deletion code requested for unknown or inactive email %s", mask_email(email))
        db.add(AccountDeletionEvent(email_hash=email_hash, event="code_requested_unknown", ip=ip, user_agent=user_agent, created_at=now))
        db.commit()
        return CodeRequestResult(resend_after=gap)

    db.execute(
        update(AccountDeletionOtp)
        .where(AccountDeletionOtp.user_id == user.id, AccountDeletionOtp.used_at.is_(None))
        .values(attempts_left=0)
    )
    db.add(AccountDeletionOtp(
        user_id=user.id, email_hash=email_hash, otp_hash=code_hash,
        expires_at=now + timedelta(seconds=settings.ACCOUNT_DELETION_OTP_TTL_SECONDS),
        attempts_left=settings.ACCOUNT_DELETION_OTP_MAX_ATTEMPTS, created_at=now, ip=ip, user_agent=user_agent,
    ))
    db.add(AccountDeletionEvent(user_id=user.id, email_hash=email_hash, event="code_requested", ip=ip, user_agent=user_agent, created_at=now))
    db.commit()
    return CodeRequestResult(resend_after=gap, code=code, to=user.email)


def confirm_code(db: Session, email: str, otp: str, *, ip: str, user_agent: str | None) -> str:
    """Check the code and delete the account. Returns the address for the confirmation email."""
    now = utcnow()
    _hit(db, f"confirm:ip:{ip}", settings.ACCOUNT_DELETION_CONFIRMS_PER_IP_HOUR, HOUR, now)
    email_hash = keyed_hash(normalize_email(email))
    row = db.scalar(
        select(AccountDeletionOtp)
        .where(AccountDeletionOtp.email_hash == email_hash, AccountDeletionOtp.used_at.is_(None), AccountDeletionOtp.attempts_left > 0)
        .order_by(AccountDeletionOtp.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if row is None or _aware(row.expires_at) < now:
        db.commit()
        raise InvalidCode(0)
    if not hmac.compare_digest(row.otp_hash, keyed_hash(otp)):
        row.attempts_left -= 1
        db.add(AccountDeletionEvent(user_id=row.user_id, email_hash=email_hash, event="code_failed", ip=ip, user_agent=user_agent, created_at=now))
        db.commit()
        raise InvalidCode(row.attempts_left)

    row.used_at = now
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        db.commit()
        raise InvalidCode(0)
    delete_account(db, user, source="web_otp", ip=ip, user_agent=user_agent)
    return user.email


def delete_account(db: Session, user: User, *, source: str, ip: str | None, user_agent: str | None) -> None:
    """Deactivate the account and keep its records until purge_after. Commits."""
    now = utcnow()
    user.is_active = False
    user.deleted_at = now
    user.deletion_source = source
    user.purge_after = now + timedelta(days=settings.ACCOUNT_DELETION_RETENTION_DAYS)

    host = db.scalar(select(Host).where(Host.user_id == user.id))
    if host is not None:
        host.is_active = False

    revoke_all_refresh_tokens(db, user.id, now=now)

    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update())
    if wallet is not None and wallet.balance_coins > 0:
        record_locked_wallet_change(
            db, wallet, int(wallet.balance_coins), "debit", f"account-deletion:{user.id}",
            description="Unused coins cancelled on account deletion",
        )

    db.execute(
        update(AccountDeletionOtp)
        .where(AccountDeletionOtp.user_id == user.id, AccountDeletionOtp.used_at.is_(None))
        .values(attempts_left=0)
    )
    db.add(AccountDeletionEvent(
        user_id=user.id, email_hash=keyed_hash(normalize_email(user.email)), event="deleted",
        source=source, ip=ip, user_agent=user_agent, created_at=now,
    ))
    db.commit()
    logger.info("Account %s deleted via %s", user.id, source)


def purge_expired_accounts(db: Session, *, limit: int = 500) -> int:
    """Anonymise deleted accounts whose retention period has ended and that are not on legal hold.

    Rows are kept so payments, ledger and call history stay consistent; personal
    fields are replaced. Wallet and payment rows are untouched (tax retention).
    """
    now = utcnow()
    users = db.scalars(
        select(User)
        .where(User.deleted_at.is_not(None), User.purge_after < now, User.legal_hold.is_(False), User.email.not_like("deleted+%"))
        .limit(limit)
    ).all()
    for user in users:
        user.email = f"deleted+{user.id}@deleted.emotalker.invalid"
        user.google_id = None
        user.name = None
        user.profile_picture = None
        user.password_hash = None
        host = db.scalar(select(Host).where(Host.user_id == user.id))
        if host is not None:
            host.display_name = None
            host.profile_picture = None
        db.add(AccountDeletionEvent(user_id=user.id, event="purged", source="job", created_at=now))
    db.commit()
    return len(users)


