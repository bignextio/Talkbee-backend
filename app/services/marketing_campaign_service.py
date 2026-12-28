"""Marketing referral campaigns: acceptance, attribution, management, analytics.

Campaign referrals live in ``referrals`` (``campaign_id`` set) and are
qualified and credited by :mod:`app.services.referral_service` using the
rules snapshot taken here when the referral is accepted. Nothing in a link or
app request decides a campaign, a reward or an amount: the code is resolved
on the server and UTM tags are stored as labels only.

Callers own the transaction: commit on success and rollback on failure.
"""
import csv
import hashlib
import hmac
import io
import logging
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date, cast, distinct, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.account_status import is_account_deleted, is_account_pending_deletion
from app.core.exceptions import LocalizedHTTPException
from app.models.call import Call
from app.models.coin_purchase import CoinPurchase
from app.models.marketing_campaign import (
    CODE_PATTERN,
    USER_CODE_PATTERN,
    UTM_PATTERN,
    MarketingAttribution,
    MarketingCampaign,
    MarketingCampaignBatch,
    MarketingCampaignCode,
    MarketingCampaignExpense,
)
from app.models.referral import Referral, ReferralCode, ReferralEvent, ReferralReward
from app.models.registration_bonus import BonusCampaign, BonusGrant
from app.models.user import User
from app.services import referral_service
from app.services.registration_bonus_service import identity_hash

logger = logging.getLogger(__name__)

CODE_RE = re.compile(CODE_PATTERN)
USER_CODE_RE = re.compile(USER_CODE_PATTERN)
UTM_RE = re.compile(UTM_PATTERN)
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")
DEFAULT_TIMEZONE = "Asia/Kolkata"
SNAPSHOT_VERSION = 1

# Default UTM tags for generated links, per campaign type.
DEFAULT_UTM = {
    "qr_marketing": ("qr_code", "qr"),
    "influencer": ("influencer", "social"),
    "social_media": ("social", "social"),
    "college": ("college", "offline"),
    "affiliate": ("affiliate", "referral"),
    "offline": ("offline", "print"),
    "other": ("marketing", "referral"),
}

# Transitions an admin may make. Archived is final.
TRANSITIONS = {
    "activate": ({"draft", "paused", "completed"}, "active"),
    "pause": ({"active"}, "paused"),
    "complete": ({"active", "paused"}, "completed"),
    "archive": ({"draft", "active", "paused", "completed"}, "archived"),
}
# The public code can change only while nothing is being accepted with it.
CODE_CHANGE_STATUSES = {"draft", "paused"}


class CampaignError(Exception):
    """Admin-facing failure: HTTP status, message key and a short reason."""

    def __init__(self, status_code: int, key: str, reason: str | None = None):
        super().__init__(reason or key)
        self.status_code = status_code
        self.key = key
        self.reason = reason


class CampaignClaimRefused(LocalizedHTTPException):
    """A campaign code did not create a referral; ``outcome`` says why."""

    def __init__(self, status_code: int, message_key: str, outcome: str):
        super().__init__(status_code, message_key)
        self.outcome = outcome


# --------------------------------------------------
# Codes, hashes and small helpers
# --------------------------------------------------

def normalize_code(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    if not code.isascii() or not CODE_RE.fullmatch(code) or USER_CODE_RE.fullmatch(code):
        return None
    return code


def find_code(db: Session, raw: str | None) -> MarketingCampaignCode | None:
    """The campaign code row for ``raw``, active or retired, else None."""
    code = normalize_code(raw)
    if code is None:
        return None
    return db.scalar(select(MarketingCampaignCode).where(MarketingCampaignCode.code == code))


def code_problem(db: Session, raw: str | None, *, campaign_id: UUID | None = None) -> str | None:
    """Why a code cannot be used, or None when it is free."""
    if not isinstance(raw, str) or not raw.strip():
        return "missing"
    candidate = raw.strip().upper()
    if not candidate.isascii() or not CODE_RE.fullmatch(candidate):
        return "format"
    if USER_CODE_RE.fullmatch(candidate):
        return "looks_like_user_code"
    existing = db.scalar(select(MarketingCampaignCode).where(MarketingCampaignCode.code == candidate))
    if existing is not None:
        return "same_as_current" if existing.campaign_id == campaign_id and existing.is_active else "taken"
    if db.scalar(select(ReferralCode.id).where(ReferralCode.referral_code == candidate)):
        return "taken"
    return None


def generate_code(db: Session, slug: str) -> str:
    """A readable unused code such as TEACUP7K3Q from the campaign slug."""
    stem = re.sub(r"[^A-Z0-9]", "", slug.upper())[:10] or "EMO"
    for _ in range(20):
        suffix = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
        candidate = f"{stem}{suffix}"
        if code_problem(db, candidate) is None:
            return candidate
    raise CampaignError(409, "marketing_campaign.code_unavailable", "could not generate a free code")


def _keyed_hash(kind: str, value: str | None) -> str | None:
    if not value:
        return None
    from app.core.security import JWT_SECRET_KEY

    return hmac.new(JWT_SECRET_KEY.encode(), f"marketing-{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def install_hash(install_id: str | None) -> str | None:
    return _keyed_hash("install", install_id.strip() if isinstance(install_id, str) else None)


def visitor_hash(visitor: str | None) -> str | None:
    return _keyed_hash("visitor", visitor.strip() if isinstance(visitor, str) else None)


def clean_utm(utm: dict | None) -> dict:
    """Keep only well-formed UTM tags. They are labels, never trusted."""
    cleaned = {}
    for key in UTM_KEYS:
        value = (utm or {}).get(key)
        if isinstance(value, str):
            value = value.strip()[:100]
            if UTM_RE.fullmatch(value):
                cleaned[key] = value
    return cleaned


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def day_start(campaign: MarketingCampaign, now: datetime) -> datetime:
    """Start of the campaign's current calendar day, in UTC."""
    tz = zone(campaign.timezone)
    local = now.astimezone(tz)
    return datetime.combine(local.date(), time(), tzinfo=tz).astimezone(timezone.utc)


def is_accepting(campaign: MarketingCampaign, code: MarketingCampaignCode, now: datetime) -> bool:
    return (
        campaign.status == "active" and code.is_active
        and (campaign.starts_at is None or now >= campaign.starts_at)
        and (campaign.ends_at is None or now < campaign.ends_at)
    )


def resolve_batch(db: Session, campaign_id: UUID, utm_content: str | None) -> MarketingCampaignBatch | None:
    if not utm_content:
        return None
    return db.scalar(select(MarketingCampaignBatch).where(
        MarketingCampaignBatch.campaign_id == campaign_id,
        func.lower(MarketingCampaignBatch.utm_content) == utm_content.lower(),
    ))


def _user_usable(user: User | None) -> bool:
    return (
        user is not None and user.is_active and not is_account_pending_deletion(user)
        and not is_account_deleted(user)
    )


def build_snapshot(campaign: MarketingCampaign, code: MarketingCampaignCode, cfg, now: datetime) -> dict:
    """The obligations a referral accepted now carries, whatever changes later."""
    if campaign.use_global_qualification:
        event, min_seconds = cfg.qualification_event, cfg.min_call_seconds
        window_days, claim_hours = cfg.qualification_window_days, cfg.claim_window_hours
        min_purchase, min_spent = None, None
    else:
        event, min_seconds = campaign.qualification_event, campaign.min_call_seconds
        window_days, claim_hours = campaign.qualification_window_days, campaign.claim_window_hours
        min_purchase, min_spent = campaign.min_purchase_coins, campaign.min_purchased_coins_spent
    referrer_paid = campaign.referrer_reward_enabled and campaign.reward_recipient_mode != "none"
    return {
        "version": SNAPSHOT_VERSION,
        "source": "campaign",
        "campaign_id": str(campaign.id),
        "campaign_name": campaign.name,
        "code": code.code,
        "reward_type": campaign.reward_type,
        "recipient_mode": campaign.reward_recipient_mode,
        "beneficiary_user_id": str(campaign.beneficiary_user_id) if campaign.beneficiary_user_id else None,
        "referrer_coins": campaign.referrer_reward_coins if referrer_paid else 0,
        "friend_coins": campaign.friend_reward_coins if campaign.friend_reward_enabled else 0,
        "qualification_event": event,
        "min_call_seconds": min_seconds,
        "qualification_window_days": window_days,
        "claim_window_hours": claim_hours,
        "min_purchase_coins": min_purchase,
        "min_purchased_coins_spent": min_spent,
        "accepted_at": now.isoformat(),
    }


# --------------------------------------------------
# Acceptance and attribution
# --------------------------------------------------

def _refuse(outcome: str, status_code: int = 404, key: str = "referral.claim_invalid_code"):
    # Limits and inactive campaigns share the generic message so rules are not revealed.
    raise CampaignClaimRefused(status_code, key, outcome)


def claim_campaign_referral(
    db: Session,
    user_id: UUID,
    code: MarketingCampaignCode,
    *,
    source: str,
    ip: str | None = None,
    utm: dict | None = None,
    install_id: str | None = None,
) -> Referral:
    """Accept a new account into a campaign. Never credits coins.

    The campaign row is locked first, so lifetime and daily limits hold under
    concurrent sign-ups; then the participants, in a fixed order.
    """
    now = datetime.now(timezone.utc)
    cfg = referral_service.get_program_settings(db)
    campaign = db.scalar(select(MarketingCampaign).where(MarketingCampaign.id == code.campaign_id).with_for_update())
    code = db.scalar(select(MarketingCampaignCode).where(MarketingCampaignCode.id == code.id)
                     .execution_options(populate_existing=True))
    beneficiary_id = campaign.beneficiary_user_id if campaign.reward_recipient_mode != "none" else None

    locked: dict[UUID, User] = {}
    for participant_id in sorted({user_id, *([beneficiary_id] if beneficiary_id else [])}, key=str):
        participant = db.scalar(select(User).where(User.id == participant_id).with_for_update()
                                .execution_options(populate_existing=True))
        if participant is not None:
            locked[participant_id] = participant

    user = locked.get(user_id)
    if not _user_usable(user):
        _refuse("not_eligible", 403, "referral.claim_active_account_required")
    if beneficiary_id == user_id:
        _refuse("not_eligible", 422, "referral.claim_self_referral")
    if db.scalar(select(Referral.id).where(Referral.referred_user_id == user_id)):
        _refuse("not_eligible", 409, "referral.claim_already_claimed")

    snapshot = build_snapshot(campaign, code, cfg, now)
    if user.created_at is None or now > user.created_at + timedelta(hours=snapshot["claim_window_hours"]):
        _refuse("not_eligible", 403, "referral.claim_window_expired")
    if not is_accepting(campaign, code, now):
        _refuse("campaign_inactive")
    if snapshot["referrer_coins"] == 0 and snapshot["friend_coins"] == 0:
        # Tracking only: count the user for the campaign without spending
        # their one referral on something that pays nobody.
        _refuse("tracked")

    today = day_start(campaign, now)
    lifetime = db.scalar(select(func.count()).select_from(Referral).where(Referral.campaign_id == campaign.id)) or 0
    if campaign.max_lifetime_referrals is not None and lifetime >= campaign.max_lifetime_referrals:
        _refuse("limit_reached")
    today_count = db.scalar(select(func.count()).select_from(Referral).where(
        Referral.campaign_id == campaign.id, Referral.created_at >= today,
    )) or 0
    if campaign.max_daily_referrals is not None and today_count >= campaign.max_daily_referrals:
        _refuse("limit_reached")

    # Platform rules: one referral per Google account, none after a paid call.
    referred_identity = identity_hash(getattr(user, "google_id", None))
    if referred_identity is not None and db.scalar(
        select(Referral.id).where(Referral.referred_identity_hash == referred_identity)
    ):
        _refuse("not_eligible", 409, "referral.claim_already_claimed")
    if db.scalar(select(Call.id).where(
        Call.caller_id == user_id, Call.status == "ended", Call.coins_charged > 0,
    ).limit(1)) is not None:
        _refuse("not_eligible", 403, "referral.claim_after_paid_call")

    ip_digest = referral_service.hash_ip(ip)
    flags: list[str] = []
    # Platform-wide check: always on, whatever the campaign settings say.
    if ip_digest is not None:
        same_ip = db.scalar(select(func.count()).select_from(Referral).where(
            Referral.ip_hash == ip_digest, Referral.created_at >= now - timedelta(days=1),
        )) or 0
        if same_ip >= cfg.max_attributions_per_ip_per_day:
            flags.append("ip_velocity")
    if campaign.fraud_checks_enabled:
        if campaign.max_network_signups_per_day is not None and ip_digest is not None:
            same_network = db.scalar(select(func.count()).select_from(Referral).where(
                Referral.campaign_id == campaign.id, Referral.ip_hash == ip_digest, Referral.created_at >= today,
            )) or 0
            if same_network >= campaign.max_network_signups_per_day:
                flags.append("network_limit")
        if campaign.manual_review_threshold_per_day is not None and today_count >= campaign.manual_review_threshold_per_day:
            flags.append("review_threshold")
    if campaign.hold_all_for_review:
        flags.append("manual_review")
    if snapshot["referrer_coins"] > 0:
        beneficiary = locked.get(beneficiary_id)
        if not _user_usable(beneficiary):
            flags.append("beneficiary_ineligible")
        elif campaign.minimum_beneficiary_account_age_days and (
            beneficiary.created_at is None
            or beneficiary.created_at > now - timedelta(days=campaign.minimum_beneficiary_account_age_days)
        ):
            flags.append("beneficiary_too_new")

    utm = clean_utm(utm)
    batch = resolve_batch(db, campaign.id, utm.get("utm_content"))
    referral = Referral(
        referrer_user_id=beneficiary_id,
        referred_user_id=user_id,
        referral_code=None,
        campaign_id=campaign.id,
        campaign_code_id=code.id,
        campaign_batch_id=batch.id if batch else None,
        rules_snapshot=snapshot,
        status="registered",
        created_at=now,
        attribution_source=source,
        attribution_campaign=utm.get("utm_campaign"),
        ip_hash=ip_digest,
        referred_identity_hash=referred_identity,
        flagged=bool(flags),
        flag_reasons=flags,
    )
    db.add(referral)
    user.referral_claim_expires_at = None
    db.flush()
    event_args = dict(code=code.code, referral_id=referral.id, user_id=user_id, at=now,
                      campaign_id=campaign.id, batch_id=referral.campaign_batch_id, utm=utm)
    if source == "install_referrer":
        referral_service.record_event(db, "install_attributed", **event_args)
    referral_service.record_event(db, "registration_completed", **event_args)
    _upsert_attribution(db, user, campaign, code, batch, source=source, outcome="referred", utm=utm,
                        install_id=install_id, referral_id=referral.id, now=now)
    if flags:
        logger.info("Campaign referral %s held for review", referral.id)
    db.flush()
    return referral


def _upsert_attribution(db, user, campaign, code, batch, *, source, outcome, utm, install_id, referral_id, now) -> None:
    first_open_at = None
    digest = install_hash(install_id)
    if digest is not None:
        opened = db.scalar(select(ReferralEvent).where(
            ReferralEvent.event_type == "first_open", ReferralEvent.visitor_hash == digest,
        ))
        if opened is not None and opened.campaign_id == campaign.id:
            first_open_at = opened.created_at
            opened.user_id = opened.user_id or user.id
    values = {
        "user_id": user.id, "campaign_id": campaign.id, "campaign_code_id": code.id,
        "batch_id": batch.id if batch else None, "referral_id": referral_id, "source": source,
        "outcome": outcome, "first_open_at": first_open_at, "registered_at": user.created_at or now,
        **{key: utm.get(key) for key in UTM_KEYS},
    }
    statement = pg_insert(MarketingAttribution).values(**values)
    # A user belongs to one campaign; a later successful claim upgrades the row.
    statement = statement.on_conflict_do_update(
        index_elements=["user_id"],
        set_={"referral_id": statement.excluded.referral_id, "outcome": statement.excluded.outcome},
        where=MarketingAttribution.referral_id.is_(None) & (MarketingAttribution.campaign_id == campaign.id)
        & statement.excluded.referral_id.is_not(None),
    )
    db.execute(statement)


def record_unrewarded_attribution(
    db: Session, user_id: UUID, raw_code: str, *, source: str, utm: dict | None = None,
    install_id: str | None = None, outcome: str = "not_eligible",
) -> None:
    """Count a campaign registration that created no referral. Never raises."""
    code = find_code(db, raw_code)
    if code is None:
        return
    try:
        with db.begin_nested():
            user = db.get(User, user_id)
            campaign = db.get(MarketingCampaign, code.campaign_id)
            if user is None or campaign is None:
                return
            cleaned = clean_utm(utm)
            _upsert_attribution(
                db, user, campaign, code, resolve_batch(db, campaign.id, cleaned.get("utm_content")),
                source=source if source in ("install_referrer", "link", "manual", "signup", "legacy_utm") else "signup",
                outcome=outcome, utm=cleaned, install_id=install_id, referral_id=None,
                now=datetime.now(timezone.utc),
            )
    except Exception:
        logger.exception("Could not record campaign attribution for %s", user_id)


def code_for_utm_campaign(db: Session, utm_campaign: str | None) -> MarketingCampaignCode | None:
    """The live code of the one campaign tagged ``utm_campaign``, if exactly one.

    App builds that only read the code when it is ten characters long still
    send the link's utm_campaign, so their campaign sign-ups are attributed
    by tag. Ambiguous tags attribute nothing.
    """
    if not isinstance(utm_campaign, str) or not UTM_RE.fullmatch(utm_campaign.strip()):
        return None
    rows = db.execute(
        select(MarketingCampaignCode)
        .join(MarketingCampaign, MarketingCampaign.id == MarketingCampaignCode.campaign_id)
        .where(func.lower(MarketingCampaign.utm_campaign) == utm_campaign.strip().lower(),
               MarketingCampaign.status != "archived", MarketingCampaignCode.is_active.is_(True))
        .limit(2)
    ).scalars().all()
    return rows[0] if len(rows) == 1 else None


def bonus_code_for(db: Session, raw_code: str | None) -> str | None:
    """The registration bonus code of the campaign behind ``raw_code``, if any."""
    code = find_code(db, raw_code)
    if code is None:
        return None
    return db.scalar(select(BonusCampaign.campaign_code).where(BonusCampaign.marketing_campaign_id == code.campaign_id))


def record_click(db: Session, raw_code: str, *, utm: dict | None = None, visitor: str | None = None,
                 click: dict | None = None) -> bool:
    """A /go/ref/<code> open. Campaign clicks carry campaign, batch and UTM tags.

    ``click`` is the Worker's cleaned context: source, device and location.
    """
    normalized = raw_code.strip().upper() if isinstance(raw_code, str) else ""
    code = find_code(db, normalized)
    if code is not None:
        cleaned = clean_utm(utm)
        batch = resolve_batch(db, code.campaign_id, cleaned.get("utm_content"))
        referral_service.record_event(
            db, "link_opened", code=code.code, campaign_id=code.campaign_id,
            batch_id=batch.id if batch else None, utm=cleaned, visitor_hash=visitor_hash(visitor), click=click,
        )
        return True
    if referral_service.active_code(db, normalized) is None:
        return False
    referral_service.record_event(db, "link_opened", code=normalized, click=click)
    return True


def record_first_open(db: Session, raw_code: str, install_id: str, *, utm: dict | None = None) -> bool:
    """First launch of an install that came from a campaign link.

    Counted once per install (unique index on the install hash), so repeated
    launches and retries never add to it. Reported by the app: shown in
    analytics as observed-but-unverified.
    """
    code = find_code(db, raw_code)
    digest = install_hash(install_id)
    if code is None or digest is None:
        return False
    cleaned = clean_utm(utm)
    batch = resolve_batch(db, code.campaign_id, cleaned.get("utm_content"))
    values = {
        "event_type": "first_open", "referral_code": code.code, "campaign_id": code.campaign_id,
        "batch_id": batch.id if batch else None, "visitor_hash": digest, **cleaned,
    }
    inserted = db.scalar(pg_insert(ReferralEvent).values(**values).on_conflict_do_nothing(
        index_elements=["visitor_hash"], index_where=text("event_type = 'first_open'"),
    ).returning(ReferralEvent.id))
    return inserted is not None


# --------------------------------------------------
# Admin management
# --------------------------------------------------

EDITABLE_FIELDS = (
    "name", "description", "campaign_type", "starts_at", "ends_at", "timezone", "internal_notes",
    "utm_source", "utm_medium", "utm_campaign",
    "reward_recipient_mode", "beneficiary_user_id", "reward_type",
    "referrer_reward_enabled", "referrer_reward_coins", "friend_reward_enabled", "friend_reward_coins",
    "use_global_qualification", "qualification_event", "min_call_seconds", "qualification_window_days",
    "claim_window_hours", "minimum_beneficiary_account_age_days", "min_purchase_coins", "min_purchased_coins_spent",
    "fraud_checks_enabled", "max_lifetime_referrals", "max_daily_referrals", "max_network_signups_per_day",
    "manual_review_threshold_per_day", "hold_all_for_review", "signup_bonus_enabled",
)
BONUS_FIELDS = ("bonus_coins", "validity_days", "max_recipients", "max_total_coins", "min_app_version",
                "description", "notification_message")


def audit_snapshot(campaign: MarketingCampaign) -> dict:
    data = {"slug": campaign.slug, "status": campaign.status}
    for name in EDITABLE_FIELDS:
        value = getattr(campaign, name)
        data[name] = value.isoformat() if isinstance(value, datetime) else (str(value) if isinstance(value, UUID) else value)
    return data


def active_code(db: Session, campaign_id: UUID) -> MarketingCampaignCode | None:
    return db.scalar(select(MarketingCampaignCode).where(
        MarketingCampaignCode.campaign_id == campaign_id, MarketingCampaignCode.is_active.is_(True),
    ))


def linked_bonus(db: Session, campaign_id: UUID, *, for_update: bool = False) -> BonusCampaign | None:
    query = select(BonusCampaign).where(BonusCampaign.marketing_campaign_id == campaign_id)
    return db.scalar(query.with_for_update() if for_update else query)


def _check_beneficiary(db: Session, campaign: MarketingCampaign, *, strict: bool) -> None:
    if campaign.reward_recipient_mode == "none":
        if campaign.referrer_reward_enabled:
            raise CampaignError(422, "marketing_campaign.invalid", "a referrer reward needs a recipient account")
        return
    if campaign.beneficiary_user_id is None:
        # Drafts may be saved unfinished; going live needs the account.
        if strict:
            raise CampaignError(422, "marketing_campaign.invalid", "choose the account that receives the referrer reward")
        return
    beneficiary = db.get(User, campaign.beneficiary_user_id)
    if beneficiary is None:
        raise CampaignError(422, "marketing_campaign.invalid", "the reward account does not exist")
    if strict and not _user_usable(beneficiary):
        raise CampaignError(422, "marketing_campaign.invalid", "the reward account is not active")
    if strict and campaign.minimum_beneficiary_account_age_days and (
        beneficiary.created_at is None
        or beneficiary.created_at > datetime.now(timezone.utc) - timedelta(days=campaign.minimum_beneficiary_account_age_days)
    ):
        raise CampaignError(422, "marketing_campaign.invalid", "the reward account is newer than the minimum account age")


def validate(db: Session, campaign: MarketingCampaign, *, strict: bool = False) -> None:
    """Business rules beyond the schema. ``strict`` applies when going live."""
    if campaign.starts_at and campaign.ends_at and campaign.ends_at <= campaign.starts_at:
        raise CampaignError(422, "marketing_campaign.invalid", "ends_at must be after starts_at")
    try:
        ZoneInfo(campaign.timezone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise CampaignError(422, "marketing_campaign.invalid", "unknown timezone") from None
    if campaign.referrer_reward_enabled and campaign.referrer_reward_coins <= 0:
        raise CampaignError(422, "marketing_campaign.invalid", "referrer reward coins must be positive")
    if campaign.friend_reward_enabled and campaign.friend_reward_coins <= 0:
        raise CampaignError(422, "marketing_campaign.invalid", "friend reward coins must be positive")
    if not campaign.referrer_reward_enabled:
        campaign.referrer_reward_coins = campaign.referrer_reward_coins or 0
    for name in UTM_KEYS[:3]:
        value = getattr(campaign, name)
        if value is not None and not UTM_RE.fullmatch(value):
            raise CampaignError(422, "marketing_campaign.invalid", f"{name} may use letters, digits, '.', '_' and '-'")
    _check_beneficiary(db, campaign, strict=strict)
    if strict and campaign.ends_at is not None and campaign.ends_at <= datetime.now(timezone.utc):
        raise CampaignError(422, "marketing_campaign.invalid", "the end date has passed")


def _sync_bonus(db: Session, campaign: MarketingCampaign) -> None:
    """The sign-up bonus pays only while wanted and the campaign is active."""
    bonus = linked_bonus(db, campaign.id, for_update=True)
    if bonus is None:
        return
    bonus.enabled = campaign.signup_bonus_enabled and campaign.status == "active"
    bonus.starts_at = campaign.starts_at
    bonus.ends_at = campaign.ends_at
    bonus.name = campaign.name[:120]


def set_signup_bonus(db: Session, campaign: MarketingCampaign, values: dict) -> BonusCampaign:
    """Create or change the campaign's registration bonus (promo coins at sign-up)."""
    bonus = linked_bonus(db, campaign.id, for_update=True)
    if bonus is None:
        code = active_code(db, campaign.id)
        if code is None:
            raise CampaignError(409, "marketing_campaign.invalid", "the campaign has no code")
        missing = [name for name in ("bonus_coins", "validity_days") if values.get(name) is None]
        if missing:
            raise CampaignError(422, "marketing_campaign.invalid", f"sign-up bonus needs {', '.join(missing)}")
        bonus = BonusCampaign(
            bonus_type="registration", campaign_code=code.code, name=campaign.name[:120], enabled=False,
            marketing_campaign_id=campaign.id,
            description=values.get("description") or f"{campaign.name} welcome bonus"[:255],
            notification_message=values.get("notification_message") or "You received {coins} bonus coins.",
            bonus_coins=values["bonus_coins"], validity_days=values["validity_days"],
        )
        db.add(bonus)
    for name in BONUS_FIELDS:
        if name in values and values[name] is not None:
            setattr(bonus, name, values[name])
    for name in ("max_recipients", "max_total_coins", "min_app_version"):
        if name in values and values[name] is None:
            setattr(bonus, name, None)
    db.flush()
    _sync_bonus(db, campaign)
    return bonus


def create_campaign(db: Session, values: dict, *, admin_id: UUID | None) -> MarketingCampaign:
    values = dict(values)
    requested_code = values.pop("referral_code", None)
    bonus_values = values.pop("signup_bonus", None)
    slug = values.pop("slug")
    campaign = MarketingCampaign(slug=slug, status="draft", created_by_admin_id=admin_id, **values)
    # Column defaults apply at flush; validation needs them now.
    for column in MarketingCampaign.__table__.columns:
        if column.default is not None and column.default.is_scalar and getattr(campaign, column.key) is None:
            setattr(campaign, column.key, column.default.arg)
    source, medium = DEFAULT_UTM.get(campaign.campaign_type, DEFAULT_UTM["other"])
    campaign.utm_source = campaign.utm_source or source
    campaign.utm_medium = campaign.utm_medium or medium
    campaign.utm_campaign = campaign.utm_campaign or slug
    validate(db, campaign)
    if requested_code:
        problem = code_problem(db, requested_code)
        if problem:
            raise CampaignError(409 if problem == "taken" else 422, "marketing_campaign.code_unavailable", problem)
        code_value = requested_code.strip().upper()
    else:
        code_value = generate_code(db, slug)
    if db.scalar(select(MarketingCampaign.id).where(MarketingCampaign.slug == slug)):
        raise CampaignError(409, "marketing_campaign.slug_taken", "slug already used")
    db.add(campaign)
    try:
        with db.begin_nested():
            db.flush()
            db.add(MarketingCampaignCode(campaign_id=campaign.id, code=code_value, created_by_admin_id=admin_id))
            db.flush()
    except IntegrityError:
        raise CampaignError(409, "marketing_campaign.code_unavailable", "taken") from None
    if bonus_values:
        set_signup_bonus(db, campaign, bonus_values)
    return campaign


def update_campaign(db: Session, campaign: MarketingCampaign, changes: dict) -> MarketingCampaign:
    """Edit settings. Accepted referrals keep their snapshot; nothing paid changes."""
    if campaign.status == "archived":
        raise CampaignError(409, "marketing_campaign.archived", "archived campaigns cannot be edited")
    changes = dict(changes)
    bonus_values = changes.pop("signup_bonus", None)
    if "slug" in changes:
        slug = changes.pop("slug")
        if slug != campaign.slug:
            if campaign.status != "draft":
                raise CampaignError(409, "marketing_campaign.invalid", "the slug can change only in draft")
            if db.scalar(select(MarketingCampaign.id).where(MarketingCampaign.slug == slug)):
                raise CampaignError(409, "marketing_campaign.slug_taken", "slug already used")
            campaign.slug = slug
    for name, value in changes.items():
        if name in EDITABLE_FIELDS:
            setattr(campaign, name, value)
    if campaign.reward_recipient_mode == "none":
        campaign.referrer_reward_enabled = False
    validate(db, campaign, strict=campaign.status == "active")
    if bonus_values is not None:
        set_signup_bonus(db, campaign, bonus_values)
    _sync_bonus(db, campaign)
    db.flush()
    return campaign


def transition(db: Session, campaign: MarketingCampaign, action: str) -> MarketingCampaign:
    allowed, target = TRANSITIONS[action]
    if campaign.status not in allowed:
        raise CampaignError(409, "marketing_campaign.invalid_transition", f"cannot {action} a {campaign.status} campaign")
    now = datetime.now(timezone.utc)
    if target == "active":
        if active_code(db, campaign.id) is None:
            raise CampaignError(409, "marketing_campaign.invalid", "the campaign has no code")
        validate(db, campaign, strict=True)
        campaign.activated_at = campaign.activated_at or now
    if target == "archived":
        campaign.archived_at = now
    # Pausing stops new referrals only: accepted ones can still qualify.
    campaign.status = target
    _sync_bonus(db, campaign)
    db.flush()
    return campaign


def change_code(db: Session, campaign: MarketingCampaign, requested: str | None, *, admin_id: UUID | None) -> MarketingCampaignCode:
    """Replace the public code. Old referrals keep pointing at their code row."""
    if campaign.status not in CODE_CHANGE_STATUSES:
        raise CampaignError(409, "marketing_campaign.code_change_not_allowed",
                            "pause the campaign before changing its code")
    current = db.scalar(select(MarketingCampaignCode).where(
        MarketingCampaignCode.campaign_id == campaign.id, MarketingCampaignCode.is_active.is_(True),
    ).with_for_update())
    if requested:
        problem = code_problem(db, requested, campaign_id=campaign.id)
        if problem:
            raise CampaignError(409 if problem in ("taken", "same_as_current") else 422,
                                "marketing_campaign.code_unavailable", problem)
        value = requested.strip().upper()
    else:
        value = generate_code(db, campaign.slug)
    now = datetime.now(timezone.utc)
    try:
        with db.begin_nested():
            if current is not None:
                current.is_active = False
                current.retired_at = now
                db.flush()
            new = MarketingCampaignCode(campaign_id=campaign.id, code=value, created_by_admin_id=admin_id)
            db.add(new)
            db.flush()
    except IntegrityError:
        raise CampaignError(409, "marketing_campaign.code_unavailable", "taken") from None
    return new


def campaign_link(campaign: MarketingCampaign, code: str, batch: MarketingCampaignBatch | None = None) -> str:
    params = {key: getattr(campaign, key) for key in ("utm_source", "utm_medium", "utm_campaign") if getattr(campaign, key)}
    if batch is not None:
        params["utm_content"] = batch.utm_content
    base = referral_service.referral_link(code)
    if not params:
        return base
    return f"{base}{'&' if '?' in base else '?'}{urlencode(params)}"


def add_batch(db: Session, campaign: MarketingCampaign, values: dict, *, admin_id: UUID | None) -> MarketingCampaignBatch:
    if campaign.status == "archived":
        raise CampaignError(409, "marketing_campaign.archived", "archived campaigns cannot be edited")
    batch = MarketingCampaignBatch(campaign_id=campaign.id, created_by_admin_id=admin_id, **values)
    try:
        with db.begin_nested():
            db.add(batch)
            db.flush()
    except IntegrityError:
        raise CampaignError(409, "marketing_campaign.batch_exists", "utm_content already used in this campaign") from None
    return batch


def update_batch(db: Session, batch: MarketingCampaignBatch, changes: dict) -> MarketingCampaignBatch:
    # utm_content is the batch's identity in printed links: never changed.
    for name in ("name", "distribution_location", "quantity_distributed", "notes"):
        if name in changes:
            setattr(batch, name, changes[name])
    db.flush()
    return batch


def add_expense(db: Session, campaign: MarketingCampaign, values: dict, *, admin_id: UUID | None) -> MarketingCampaignExpense:
    expense = MarketingCampaignExpense(campaign_id=campaign.id, created_by_admin_id=admin_id, **values)
    db.add(expense)
    db.flush()
    return expense


def void_expense(db: Session, expense: MarketingCampaignExpense, *, admin_id: UUID, reason: str) -> MarketingCampaignExpense:
    if expense.voided_at is not None:
        raise CampaignError(409, "marketing_campaign.expense_voided", "already voided")
    expense.voided_at = datetime.now(timezone.utc)
    expense.voided_by_admin_id = admin_id
    expense.void_reason = reason
    db.flush()
    return expense


# --------------------------------------------------
# Read models
# --------------------------------------------------

def _user_brief(db: Session, user_id: UUID | None) -> dict | None:
    if user_id is None:
        return None
    user = db.get(User, user_id)
    if user is None:
        return {"user_id": user_id, "name": None, "email": None, "is_active": False}
    return {"user_id": user.id, "name": user.name, "email": user.email, "is_active": _user_usable(user)}


def batch_data(campaign: MarketingCampaign, code: str | None, batch: MarketingCampaignBatch) -> dict:
    return {
        "id": batch.id, "name": batch.name, "utm_content": batch.utm_content,
        "distribution_location": batch.distribution_location, "quantity_distributed": batch.quantity_distributed,
        "notes": batch.notes, "created_at": batch.created_at,
        "link": campaign_link(campaign, code, batch) if code else None,
    }


def campaign_data(db: Session, campaign: MarketingCampaign) -> dict:
    codes = db.scalars(select(MarketingCampaignCode).where(MarketingCampaignCode.campaign_id == campaign.id)
                       .order_by(MarketingCampaignCode.created_at.desc())).all()
    current = next((c for c in codes if c.is_active), None)
    batches = db.scalars(select(MarketingCampaignBatch).where(MarketingCampaignBatch.campaign_id == campaign.id)
                         .order_by(MarketingCampaignBatch.created_at)).all()
    expenses = db.scalars(select(MarketingCampaignExpense).where(MarketingCampaignExpense.campaign_id == campaign.id)
                          .order_by(MarketingCampaignExpense.incurred_on.desc(), MarketingCampaignExpense.created_at.desc())).all()
    bonus = linked_bonus(db, campaign.id)
    now = datetime.now(timezone.utc)
    data = {name: getattr(campaign, name) for name in EDITABLE_FIELDS}
    data.update({
        "id": campaign.id, "slug": campaign.slug, "status": campaign.status,
        "accepting_referrals": bool(current and is_accepting(campaign, current, now)),
        "referral_code": current.code if current else None,
        "link": campaign_link(campaign, current.code) if current else None,
        "code_history": [{"code": c.code, "is_active": c.is_active, "created_at": c.created_at,
                          "retired_at": c.retired_at} for c in codes],
        "code_change_allowed": campaign.status in CODE_CHANGE_STATUSES,
        "beneficiary": _user_brief(db, campaign.beneficiary_user_id),
        "batches": [batch_data(campaign, current.code if current else None, b) for b in batches],
        "expenses": [{"id": e.id, "amount": e.amount, "incurred_on": e.incurred_on, "category": e.category,
                      "description": e.description, "voided_at": e.voided_at, "void_reason": e.void_reason,
                      "created_at": e.created_at} for e in expenses],
        "signup_bonus": None if bonus is None else {
            "id": bonus.id, "campaign_code": bonus.campaign_code, "paying": bonus.enabled,
            "bonus_coins": bonus.bonus_coins, "validity_days": bonus.validity_days,
            "max_recipients": bonus.max_recipients, "max_total_coins": bonus.max_total_coins,
            "min_app_version": bonus.min_app_version, "description": bonus.description,
            "notification_message": bonus.notification_message, "recipients_count": bonus.recipients_count,
            "coins_distributed": bonus.coins_distributed,
        },
        "activated_at": campaign.activated_at, "archived_at": campaign.archived_at,
        "created_at": campaign.created_at, "updated_at": campaign.updated_at,
    })
    return data


def _event_counts(db: Session, campaign_ids, date_from, date_to) -> dict:
    query = select(
        ReferralEvent.campaign_id,
        func.count().filter(ReferralEvent.event_type == "link_opened"),
        func.count(distinct(ReferralEvent.visitor_hash)).filter(ReferralEvent.event_type == "link_opened"),
        func.count().filter(ReferralEvent.event_type == "first_open"),
    ).where(ReferralEvent.campaign_id.in_(campaign_ids)).group_by(ReferralEvent.campaign_id)
    query = _period(query, ReferralEvent.created_at, date_from, date_to)
    return {row[0]: row[1:] for row in db.execute(query).all()}


def _period(query, column, date_from, date_to):
    if date_from is not None:
        query = query.where(column >= date_from)
    if date_to is not None:
        query = query.where(column < date_to)
    return query


def list_campaigns(db: Session, *, page: int, limit: int, status: str | None, campaign_type: str | None,
                   search: str | None) -> dict:
    query = select(MarketingCampaign)
    if status:
        query = query.where(MarketingCampaign.status == status)
    elif status is None:
        query = query.where(MarketingCampaign.status != "archived")
    if campaign_type:
        query = query.where(MarketingCampaign.campaign_type == campaign_type)
    if search:
        like = f"%{search.strip().replace('%', '').replace('_', '')}%"
        code_match = select(MarketingCampaignCode.campaign_id).where(MarketingCampaignCode.code == search.strip().upper())
        query = query.where(or_(MarketingCampaign.name.ilike(like), MarketingCampaign.slug.ilike(like),
                                MarketingCampaign.id.in_(code_match)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    campaigns = db.scalars(query.order_by(MarketingCampaign.created_at.desc(), MarketingCampaign.id.desc())
                           .offset((page - 1) * limit).limit(limit)).all()
    ids = [c.id for c in campaigns]
    events = _event_counts(db, ids, None, None) if ids else {}
    registrations = dict(db.execute(select(MarketingAttribution.campaign_id, func.count())
                                    .where(MarketingAttribution.campaign_id.in_(ids))
                                    .group_by(MarketingAttribution.campaign_id)).all()) if ids else {}
    referral_rows = db.execute(select(
        Referral.campaign_id,
        func.count().filter(Referral.status.in_(["qualified", "rewarded"])),
        func.count().filter(Referral.status == "qualified", Referral.flagged.is_(True)),
    ).where(Referral.campaign_id.in_(ids)).group_by(Referral.campaign_id)).all() if ids else []
    referrals = {row[0]: row[1:] for row in referral_rows}
    coins = dict(db.execute(select(Referral.campaign_id, func.coalesce(func.sum(ReferralReward.coins), 0))
                            .join(ReferralReward, ReferralReward.referral_id == Referral.id)
                            .where(Referral.campaign_id.in_(ids), ReferralReward.status == "credited")
                            .group_by(Referral.campaign_id)).all()) if ids else {}
    items = []
    now = datetime.now(timezone.utc)
    for campaign in campaigns:
        code = active_code(db, campaign.id)
        clicks, _unique, first_opens = events.get(campaign.id, (0, 0, 0))
        qualified, pending = referrals.get(campaign.id, (0, 0))
        items.append({
            "id": campaign.id, "name": campaign.name, "slug": campaign.slug, "campaign_type": campaign.campaign_type,
            "status": campaign.status, "referral_code": code.code if code else None,
            "accepting_referrals": bool(code and is_accepting(campaign, code, now)),
            "starts_at": campaign.starts_at, "ends_at": campaign.ends_at,
            "referrer_reward_coins": campaign.referrer_reward_coins if campaign.referrer_reward_enabled else 0,
            "friend_reward_coins": campaign.friend_reward_coins if campaign.friend_reward_enabled else 0,
            "clicks": clicks, "first_opens": first_opens, "registrations": registrations.get(campaign.id, 0),
            "qualified_referrals": qualified, "pending_reviews": pending,
            "reward_coins_distributed": int(coins.get(campaign.id, 0)), "created_at": campaign.created_at,
        })
    return {"items": items, "total": total, "page": page, "limit": limit}


GROUPS = {"batch": "batch_id", "utm_source": "utm_source", "utm_medium": "utm_medium", "utm_content": "utm_content"}
# Known for link clicks only: registrations can't be tied to a click's
# location or source, so these breakdowns show clicks.
CLICK_GROUPS = {"click_source": "click_source", "device": "device", "country": "country", "city": "city"}


def campaign_analytics(db: Session, campaign: MarketingCampaign, *, date_from: datetime | None,
                       date_to: datetime | None, group_by: str | None = None) -> dict:
    """Funnel and money for one campaign.

    Clicks and first opens are counted by when they happened. Everything from
    registration on is a cohort: users who registered in the period, with all
    their activity to date. Estimated values are labelled as such.
    """
    cid = campaign.id
    clicks, unique_clicks, first_opens = _event_counts(db, [cid], date_from, date_to).get(cid, (0, 0, 0))
    cohort = _period(select(MarketingAttribution.user_id, MarketingAttribution.registered_at)
                     .where(MarketingAttribution.campaign_id == cid), MarketingAttribution.registered_at,
                     date_from, date_to).subquery()
    registrations = db.scalar(select(func.count()).select_from(cohort)) or 0
    purchases = db.execute(select(
        func.count(distinct(CoinPurchase.user_id)), func.count(), func.coalesce(func.sum(CoinPurchase.amount), 0),
    ).join(cohort, cohort.c.user_id == CoinPurchase.user_id).where(
        CoinPurchase.payment_status == "paid", CoinPurchase.paid_at >= cohort.c.registered_at,
    )).one()
    calls = db.execute(select(
        func.count(distinct(Call.caller_id)), func.count(), func.coalesce(func.sum(Call.host_earnings), 0),
    ).join(cohort, cohort.c.user_id == Call.caller_id).where(
        Call.status == "ended", Call.coins_charged > 0, Call.connected_at >= cohort.c.registered_at,
    )).one()
    referrals = _period(select(Referral).where(Referral.campaign_id == cid), Referral.created_at, date_from, date_to).subquery()
    statuses = db.execute(select(
        func.count(),
        func.count().filter(referrals.c.status.in_(["qualified", "rewarded"])),
        func.count().filter(referrals.c.status == "qualified", referrals.c.flagged.is_(True)),
        func.count().filter(referrals.c.status == "rewarded"),
        func.count().filter(referrals.c.status == "rejected"),
        func.count().filter(referrals.c.status == "expired"),
        func.count().filter(referrals.c.status == "registered"),
    ).select_from(referrals)).one()
    coins = dict(db.execute(select(ReferralReward.reward_type, func.coalesce(func.sum(ReferralReward.coins), 0))
                            .join(referrals, referrals.c.id == ReferralReward.referral_id)
                            .where(ReferralReward.status == "credited").group_by(ReferralReward.reward_type)).all())
    bonus = linked_bonus(db, cid)
    bonus_coins = 0
    if bonus is not None:
        bonus_coins = db.scalar(select(func.coalesce(func.sum(BonusGrant.coins_granted), 0))
                                .join(cohort, cohort.c.user_id == BonusGrant.user_id)
                                .where(BonusGrant.campaign_id == bonus.id)) or 0
    expense_query = select(func.coalesce(func.sum(MarketingCampaignExpense.amount), 0)).where(
        MarketingCampaignExpense.campaign_id == cid, MarketingCampaignExpense.voided_at.is_(None))
    tz = zone(campaign.timezone)
    if date_from is not None:
        expense_query = expense_query.where(MarketingCampaignExpense.incurred_on >= date_from.astimezone(tz).date())
    if date_to is not None:
        expense_query = expense_query.where(MarketingCampaignExpense.incurred_on < date_to.astimezone(tz).date()
                                            + timedelta(days=1 if date_to.astimezone(tz).time() != time() else 0))
    expenses = Decimal(db.scalar(expense_query) or 0)

    referrer_coins, friend_coins = int(coins.get("referrer", 0)), int(coins.get("referred", 0))
    revenue = Decimal(purchases[2])
    host_payouts = Decimal(calls[2])
    net = revenue - host_payouts - expenses
    total, qualified, pending, approved, rejected, expired, in_progress = statuses
    result = {
        "campaign_id": cid, "date_from": date_from, "date_to": date_to,
        "observed": {
            "link_clicks": clicks, "first_opens": first_opens, "registrations": registrations,
            "referrals_accepted": total, "first_purchases": purchases[0], "paying_users": purchases[0],
            "purchases": purchases[1], "paid_calls": calls[1], "users_with_paid_call": calls[0],
            "qualified_referrals": qualified, "pending_reviews": pending, "approved_referrals": approved,
            "rejected_referrals": rejected, "expired_referrals": expired, "in_progress_referrals": in_progress,
            "referrer_coins_distributed": referrer_coins, "friend_coins_distributed": friend_coins,
            "signup_bonus_coins_distributed": int(bonus_coins),
            "total_coins_distributed": referrer_coins + friend_coins + int(bonus_coins),
            "gross_purchase_revenue": revenue, "campaign_expenses": expenses,
        },
        "estimated": {
            "unique_clicks": unique_clicks,
            "attributable_host_payouts": host_payouts,
            "net_contribution": net,
            "roi": (net / expenses).quantize(Decimal("0.0001")) if expenses > 0 else None,
        },
        "funnel": [
            {"step": "link_clicks", "count": clicks},
            {"step": "first_opens", "count": first_opens},
            {"step": "registrations", "count": registrations},
            {"step": "first_purchases", "count": purchases[0]},
            {"step": "paid_calls", "count": calls[0]},
            {"step": "qualified_referrals", "count": qualified},
        ],
        "daily": _daily(db, campaign, date_from, date_to),
        "breakdown": (_click_breakdown(db, campaign, group_by, date_from, date_to) if group_by in CLICK_GROUPS
                      else _breakdown(db, campaign, group_by, date_from, date_to) if group_by else None),
        "definitions": {
            "link_clicks": "Opens of the campaign link recorded by the link service. A Play Store redirect is a click, not an install.",
            "unique_clicks": "Estimated: distinct visitors per day by a salted hash of network and browser.",
            "first_opens": "First launch of an install from this campaign, reported once per install by the app.",
            "registrations": "New accounts attributed to the campaign in the period; later activity counts for this cohort.",
            "attributable_host_payouts": "Estimated: host earnings from paid calls made by the cohort.",
            "net_contribution": "Estimated: purchase revenue minus attributable host payouts minus expenses. Coin rewards are not valued in rupees.",
            "roi": "Estimated: net contribution divided by expenses.",
            "click_breakdown": "Source, device, country and city are known for link clicks only: source from the "
                               "in-app browser or referring page, location approximate from the visitor's network "
                               "(Cloudflare). Clicks recorded before this was added show as unknown.",
        },
    }
    return result


def _daily(db: Session, campaign: MarketingCampaign, date_from, date_to) -> list[dict]:
    tz_name = zone(campaign.timezone).key
    day = cast(func.timezone(tz_name, ReferralEvent.created_at), Date)
    events = _period(select(day, func.count().filter(ReferralEvent.event_type == "link_opened"),
                            func.count().filter(ReferralEvent.event_type == "first_open"))
                     .where(ReferralEvent.campaign_id == campaign.id).group_by(day), ReferralEvent.created_at,
                     date_from, date_to)
    reg_day = cast(func.timezone(tz_name, MarketingAttribution.registered_at), Date)
    regs = _period(select(reg_day, func.count()).where(MarketingAttribution.campaign_id == campaign.id).group_by(reg_day),
                   MarketingAttribution.registered_at, date_from, date_to)
    rows: dict[date, dict] = {}
    for d, c, o in db.execute(events).all():
        rows.setdefault(d, {"date": d, "link_clicks": 0, "first_opens": 0, "registrations": 0}).update(link_clicks=c, first_opens=o)
    for d, r in db.execute(regs).all():
        rows.setdefault(d, {"date": d, "link_clicks": 0, "first_opens": 0, "registrations": 0})["registrations"] = r
    return [rows[d] for d in sorted(rows)][-366:]


def _breakdown(db: Session, campaign: MarketingCampaign, group_by: str, date_from, date_to) -> list[dict]:
    column = GROUPS[group_by]
    event_key = getattr(ReferralEvent, column)
    events = _period(select(event_key, func.count().filter(ReferralEvent.event_type == "link_opened"),
                            func.count(distinct(ReferralEvent.visitor_hash)).filter(ReferralEvent.event_type == "link_opened"),
                            func.count().filter(ReferralEvent.event_type == "first_open"))
                     .where(ReferralEvent.campaign_id == campaign.id).group_by(event_key),
                     ReferralEvent.created_at, date_from, date_to)
    attr_key = getattr(MarketingAttribution, column)
    paid = (select(func.count(distinct(CoinPurchase.user_id)))
            .where(CoinPurchase.user_id == MarketingAttribution.user_id, CoinPurchase.payment_status == "paid",
                   CoinPurchase.paid_at >= MarketingAttribution.registered_at).correlate(MarketingAttribution).scalar_subquery())
    revenue = (select(func.coalesce(func.sum(CoinPurchase.amount), 0))
               .where(CoinPurchase.user_id == MarketingAttribution.user_id, CoinPurchase.payment_status == "paid",
                      CoinPurchase.paid_at >= MarketingAttribution.registered_at).correlate(MarketingAttribution).scalar_subquery())
    qualified = (select(func.count()).where(Referral.id == MarketingAttribution.referral_id,
                                           Referral.status.in_(["qualified", "rewarded"]))
                 .correlate(MarketingAttribution).scalar_subquery())
    attributions = _period(select(attr_key, func.count(), func.sum(paid), func.sum(revenue), func.sum(qualified))
                           .where(MarketingAttribution.campaign_id == campaign.id).group_by(attr_key),
                           MarketingAttribution.registered_at, date_from, date_to)
    names = {}
    if group_by == "batch":
        names = {b.id: b.name for b in db.scalars(select(MarketingCampaignBatch).where(
            MarketingCampaignBatch.campaign_id == campaign.id)).all()}
    rows: dict = {}

    def row(key):
        label = names.get(key, "No batch") if group_by == "batch" else (key or "(not set)")
        return rows.setdefault(key, {"key": str(key) if key is not None else None, "label": label, "link_clicks": 0,
                                     "unique_clicks_estimated": 0, "first_opens": 0, "registrations": 0,
                                     "paying_users": 0, "gross_purchase_revenue": Decimal(0), "qualified_referrals": 0})

    for key, c, u, o in db.execute(events).all():
        row(key).update(link_clicks=c, unique_clicks_estimated=u, first_opens=o)
    for key, r, p, rev, q in db.execute(attributions).all():
        row(key).update(registrations=r, paying_users=int(p or 0), gross_purchase_revenue=Decimal(rev or 0),
                        qualified_referrals=int(q or 0))
    return sorted(rows.values(), key=lambda item: (-item["registrations"], -item["link_clicks"]))


def _click_breakdown(db: Session, campaign: MarketingCampaign, group_by: str, date_from, date_to) -> list[dict]:
    keys = ([ReferralEvent.city, ReferralEvent.region, ReferralEvent.country] if group_by == "city"
            else [getattr(ReferralEvent, CLICK_GROUPS[group_by])])
    query = _period(select(*keys, func.count(), func.count(distinct(ReferralEvent.visitor_hash)))
                    .where(ReferralEvent.campaign_id == campaign.id, ReferralEvent.event_type == "link_opened")
                    .group_by(*keys), ReferralEvent.created_at, date_from, date_to)
    rows = []
    for *values, clicks, unique in db.execute(query).all():
        if group_by == "city":
            city, region, country = values
            key = None if city is None else "|".join(v or "" for v in values)
            label = ", ".join(v for v in (city, region, country) if v) if city else "(unknown)"
        else:
            key = values[0]
            label = key or "(unknown)"
        rows.append({"key": key, "label": label, "link_clicks": clicks, "unique_clicks_estimated": unique,
                     "first_opens": 0, "registrations": 0, "paying_users": 0,
                     "gross_purchase_revenue": Decimal(0), "qualified_referrals": 0})
    rows.sort(key=lambda item: (item["key"] is None, -item["link_clicks"], item["label"]))
    return rows[:200]


def list_events(db: Session, campaign_id: UUID, *, page: int, limit: int, event_type: str | None) -> dict:
    query = select(ReferralEvent).where(ReferralEvent.campaign_id == campaign_id)
    if event_type:
        query = query.where(ReferralEvent.event_type == event_type)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(query.order_by(ReferralEvent.created_at.desc(), ReferralEvent.id.desc())
                      .offset((page - 1) * limit).limit(limit)).all()
    return {"items": [{
        "id": e.id, "event_type": e.event_type, "referral_code": e.referral_code, "referral_id": e.referral_id,
        "user_id": e.user_id, "batch_id": e.batch_id, "utm_source": e.utm_source, "utm_medium": e.utm_medium,
        "utm_campaign": e.utm_campaign, "utm_content": e.utm_content, "click_source": e.click_source,
        "referrer_host": e.referrer_host, "device": e.device, "country": e.country, "region": e.region,
        "city": e.city, "created_at": e.created_at,
    } for e in rows], "total": total, "page": page, "limit": limit}


EXPORT_COLUMNS = (
    "user_id", "registered_at", "first_open_at", "source", "outcome", "batch", "utm_source", "utm_medium",
    "utm_campaign", "utm_content", "referral_id", "referral_status", "flagged", "referrer_coins", "friend_coins",
    "paid_purchases", "gross_purchase_revenue",
)
EXPORT_MAX_ROWS = 50000


def export_csv(db: Session, campaign: MarketingCampaign, *, date_from, date_to) -> str:
    from app.services.admin_app_user_service import _csv_safe

    batches = {b.id: b.name for b in db.scalars(select(MarketingCampaignBatch).where(
        MarketingCampaignBatch.campaign_id == campaign.id)).all()}
    paid = (select(func.count()).where(CoinPurchase.user_id == MarketingAttribution.user_id,
                                       CoinPurchase.payment_status == "paid",
                                       CoinPurchase.paid_at >= MarketingAttribution.registered_at)
            .correlate(MarketingAttribution).scalar_subquery())
    revenue = (select(func.coalesce(func.sum(CoinPurchase.amount), 0))
               .where(CoinPurchase.user_id == MarketingAttribution.user_id, CoinPurchase.payment_status == "paid",
                      CoinPurchase.paid_at >= MarketingAttribution.registered_at)
               .correlate(MarketingAttribution).scalar_subquery())

    def coins(role):
        return (select(func.coalesce(func.sum(ReferralReward.coins), 0))
                .where(ReferralReward.referral_id == MarketingAttribution.referral_id, ReferralReward.reward_type == role,
                       ReferralReward.status == "credited").correlate(MarketingAttribution).scalar_subquery())

    query = _period(
        select(MarketingAttribution, Referral.status, Referral.flagged, coins("referrer"), coins("referred"), paid, revenue)
        .outerjoin(Referral, Referral.id == MarketingAttribution.referral_id)
        .where(MarketingAttribution.campaign_id == campaign.id),
        MarketingAttribution.registered_at, date_from, date_to,
    ).order_by(MarketingAttribution.registered_at).limit(EXPORT_MAX_ROWS)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for a, status, flagged, rc, fc, purchases, rev in db.execute(query).all():
        writer.writerow([_csv_safe(v) for v in (
            a.user_id, a.registered_at.isoformat(), a.first_open_at.isoformat() if a.first_open_at else "",
            a.source, a.outcome, batches.get(a.batch_id, ""), a.utm_source or "", a.utm_medium or "",
            a.utm_campaign or "", a.utm_content or "", a.referral_id or "", status or "",
            "" if flagged is None else flagged, rc, fc, purchases, rev,
        )])
    return out.getvalue()

