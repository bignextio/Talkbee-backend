"""Server-owned referral attribution and atomic wallet rewards.

Callers own the transaction: commit on success and rollback on failure.
Never expose qualification or coin amounts as client-controlled API inputs.

Program rules (reward amounts, qualification, limits, campaign window) live in
the ``referral_settings`` row and are edited by admins; ``.env`` values only
seed that row when the migration first runs.
"""
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy import Integer, case, cast, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.account_status import (
    is_account_deleted,
    is_account_pending_deletion,
)
from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException
from app.models.call import Call
from app.models.outbox_event import OutboxEvent
from app.models.referral import (
    CLICK_FIELDS,
    REFERRAL_EVENT_TYPES,
    Referral,
    ReferralCode,
    ReferralEvent,
    ReferralReward,
    ReferralSettings,
)
from app.models.user import User
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.registration_bonus_service import identity_hash
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change

logger = logging.getLogger(__name__)

QUALIFICATION_EVENTS = ("paid_call_purchased_coins", "paid_call", "first_purchase")
ATTRIBUTION_SOURCES = ("install_referrer", "link", "manual", "signup", "legacy_utm")
USER_CODE_RE = re.compile(r"^[A-Z0-9]{10}$")
CAMPAIGN_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,39}$")
SHARE_CHANNELS = ("whatsapp", "copy", "system_share", "other")
IP_HASH_RETENTION_DAYS = 30
SWEEP_BATCH = 100


# --------------------------------------------------
# Settings
# --------------------------------------------------

def _seed_values() -> dict:
    return {
        "id": 1,
        "referrer_reward_coins": settings.REFERRAL_REFERRER_COINS,
        "referred_user_reward_coins": settings.REFERRAL_REFERRED_COINS,
        "max_referrals_per_user": 50,
        "qualification_event": "paid_call_purchased_coins",
        "min_call_seconds": settings.REFERRAL_MIN_CALL_SECONDS,
        "claim_window_hours": settings.REFERRAL_CLAIM_WINDOW_HOURS,
    }


def get_program_settings(db: Session, *, for_update: bool = False) -> ReferralSettings:
    """Return the singleton settings row, recreating it from .env if missing."""
    query = select(ReferralSettings).where(ReferralSettings.id == 1)
    if for_update:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:
        db.execute(pg_insert(ReferralSettings).values(**_seed_values()).on_conflict_do_nothing(index_elements=["id"]))
        row = db.scalar(query)
    return row


def program_open(cfg: ReferralSettings, now: datetime) -> bool:
    """New attributions are accepted only while the program is on and in its window."""
    if not cfg.enabled:
        return False
    if cfg.campaign_start_at is not None and now < cfg.campaign_start_at:
        return False
    if cfg.campaign_end_at is not None and now >= cfg.campaign_end_at:
        return False
    return True


def claim_window_hours(db: Session) -> int:
    """Claim window for accounts created now; changes apply to new signups."""
    try:
        hours = db.execute(
            select(ReferralSettings.claim_window_hours).where(ReferralSettings.id == 1)
        ).scalar_one_or_none()
        if isinstance(hours, int) and not isinstance(hours, bool) and hours > 0:
            return hours
    except Exception:  # never block registration on referral settings
        logger.warning("Referral settings unavailable; using configured claim window")
    return settings.REFERRAL_CLAIM_WINDOW_HOURS


@dataclass(frozen=True)
class ReferralRules:
    """What a referral earns and how it qualifies.

    Organic referrals read the live global settings, as they always have.
    Campaign referrals read the snapshot taken when they were accepted, so
    editing a campaign (or the global settings) never changes them.
    """
    referrer_coins: int
    referred_coins: int
    qualification_event: str
    min_call_seconds: int
    qualification_window_days: int
    min_purchase_coins: int | None = None
    min_purchased_coins_spent: int | None = None
    campaign_id: UUID | None = None


def rules_for(referral: Referral, cfg: ReferralSettings) -> ReferralRules:
    snap = referral.rules_snapshot
    if not snap:
        return ReferralRules(
            referrer_coins=cfg.referrer_reward_coins,
            referred_coins=cfg.referred_user_reward_coins,
            qualification_event=cfg.qualification_event,
            min_call_seconds=cfg.min_call_seconds,
            qualification_window_days=cfg.qualification_window_days,
        )
    return ReferralRules(
        referrer_coins=int(snap["referrer_coins"]),
        referred_coins=int(snap["friend_coins"]),
        qualification_event=snap["qualification_event"],
        min_call_seconds=int(snap["min_call_seconds"]),
        qualification_window_days=int(snap["qualification_window_days"]),
        min_purchase_coins=snap.get("min_purchase_coins"),
        min_purchased_coins_spent=snap.get("min_purchased_coins_spent"),
        campaign_id=referral.campaign_id,
    )


def public_code(referral: Referral) -> str | None:
    """The code the referred user came with: a user's or a campaign's."""
    if referral.referral_code:
        return referral.referral_code
    return (referral.rules_snapshot or {}).get("code")


# --------------------------------------------------
# Codes and links
# --------------------------------------------------

def get_user_code(db: Session, user_id: UUID) -> ReferralCode:
    # Atomic upsert function also repairs a missing code without races.
    code = db.scalar(select(ReferralCode).where(ReferralCode.user_id == user_id))
    if code is None:
        db.execute(text("SELECT fn_ensure_referral_code(:owner_id)"), {"owner_id": user_id})
        code = db.scalar(select(ReferralCode).where(ReferralCode.user_id == user_id))
    return code


def referral_link(code: str) -> str:
    """Share link. A base ending in "/" is a path prefix (…/go/ref/CODE)."""
    base = settings.REFERRAL_LINK_BASE_URL
    if base.endswith("/"):
        return base + code
    separator = "&" if "?" in base else "?"
    return base + separator + urlencode({"referral_code": code})


def active_code(db: Session, code: str) -> ReferralCode | None:
    return db.scalar(select(ReferralCode).join(User, User.id == ReferralCode.user_id).where(
        ReferralCode.referral_code == code,
        ReferralCode.is_active.is_(True),
        User.is_active.is_(True),
        User.is_deletion_requested.is_(False),
        User.deleted_at.is_(None),
    ))


def hash_ip(ip: str | None) -> str | None:
    """Keyed hash so raw addresses are never stored; purged after 30 days."""
    if not ip:
        return None
    from app.core.security import JWT_SECRET_KEY

    return hmac.new(JWT_SECRET_KEY.encode(), f"referral-ip:{ip}".encode(), hashlib.sha256).hexdigest()


# --------------------------------------------------
# Events and notifications
# --------------------------------------------------

def record_event(
    db: Session,
    event_type: str,
    *,
    code: str | None = None,
    referral_id: UUID | None = None,
    user_id: UUID | None = None,
    channel: str | None = None,
    at: datetime | None = None,
    campaign_id: UUID | None = None,
    batch_id: UUID | None = None,
    utm: dict | None = None,
    visitor_hash: str | None = None,
    click: dict | None = None,
) -> None:
    if event_type not in REFERRAL_EVENT_TYPES:
        raise ValueError(f"Unknown referral event {event_type}")
    values = {
        "event_type": event_type, "referral_code": code, "referral_id": referral_id,
        "user_id": user_id, "channel": channel,
    }
    if campaign_id is not None:
        values["campaign_id"] = campaign_id
    if batch_id is not None:
        values["batch_id"] = batch_id
    if visitor_hash is not None:
        values["visitor_hash"] = visitor_hash
    for key, value in (utm or {}).items():
        if key in ("utm_source", "utm_medium", "utm_campaign", "utm_content") and value:
            values[key] = value
    for key, value in (click or {}).items():
        if key in CLICK_FIELDS and value:
            values[key] = value
    if at is not None:
        values["created_at"] = at
    if event_type == "link_created":
        # One "link created" per user, however often the screen is opened.
        db.execute(pg_insert(ReferralEvent).values(**values).on_conflict_do_nothing(
            index_elements=["user_id"], index_where=text("event_type = 'link_created'"),
        ))
        return
    db.add(ReferralEvent(**values))


def _referral_event(db: Session, event_type: str, referral: Referral, user_id: UUID | None, at: datetime) -> None:
    record_event(db, event_type, code=public_code(referral), referral_id=referral.id, user_id=user_id, at=at,
                 campaign_id=referral.campaign_id, batch_id=referral.campaign_batch_id)


def _notify(db: Session, kind: str, referral: Referral, user_id: UUID, **extra) -> None:
    """Localized in-app notification through the existing outbox/WebSocket path."""
    db.add(OutboxEvent(
        event_type=f"referral.{kind}",
        aggregate_id=referral.id,
        payload={
            "target_type": "user",
            "target_id": str(user_id),
            "referral_id": str(referral.id),
            **extra,
        },
    ))


# --------------------------------------------------
# Attribution
# --------------------------------------------------

def _referrer_eligible(db: Session, cfg: ReferralSettings, owner: User, now: datetime) -> bool:
    if cfg.minimum_account_age_days and (
        owner.created_at is None
        or owner.created_at > now - timedelta(days=cfg.minimum_account_age_days)
    ):
        return False
    if cfg.max_referrals_per_user is not None:
        used = db.scalar(select(func.count()).select_from(Referral).where(
            Referral.referrer_user_id == owner.id,
            Referral.status.notin_(["rejected", "expired"]),
        )) or 0
        if used >= cfg.max_referrals_per_user:
            return False
    return True


def _fraud_flags(db: Session, cfg: ReferralSettings, referrer_id: UUID, ip_hash: str | None, now: datetime) -> list[str]:
    """Signals that hold the reward for admin review. They never block signup."""
    since = now - timedelta(days=1)
    flags = []
    if ip_hash is not None:
        same_ip = db.scalar(select(func.count()).select_from(Referral).where(
            Referral.ip_hash == ip_hash, Referral.created_at >= since,
        )) or 0
        if same_ip >= cfg.max_attributions_per_ip_per_day:
            flags.append("ip_velocity")
    recent = db.scalar(select(func.count()).select_from(Referral).where(
        Referral.referrer_user_id == referrer_id, Referral.created_at >= since,
    )) or 0
    if recent >= cfg.max_referrals_per_referrer_per_day:
        flags.append("referrer_velocity")
    return flags


def claim_referral(
    db: Session,
    user_id: UUID,
    code: str,
    *,
    source: str = "manual",
    campaign: str | None = None,
    ip: str | None = None,
    utm: dict | None = None,
    install_id: str | None = None,
) -> Referral:
    """Attribute a new account to the owner of ``code``. Never credits coins.

    A campaign code is handled by the campaign's own rules instead.
    """
    if source not in ATTRIBUTION_SOURCES:
        raise ValueError(f"Unknown attribution source {source}")
    from app.services import marketing_campaign_service

    campaign_code = marketing_campaign_service.find_code(db, code)
    if campaign_code is not None:
        return marketing_campaign_service.claim_campaign_referral(
            db, user_id, campaign_code, source=source, ip=ip, utm=utm, install_id=install_id,
        )
    cfg = get_program_settings(db)
    now = datetime.now(timezone.utc)
    if not program_open(cfg, now):
        raise LocalizedHTTPException(403, "referral.program_unavailable")

    # Identify the code owner before acquiring participant locks.
    owner_id = db.scalar(select(ReferralCode.user_id).where(ReferralCode.referral_code == code))
    participant_ids = {user_id}
    if owner_id is not None:
        participant_ids.add(owner_id)

    # Lock both participants in deterministic order.
    # Account deletion uses the same user row locks.
    locked_users = {}
    for participant_id in sorted(participant_ids, key=str):
        participant = db.scalar(
            select(User).where(User.id == participant_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if participant is not None:
            locked_users[participant_id] = participant

    user = locked_users.get(user_id)
    if user is None or not user.is_active or is_account_pending_deletion(user) or is_account_deleted(user):
        raise LocalizedHTTPException(403, "referral.claim_active_account_required")

    if db.scalar(select(Referral.id).where(Referral.referred_user_id == user_id)):
        raise LocalizedHTTPException(409, "referral.claim_already_claimed")

    if user.referral_claim_expires_at is None or now >= user.referral_claim_expires_at:
        raise LocalizedHTTPException(403, "referral.claim_window_expired")

    # Recheck code eligibility after acquiring user locks.
    owner = active_code(db, code)
    if owner is None or owner.user_id != owner_id or owner.user_id not in locked_users:
        raise LocalizedHTTPException(404, "referral.claim_invalid_code")
    if owner.user_id == user_id:
        raise LocalizedHTTPException(422, "referral.claim_self_referral")
    # Limits share the generic message so the rules are not revealed.
    if not _referrer_eligible(db, cfg, locked_users[owner.user_id], now):
        raise LocalizedHTTPException(404, "referral.claim_invalid_code")

    # A Google account is referred once, even if it re-registers later.
    referred_identity = identity_hash(getattr(user, "google_id", None))
    if referred_identity is not None and db.scalar(
        select(Referral.id).where(Referral.referred_identity_hash == referred_identity)
    ):
        raise LocalizedHTTPException(409, "referral.claim_already_claimed")

    # Prevent retroactive referral attribution.
    completed_paid_call = db.scalar(select(Call.id).where(
        Call.caller_id == user_id, Call.status == "ended", Call.coins_charged > 0,
    ).limit(1))
    if completed_paid_call is not None:
        raise LocalizedHTTPException(403, "referral.claim_after_paid_call")

    ip_digest = hash_ip(ip)
    flags = _fraud_flags(db, cfg, owner.user_id, ip_digest, now)
    referral = Referral(
        referrer_user_id=owner.user_id,
        referred_user_id=user_id,
        referral_code=code,
        status="registered",
        created_at=now,
        attribution_source=source,
        attribution_campaign=campaign,
        ip_hash=ip_digest,
        referred_identity_hash=referred_identity,
        flagged=bool(flags),
        flag_reasons=flags,
    )
    db.add(referral)
    user.referral_claim_expires_at = None
    db.flush()
    if source == "install_referrer":
        record_event(db, "install_attributed", code=code, referral_id=referral.id, user_id=user_id, at=now)
    record_event(db, "registration_completed", code=code, referral_id=referral.id, user_id=user_id, at=now)
    if flags:
        logger.info("Referral %s held for review", referral.id)
    db.flush()
    return referral


def attribute_signup(
    db: Session,
    user_id: UUID,
    code: str | None,
    *,
    source: str,
    campaign: str | None = None,
    ip: str | None = None,
    utm: dict | None = None,
    install_id: str | None = None,
) -> str:
    """Lenient attribution for sign-in. Never fails the login.

    Returns "attributed", "rejected" or "skipped". A rejected code leaves an
    analytics event but no referral, and the reason is not shown to the user.
    """
    if not code:
        return "skipped"
    normalized = code.strip().upper()
    valid_format = normalized.isascii() and bool(USER_CODE_RE.fullmatch(normalized) or CAMPAIGN_CODE_RE.fullmatch(normalized))
    try:
        with db.begin_nested():
            if not valid_format:
                raise LocalizedHTTPException(404, "referral.claim_invalid_code")
            claim_referral(db, user_id, normalized, source=source, campaign=campaign, ip=ip,
                           utm=utm, install_id=install_id)
        return "attributed"
    except LocalizedHTTPException as refusal:
        with db.begin_nested():
            record_event(db, "rejected", code=normalized if valid_format else None, user_id=user_id)
        if valid_format:
            # A campaign still counts the registration it brought, reward or not.
            from app.services import marketing_campaign_service

            marketing_campaign_service.record_unrewarded_attribution(
                db, user_id, normalized, source=source, utm=utm, install_id=install_id,
                outcome=getattr(refusal, "outcome", "not_eligible"),
            )
        return "rejected"


# --------------------------------------------------
# Qualification and rewards
# --------------------------------------------------

def _credit_referral(db: Session, referral: Referral, rules: ReferralRules, now: datetime) -> None:
    """Credit each eligible recipient once. Caller holds the referral row lock.

    Wallet rows are locked in a deterministic order; idempotency keys and the
    unique (referral, role) constraint stop any second credit. A campaign
    without a referrer reward (or a beneficiary) credits only the friend.
    """
    payouts = [
        (role, user_id, coins)
        for role, user_id, coins in (
            ("referrer", referral.referrer_user_id, rules.referrer_coins),
            ("referred", referral.referred_user_id, rules.referred_coins),
        )
        if user_id is not None and coins > 0
    ]
    participants = sorted({user_id for _, user_id, _ in payouts}, key=str)
    description = "TalkBee referral bonus ({role})" if referral.campaign_id is None else "EmoTalker campaign reward ({role})"
    with db.begin_nested():
        for user_id in participants:
            get_or_create_wallet(db, user_id)
        wallets = {wallet.user_id: wallet for wallet in db.scalars(
            select(Wallet).where(Wallet.user_id.in_(participants)).order_by(Wallet.user_id).with_for_update()
        ).all()} if participants else {}
        referral.status = "qualified"
        referral.qualified_at = referral.qualified_at or now
        for role, user_id, coins in payouts:
            transaction = record_locked_wallet_change(
                db, wallets[user_id], coins, "credit", f"referral:{referral.id}:{role}",
                description=description.format(role=role),
            )
            db.add(ReferralReward(referral_id=referral.id, user_id=user_id, coins=coins,
                                  reward_type=role, status="credited", wallet_transaction_id=transaction.id))
            _referral_event(db, "reward_credited", referral, user_id, now)
            _notify(db, "reward_credited", referral, user_id, role=role, coins=coins)
        referral.status = "rewarded"
        referral.rewarded_at = now
        db.flush()


def _qualify(db: Session, referral: Referral, rules: ReferralRules, now: datetime) -> bool:
    """Mark a locked referral qualified; credit unless it is held for review."""
    _referral_event(db, "qualified", referral, referral.referred_user_id, now)
    if referral.flagged:
        referral.status = "qualified"
        referral.qualified_at = referral.qualified_at or now
        db.flush()
        return False
    _credit_referral(db, referral, rules, now)
    return True


def _participants_active(db: Session, referral: Referral) -> bool:
    ids = [user_id for user_id in (referral.referrer_user_id, referral.referred_user_id) if user_id is not None]
    return db.scalar(select(func.count()).select_from(User).where(
        User.id.in_(ids), User.is_active.is_(True), User.deleted_at.is_(None),
    )) == len(ids)


def _within_window(referral: Referral, rules: ReferralRules, at: datetime) -> bool:
    return referral.created_at <= at <= referral.created_at + timedelta(days=rules.qualification_window_days)


def reward_qualified_call(db: Session, call_id: UUID) -> bool:
    """Qualify a referral from a trusted, billing-reconciled ended call.

    Invoked by billing reconciliation, never by an end-user reward endpoint.
    Each referral is judged by its own rules (see :class:`ReferralRules`).
    Returns True only when the rewards were credited now.
    """
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if (call is None or call.status != "ended" or call.billing_reconciled_at is None
            or call.connected_at is None or call.ended_at is None or call.coins_charged <= 0):
        return False
    referral = db.scalar(select(Referral).where(
        Referral.referred_user_id == call.caller_id,
    ).with_for_update())
    if referral is None or referral.status != "registered" or call.connected_at < referral.created_at:
        return False
    rules = rules_for(referral, get_program_settings(db))
    if rules.qualification_event not in ("paid_call", "paid_call_purchased_coins"):
        return False
    if (call.ended_at - call.connected_at).total_seconds() < rules.min_call_seconds:
        return False
    if not _within_window(referral, rules, call.connected_at):
        return False
    spent = db.scalar(select(func.coalesce(func.sum(WalletTransaction.amount_coins - WalletTransaction.promo_coins), 0)).where(
        WalletTransaction.call_id == call.id, WalletTransaction.user_id == call.caller_id,
        WalletTransaction.transaction_type == "debit",
    ))
    has_debit = db.scalar(select(WalletTransaction.id).where(
        WalletTransaction.call_id == call.id, WalletTransaction.user_id == call.caller_id,
        WalletTransaction.transaction_type == "debit",
    ).limit(1))
    if has_debit is None:
        return False
    # Promotional coins (welcome bonus) alone never qualify a referral.
    if rules.qualification_event == "paid_call_purchased_coins" and (spent or 0) <= 0:
        return False
    if rules.min_purchased_coins_spent is not None and (spent or 0) < rules.min_purchased_coins_spent:
        return False
    if not _participants_active(db, referral):
        return False
    return _qualify(db, referral, rules, datetime.now(timezone.utc))


def _snapshot_event():
    return Referral.rules_snapshot["qualification_event"].astext


def qualify_first_purchases(db: Session, now: datetime | None = None) -> int:
    """Worker sweep for "first purchase" qualification.

    Covers organic referrals while the global mode is "first_purchase" and
    campaign referrals whose snapshot says so. Kept out of the payment path
    so a referral problem can never block a purchase. Each referral is
    handled in its own savepoint.
    """
    now = now or datetime.now(timezone.utc)
    cfg = get_program_settings(db)
    mode = Referral.rules_snapshot.is_not(None) & (_snapshot_event() == "first_purchase")
    if cfg.qualification_event == "first_purchase":
        mode = or_(Referral.rules_snapshot.is_(None), mode)
    purchase_at = (
        select(func.min(WalletTransaction.created_at))
        .where(
            WalletTransaction.user_id == Referral.referred_user_id,
            WalletTransaction.transaction_type == "purchase",
            WalletTransaction.created_at >= Referral.created_at,
        )
        .correlate(Referral)
        .scalar_subquery()
    )
    candidate_ids = db.scalars(
        select(Referral.id).where(Referral.status == "registered", mode, purchase_at.is_not(None))
        .order_by(Referral.created_at).limit(SWEEP_BATCH)
    ).all()
    credited = 0
    for referral_id in candidate_ids:
        try:
            with db.begin_nested():
                referral = db.scalar(select(Referral).where(Referral.id == referral_id).with_for_update(skip_locked=True))
                if referral is None or referral.status != "registered":
                    continue
                rules = rules_for(referral, cfg)
                if rules.qualification_event != "first_purchase":
                    continue
                purchase = select(func.min(WalletTransaction.created_at)).where(
                    WalletTransaction.user_id == referral.referred_user_id,
                    WalletTransaction.transaction_type == "purchase",
                    WalletTransaction.created_at >= referral.created_at,
                )
                if rules.min_purchase_coins is not None:
                    purchase = purchase.where(WalletTransaction.amount_coins >= rules.min_purchase_coins)
                first = db.scalar(purchase)
                if first is None or not _within_window(referral, rules, first) or not _participants_active(db, referral):
                    continue
                if _qualify(db, referral, rules, now):
                    credited += 1
        except Exception:
            logger.exception("Referral first-purchase qualification failed for %s", referral_id)
    return credited


def qualify_campaign_registrations(db: Session, now: datetime | None = None) -> int:
    """Worker sweep: campaign referrals that qualify on registration alone.

    Run by the worker rather than at sign-in, so crediting can never slow
    down or fail a login. Flagged referrals are held for review as usual.
    """
    now = now or datetime.now(timezone.utc)
    candidate_ids = db.scalars(
        select(Referral.id).where(
            Referral.status == "registered", Referral.rules_snapshot.is_not(None),
            _snapshot_event() == "registration",
        ).order_by(Referral.created_at).limit(SWEEP_BATCH)
    ).all()
    cfg = get_program_settings(db)
    credited = 0
    for referral_id in candidate_ids:
        try:
            with db.begin_nested():
                referral = db.scalar(select(Referral).where(Referral.id == referral_id).with_for_update(skip_locked=True))
                if referral is None or referral.status != "registered" or not _participants_active(db, referral):
                    continue
                if _qualify(db, referral, rules_for(referral, cfg), now):
                    credited += 1
        except Exception:
            logger.exception("Campaign registration qualification failed for %s", referral_id)
    return credited


def expire_stale_referrals(db: Session, now: datetime | None = None) -> int:
    """Registered referrals that never qualified in time become expired."""
    now = now or datetime.now(timezone.utc)
    cfg = get_program_settings(db)
    # Organic referrals use the global window; campaign ones their snapshot.
    window_days = case(
        (Referral.rules_snapshot.is_(None), cfg.qualification_window_days),
        else_=cast(Referral.rules_snapshot["qualification_window_days"].astext, Integer),
    )
    stale = db.scalars(
        select(Referral).where(
            Referral.status == "registered",
            Referral.created_at + func.make_interval(0, 0, 0, window_days) < now,
        )
        .order_by(Referral.created_at).limit(SWEEP_BATCH).with_for_update(skip_locked=True)
    ).all()
    for referral in stale:
        referral.status = "expired"
        referral.expired_at = now
        _referral_event(db, "expired", referral, referral.referred_user_id, now)
    db.flush()
    return len(stale)


def purge_ip_hashes(db: Session, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    result = db.execute(
        update(Referral)
        .where(Referral.ip_hash.is_not(None), Referral.created_at < now - timedelta(days=IP_HASH_RETENTION_DAYS))
        .values(ip_hash=None)
    )
    return result.rowcount or 0


# --------------------------------------------------
# Admin review
# --------------------------------------------------

class ReferralReviewError(Exception):
    def __init__(self, status_code: int, key: str):
        super().__init__(key)
        self.status_code = status_code
        self.key = key


def _locked(db: Session, referral_id: UUID) -> Referral:
    referral = db.scalar(select(Referral).where(Referral.id == referral_id).with_for_update())
    if referral is None:
        raise ReferralReviewError(404, "admin_referral.not_found")
    return referral


def approve_referral(db: Session, referral_id: UUID, admin_id: UUID) -> Referral:
    """Release a qualified referral held for review. Credits exactly once."""
    referral = _locked(db, referral_id)
    if referral.status != "qualified":
        raise ReferralReviewError(409, "admin_referral.not_approvable")
    if not _participants_active(db, referral):
        raise ReferralReviewError(409, "admin_referral.participant_inactive")
    now = datetime.now(timezone.utc)
    referral.reviewed_by_admin_id = admin_id
    referral.reviewed_at = now
    # A campaign referral pays the amounts it was accepted with.
    _credit_referral(db, referral, rules_for(referral, get_program_settings(db)), now)
    return referral


def reject_referral(db: Session, referral_id: UUID, admin_id: UUID, reason: str) -> Referral:
    """Reject a referral that has not been rewarded. Rewarded ones stay final."""
    referral = _locked(db, referral_id)
    if referral.status not in {"pending", "registered", "qualified"}:
        raise ReferralReviewError(409, "admin_referral.not_rejectable")
    now = datetime.now(timezone.utc)
    referral.status = "rejected"
    referral.rejected_at = now
    referral.rejection_reason = reason
    referral.reviewed_by_admin_id = admin_id
    referral.reviewed_at = now
    _referral_event(db, "rejected", referral, referral.referred_user_id, now)
    db.flush()
    return referral
