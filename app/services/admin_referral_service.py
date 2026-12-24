"""Read models for Referral Management in the admin panel."""
import csv
import io
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import String, Select, and_, cast, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.models.marketing_campaign import MarketingCampaign, MarketingCampaignCode
from app.models.referral import Referral, ReferralEvent, ReferralReward
from app.models.user import User
from app.services.admin_app_user_service import _csv_safe

Referrer = aliased(User, name="referrer")
Referred = aliased(User, name="referred")

SORTABLE = {"created_at": Referral.created_at, "qualified_at": Referral.qualified_at, "rewarded_at": Referral.rewarded_at}


def _coins(role: str):
    return (
        select(func.coalesce(func.sum(ReferralReward.coins), 0))
        .where(ReferralReward.referral_id == Referral.id, ReferralReward.reward_type == role,
               ReferralReward.status == "credited")
        .correlate(Referral).scalar_subquery()
    )


def _base_query() -> Select:
    return (
        select(Referral, Referrer.name, Referrer.email, Referred.name, Referred.email,
               _coins("referrer").label("referrer_coins"), _coins("referred").label("referred_coins"),
               MarketingCampaign.name, MarketingCampaignCode.code)
        # Campaign referrals that reward only the new user have no referrer.
        .outerjoin(Referrer, Referrer.id == Referral.referrer_user_id)
        .join(Referred, Referred.id == Referral.referred_user_id)
        .outerjoin(MarketingCampaign, MarketingCampaign.id == Referral.campaign_id)
        .outerjoin(MarketingCampaignCode, MarketingCampaignCode.id == Referral.campaign_code_id)
    )


def _filtered(query: Select, *, search, status, flagged, source, date_from, date_to,
              kind=None, campaign_id=None) -> Select:
    if search:
        term = search.strip()
        like = f"%{term.replace('%', '').replace('_', '')}%"
        conditions = [
            Referral.referral_code == term.upper(), MarketingCampaignCode.code == term.upper(),
            Referrer.name.ilike(like), Referrer.email.ilike(like),
            Referred.name.ilike(like), Referred.email.ilike(like),
        ]
        try:
            conditions += [Referral.id == UUID(term), Referral.referrer_user_id == UUID(term),
                           Referral.referred_user_id == UUID(term)]
        except ValueError:
            pass
        query = query.where(or_(*conditions))
    if kind == "organic":
        query = query.where(Referral.campaign_id.is_(None))
    elif kind == "campaign":
        query = query.where(Referral.campaign_id.is_not(None))
    if campaign_id:
        query = query.where(Referral.campaign_id == campaign_id)
    if status:
        query = query.where(Referral.status == status)
    if flagged is not None:
        query = query.where(Referral.flagged.is_(flagged))
    if source:
        query = query.where(Referral.attribution_source == source)
    if date_from:
        query = query.where(Referral.created_at >= date_from)
    if date_to:
        query = query.where(Referral.created_at < date_to)
    return query


def _item(row) -> dict:
    (referral, referrer_name, referrer_email, referred_name, referred_email, referrer_coins, referred_coins,
     campaign_name, campaign_code) = row
    snapshot = referral.rules_snapshot or {}
    referrer = None
    if referral.referrer_user_id is not None:
        referrer = {"user_id": referral.referrer_user_id, "name": referrer_name, "email": referrer_email}
    return {
        "id": referral.id, "kind": "campaign" if referral.campaign_id else "organic",
        "referral_code": referral.referral_code or campaign_code, "status": referral.status,
        "referrer": referrer,
        "referred": {"user_id": referral.referred_user_id, "name": referred_name, "email": referred_email},
        "campaign_id": referral.campaign_id, "campaign_name": campaign_name,
        "campaign_batch_id": referral.campaign_batch_id,
        "snapshot_referrer_coins": snapshot.get("referrer_coins"),
        "snapshot_friend_coins": snapshot.get("friend_coins"),
        "snapshot_qualification_event": snapshot.get("qualification_event"),
        "attribution_source": referral.attribution_source, "attribution_campaign": referral.attribution_campaign,
        "flagged": referral.flagged, "flag_reasons": list(referral.flag_reasons or []),
        "created_at": referral.created_at, "qualified_at": referral.qualified_at,
        "rewarded_at": referral.rewarded_at, "rejected_at": referral.rejected_at,
        "rejection_reason": referral.rejection_reason, "expired_at": referral.expired_at,
        "referrer_coins": referrer_coins, "referred_coins": referred_coins,
    }


def list_referrals(db: Session, *, page: int, limit: int, sort_by: str, sort_order: str, **filters) -> dict:
    query = _filtered(_base_query(), **filters)
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    column = SORTABLE[sort_by]
    ordering = column.desc().nulls_last() if sort_order == "desc" else column.asc().nulls_last()
    rows = db.execute(query.order_by(ordering, Referral.id.desc()).offset((page - 1) * limit).limit(limit)).all()
    return {"items": [_item(row) for row in rows], "total": total, "page": page, "limit": limit}


def referral_detail(db: Session, referral_id: UUID) -> dict | None:
    row = db.execute(_base_query().where(Referral.id == referral_id)).first()
    if row is None:
        return None
    referral = row[0]
    rewards = db.scalars(select(ReferralReward).where(ReferralReward.referral_id == referral_id)
                         .order_by(ReferralReward.created_at)).all()
    events = db.scalars(select(ReferralEvent).where(ReferralEvent.referral_id == referral_id)
                        .order_by(ReferralEvent.created_at)).all()
    return {
        **_item(row),
        "rules_snapshot": referral.rules_snapshot,
        "rewards": [{"user_id": r.user_id, "reward_type": r.reward_type, "coins": r.coins, "status": r.status,
                     "wallet_transaction_id": r.wallet_transaction_id, "created_at": r.created_at} for r in rewards],
        "events": [{"event_type": e.event_type, "channel": e.channel, "created_at": e.created_at} for e in events],
        "reviewed_by_admin_id": referral.reviewed_by_admin_id,
        "reviewed_at": referral.reviewed_at,
    }


EXPORT_COLUMNS = (
    "id", "kind", "referral_code", "status", "referrer_user_id", "referrer_name", "referrer_email",
    "referred_user_id", "referred_name", "referred_email", "campaign_id", "campaign_name",
    "attribution_source", "attribution_campaign",
    "flagged", "flag_reasons", "created_at", "qualified_at", "rewarded_at", "rejected_at", "rejection_reason",
    "expired_at", "referrer_coins", "referred_coins",
)
EXPORT_MAX_ROWS = 50000


def export_referrals_csv(db: Session, *, sort_by: str, sort_order: str, **filters) -> str:
    query = _filtered(_base_query(), **filters)
    column = SORTABLE[sort_by]
    ordering = column.desc().nulls_last() if sort_order == "desc" else column.asc().nulls_last()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_COLUMNS)
    for row in db.execute(query.order_by(ordering, Referral.id.desc()).limit(EXPORT_MAX_ROWS)):
        item = _item(row)
        referrer = item["referrer"] or {}
        values = {
            **item, "referrer_user_id": referrer.get("user_id"), "referrer_name": referrer.get("name"),
            "referrer_email": referrer.get("email"), "referred_user_id": item["referred"]["user_id"],
            "referred_name": item["referred"]["name"], "referred_email": item["referred"]["email"],
            "flag_reasons": ";".join(item["flag_reasons"]),
        }
        writer.writerow([
            _csv_safe(values[c].isoformat() if isinstance(values[c], datetime) else values[c])
            for c in EXPORT_COLUMNS
        ])
    return buffer.getvalue()


def referral_stats(db: Session, date_from: datetime, date_to: datetime) -> dict:
    in_period = and_(ReferralEvent.created_at >= date_from, ReferralEvent.created_at < date_to)
    event_counts = dict(db.execute(
        select(ReferralEvent.event_type, func.count()).where(in_period).group_by(ReferralEvent.event_type)
    ).all())
    created = and_(Referral.created_at >= date_from, Referral.created_at < date_to)
    status_counts = dict(db.execute(
        select(Referral.status, func.count()).where(created).group_by(Referral.status)
    ).all())
    registrations = sum(status_counts.values())
    rewarded = status_counts.get("rewarded", 0)
    held = db.scalar(select(func.count()).select_from(Referral).where(
        Referral.status == "qualified", Referral.flagged.is_(True),
    )) or 0
    coins = db.scalar(select(func.coalesce(func.sum(ReferralReward.coins), 0)).where(
        ReferralReward.status == "credited", ReferralReward.created_at >= date_from,
        ReferralReward.created_at < date_to,
    )) or 0

    day = func.date_trunc("day", ReferralEvent.created_at)
    daily_rows = db.execute(
        select(cast(day, String), ReferralEvent.event_type, func.count())
        .where(in_period, ReferralEvent.event_type.in_(["link_opened", "registration_completed"]))
        .group_by(day, ReferralEvent.event_type)
    ).all()
    reward_day = func.date_trunc("day", Referral.rewarded_at)
    rewarded_rows = db.execute(
        select(cast(reward_day, String), func.count())
        .where(Referral.rewarded_at >= date_from, Referral.rewarded_at < date_to)
        .group_by(reward_day)
    ).all()
    daily: dict[date, dict] = {}
    start = date_from.date()
    for offset in range((date_to.date() - start).days + 1):
        current = start + timedelta(days=offset)
        if datetime.combine(current, datetime.min.time(), tzinfo=date_from.tzinfo) < date_to:
            daily[current] = {"date": current, "links_opened": 0, "registrations": 0, "rewarded": 0}
    for day_text, kind, count in daily_rows:
        point = daily.get(date.fromisoformat(day_text[:10]))
        if point:
            point["links_opened" if kind == "link_opened" else "registrations"] += count
    for day_text, count in rewarded_rows:
        point = daily.get(date.fromisoformat(day_text[:10]))
        if point:
            point["rewarded"] += count

    top_rows = db.execute(
        select(Referral.referrer_user_id, User.name, func.count(),
               func.count().filter(Referral.status == "rewarded"))
        .join(User, User.id == Referral.referrer_user_id)
        # Friends' referrals only: campaign beneficiaries are reported per campaign.
        .where(created, Referral.campaign_id.is_(None))
        .group_by(Referral.referrer_user_id, User.name)
        .order_by(func.count().desc()).limit(10)
    ).all()
    earned = dict(db.execute(
        select(ReferralReward.user_id, func.sum(ReferralReward.coins))
        .join(Referral, Referral.id == ReferralReward.referral_id)
        .where(ReferralReward.status == "credited", ReferralReward.reward_type == "referrer",
               Referral.campaign_id.is_(None),
               ReferralReward.user_id.in_([r[0] for r in top_rows]))
        .group_by(ReferralReward.user_id)
    ).all()) if top_rows else {}

    return {
        "date_from": date_from, "date_to": date_to,
        "funnel": {
            "links_created": event_counts.get("link_created", 0),
            "links_shared": event_counts.get("link_shared", 0),
            "links_opened": event_counts.get("link_opened", 0),
            "installs_attributed": event_counts.get("install_attributed", 0),
            "registrations": registrations,
            "qualified": status_counts.get("qualified", 0) + rewarded,
            "rewarded": rewarded,
            "rejected": status_counts.get("rejected", 0),
            "expired": status_counts.get("expired", 0),
            "held_for_review": held,
            "coins_awarded": coins,
            "registration_to_reward_rate": round(rewarded / registrations, 4) if registrations else 0.0,
        },
        "daily": list(daily.values()),
        "top_referrers": [
            {"user_id": user_id, "name": name, "referrals": total, "rewarded": ok, "coins_earned": earned.get(user_id, 0)}
            for user_id, name, total, ok in top_rows
        ],
    }
