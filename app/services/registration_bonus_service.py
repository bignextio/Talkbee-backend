"""First-registration bonus coins.

A new user's campaign code (from the Play install referrer) is stored with
their account in ``user_signup_attributions`` with ``bonus_status='pending'``,
in the same transaction that creates the user. The bonus is then processed in
its own transaction:

1. Lock the attribution row: concurrent sign-ins for the same user serialize
   here, and only ``pending`` rows are processed (idempotent).
2. Check the account is eligible and has never had a registration bonus, by
   user and by Google identity (unique constraints back both checks).
3. Pick the configuration: an enabled, running campaign matching the code
   that still has room under its limits, otherwise the global default.
   Campaign dates are checked against the registration time.
4. Lock the campaign row, lock the wallet, write the ``registration_bonus``
   ledger row through the wallet service, the bonus grant, and the counters.

Any failure rolls back only the bonus: the row stays ``pending`` and the
offer worker retries it (within RETRY_WINDOW). Existing users signing in
never trigger bonus processing.
"""

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import false, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.account_status import (
    is_account_deleted,
    is_account_pending_deletion,
    is_account_suspended,
)
from app.models.registration_bonus import BonusCampaign, BonusGrant, UserSignupAttribution
from app.models.user import User
from app.services.wallet_service import (
    get_or_create_wallet,
    get_wallet_for_update,
    record_locked_wallet_change,
)

logger = logging.getLogger(__name__)

BONUS_TYPE = "registration"
RETRY_WINDOW = timedelta(days=7)
# Leaves the sign-in request time to process its own bonus first.
RETRY_DELAY = timedelta(minutes=1)
CAMPAIGN_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,39}$")
APP_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}([+-][0-9A-Za-z.]+)?$")


@dataclass(frozen=True)
class BonusResult:
    grant_id: uuid.UUID
    coins: int
    expires_at: datetime
    campaign_code: str | None
    description: str
    message: str
    wallet_transaction_id: uuid.UUID


def normalize_campaign_code(raw: str | None) -> str | None:
    """Uppercase a campaign code; anything malformed is dropped, never an error."""
    if raw is None:
        return None
    code = raw.strip().upper()
    return code if CAMPAIGN_CODE_RE.fullmatch(code) else None


def normalize_app_version(raw: str | None) -> str | None:
    if raw is None:
        return None
    version = raw.strip()[:20]
    return version if APP_VERSION_RE.fullmatch(version) else None


def version_tuple(version: str) -> tuple[int, ...]:
    core = re.split(r"[+-]", version, maxsplit=1)[0]
    parts = [int(part) for part in core.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def identity_hash(google_id: str | None) -> str | None:
    if not google_id:
        return None
    return hashlib.sha256(f"emotalker:registration-bonus:{google_id}".encode()).hexdigest()


def render_message(template: str, coins: int) -> str:
    return template.replace("{coins}", str(coins))


def record_signup_attribution(
    db: Session,
    user: User,
    *,
    campaign_code: str | None,
    app_version: str | None,
    registered_at: datetime,
) -> UserSignupAttribution:
    """Store a new user's attribution, ``pending`` its bonus. Caller commits."""
    attribution = UserSignupAttribution(
        user_id=user.id,
        campaign_code=normalize_campaign_code(campaign_code),
        source="install_referrer" if campaign_code else None,
        app_version=normalize_app_version(app_version),
        bonus_status="pending",
        registered_at=registered_at,
    )
    db.add(attribution)
    db.flush()
    return attribution


def pending_bonus_user_ids(db: Session, now: datetime, limit: int = 200) -> list[uuid.UUID]:
    """Registrations whose bonus is still pending: older than a minute, inside RETRY_WINDOW."""
    return list(db.scalars(
        select(UserSignupAttribution.user_id)
        .where(
            UserSignupAttribution.bonus_status == "pending",
            UserSignupAttribution.registered_at > now - RETRY_WINDOW,
            UserSignupAttribution.registered_at <= now - RETRY_DELAY,
        )
        .order_by(UserSignupAttribution.registered_at)
        .limit(limit)
    ).all())


def _account_ineligible_reason(user: User, now: datetime) -> str | None:
    if is_account_deleted(user) or getattr(user, "blocked_at", None) is not None:
        return "account_closed"
    if not user.is_active or is_account_pending_deletion(user):
        return "account_inactive"
    if is_account_suspended(user, now=now):
        return "account_suspended"
    return None


def _campaign_skip_reason(
    campaign: BonusCampaign,
    *,
    registered_at: datetime,
    app_version: str | None,
) -> str | None:
    if not campaign.enabled:
        return "disabled"
    if campaign.starts_at is not None and registered_at < campaign.starts_at:
        return "not_started"
    if campaign.ends_at is not None and registered_at >= campaign.ends_at:
        return "ended"
    if campaign.min_app_version:
        if app_version is None or version_tuple(app_version) < version_tuple(campaign.min_app_version):
            return "app_version"
    if campaign.max_recipients is not None and campaign.recipients_count >= campaign.max_recipients:
        return "recipient_limit"
    if (
        campaign.max_total_coins is not None
        and campaign.coins_distributed + campaign.bonus_coins > campaign.max_total_coins
    ):
        return "coin_limit"
    return None


def _locked_campaign(db: Session, code: str | None) -> BonusCampaign | None:
    condition = BonusCampaign.campaign_code.is_(None) if code is None else BonusCampaign.campaign_code == code
    return db.scalar(
        select(BonusCampaign)
        .where(BonusCampaign.bonus_type == BONUS_TYPE, condition)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _select_campaign(db: Session, attribution: UserSignupAttribution) -> tuple[BonusCampaign | None, str]:
    """Lock and return the campaign to pay from, or None and the reason.

    An attributed campaign is tried first, then the global default. When
    neither pays, the campaign's reason is reported if there was one.
    """
    reasons: list[str] = []
    candidates = [attribution.campaign_code, None] if attribution.campaign_code else [None]
    for code in candidates:
        campaign = _locked_campaign(db, code)
        if campaign is None:
            reasons.append("no_campaign" if code is not None else "disabled")
            continue
        skip = _campaign_skip_reason(
            campaign, registered_at=attribution.registered_at, app_version=attribution.app_version,
        )
        if skip is None:
            return campaign, "ok"
        reasons.append(skip)
    return None, reasons[0]


def _result(grant: BonusGrant, campaign_code: str | None) -> BonusResult:
    return BonusResult(
        grant_id=grant.id,
        coins=int(grant.coins_granted),
        expires_at=grant.expires_at,
        campaign_code=campaign_code,
        description=grant.description,
        message=grant.notification_message,
        wallet_transaction_id=grant.wallet_transaction_id,
    )


def _finish(attribution: UserSignupAttribution, status: str, reason: str | None) -> None:
    attribution.bonus_status = status
    attribution.bonus_reason = reason


def _process_locked(db: Session, user_id: uuid.UUID, now: datetime) -> BonusResult | None:
    attribution = db.scalar(
        select(UserSignupAttribution)
        .where(UserSignupAttribution.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if attribution is None or attribution.bonus_status != "pending":
        return None

    user = db.get(User, user_id)
    if user is None:
        return None
    reason = _account_ineligible_reason(user, now)
    if reason is not None:
        _finish(attribution, "not_eligible", reason)
        return None

    identity = identity_hash(user.google_id)
    duplicate = db.scalar(
        select(BonusGrant.id).where(
            BonusGrant.bonus_type == BONUS_TYPE,
            or_(
                BonusGrant.user_id == user_id,
                BonusGrant.identity_hash == identity if identity else false(),
            ),
        )
    )
    if duplicate is not None:
        _finish(attribution, "not_eligible", "already_claimed")
        return None

    campaign, reason = _select_campaign(db, attribution)
    if campaign is None:
        _finish(attribution, "not_eligible", reason)
        return None

    get_or_create_wallet(db, user_id)
    wallet = get_wallet_for_update(db, user_id)
    coins = int(campaign.bonus_coins)
    transaction = record_locked_wallet_change(
        db, wallet, coins, "registration_bonus", f"registration_bonus:{user_id}",
        description=campaign.description,
    )
    grant = BonusGrant(
        user_id=user_id,
        wallet_id=wallet.id,
        bonus_type=BONUS_TYPE,
        campaign_id=campaign.id,
        attributed_campaign_code=attribution.campaign_code,
        identity_hash=identity,
        coins_granted=coins,
        coins_remaining=coins,
        expires_at=now + timedelta(days=campaign.validity_days),
        description=campaign.description,
        notification_message=render_message(campaign.notification_message, coins),
        wallet_transaction_id=transaction.id,
        created_at=now,
    )
    db.add(grant)
    campaign.recipients_count += 1
    campaign.coins_distributed += coins
    _finish(attribution, "credited", None)
    db.flush()
    return _result(grant, campaign.campaign_code)


def process_registration_bonus(
    db: Session,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> BonusResult | None:
    """Credit the user's registration bonus if they qualify; commits its own work.

    Returns the bonus only when it was credited by this call. Never raises:
    on failure the attribution stays ``pending`` for a later retry.
    """
    now = now or datetime.now(timezone.utc)
    try:
        result = _process_locked(db, user_id, now)
        db.commit()
        if result is not None:
            logger.info("Registration bonus credited user_id=%s coins=%d", user_id, result.coins)
        return result
    except IntegrityError:
        # A concurrent request or another account with the same identity won.
        db.rollback()
        logger.info("Registration bonus already claimed concurrently user_id=%s", user_id)
        return _mark_already_claimed(db, user_id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Registration bonus deferred user_id=%s (%s)", user_id, type(exc).__name__)
        return None
    except Exception:
        db.rollback()
        logger.exception("Registration bonus failed user_id=%s", user_id)
        return None


def _mark_already_claimed(db: Session, user_id: uuid.UUID) -> None:
    try:
        attribution = db.scalar(
            select(UserSignupAttribution)
            .where(UserSignupAttribution.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attribution is not None and attribution.bonus_status == "pending":
            credited = db.scalar(
                select(BonusGrant.id).where(BonusGrant.user_id == user_id, BonusGrant.bonus_type == BONUS_TYPE)
            )
            _finish(attribution, "credited" if credited else "not_eligible", None if credited else "already_claimed")
        db.commit()
    except SQLAlchemyError:
        db.rollback()
    return None


def bonus_grant_status(grant: BonusGrant, now: datetime) -> str:
    if grant.coins_remaining > 0 and grant.expires_at > now:
        return "ACTIVE"
    if grant.coins_expired > 0 or (grant.coins_remaining > 0 and grant.expires_at <= now):
        return "EXPIRED"
    return "USED"
