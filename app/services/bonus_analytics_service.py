"""Registration bonus reporting from the bonus grants and coin purchases tables."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import Date, and_, case, cast, func, select, true
from sqlalchemy.orm import Session

from app.models.coin_purchase import CoinPurchase
from app.models.registration_bonus import BonusCampaign, BonusGrant

DEFAULT_DAILY_DAYS = 30
MAX_DAILY_DAYS = 366


def campaign_status(campaign: BonusCampaign, now: datetime) -> str:
    if not campaign.enabled:
        return "DISABLED"
    if campaign.ends_at is not None and now >= campaign.ends_at:
        return "ENDED"
    if campaign.starts_at is not None and now < campaign.starts_at:
        return "SCHEDULED"
    if campaign.max_recipients is not None and campaign.recipients_count >= campaign.max_recipients:
        return "EXHAUSTED"
    if campaign.max_total_coins is not None and campaign.coins_distributed + campaign.bonus_coins > campaign.max_total_coins:
        return "EXHAUSTED"
    return "ACTIVE"


def _remaining(campaign: BonusCampaign) -> tuple[int | None, int | None]:
    recipients = None if campaign.max_recipients is None else max(0, campaign.max_recipients - campaign.recipients_count)
    coins = None if campaign.max_total_coins is None else max(0, campaign.max_total_coins - campaign.coins_distributed)
    return recipients, coins


def campaign_data(campaign: BonusCampaign, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    remaining_recipients, remaining_coins = _remaining(campaign)
    return {
        "id": campaign.id,
        "bonus_type": campaign.bonus_type,
        "campaign_code": campaign.campaign_code,
        "is_default": campaign.campaign_code is None,
        "name": campaign.name,
        "enabled": campaign.enabled,
        "status": campaign_status(campaign, now),
        "bonus_coins": campaign.bonus_coins,
        "validity_days": campaign.validity_days,
        "starts_at": campaign.starts_at,
        "ends_at": campaign.ends_at,
        "max_recipients": campaign.max_recipients,
        "max_total_coins": campaign.max_total_coins,
        "min_app_version": campaign.min_app_version,
        "description": campaign.description,
        "notification_message": campaign.notification_message,
        "recipients_count": campaign.recipients_count,
        "coins_distributed": campaign.coins_distributed,
        "remaining_recipients": remaining_recipients,
        "remaining_coins": remaining_coins,
        "created_at": campaign.created_at,
        "updated_at": campaign.updated_at,
    }


def _period(date_from: datetime | None, date_to: datetime | None, campaign_id: uuid.UUID | None):
    conditions = []
    if date_from is not None:
        conditions.append(BonusGrant.created_at >= date_from)
    if date_to is not None:
        conditions.append(BonusGrant.created_at < date_to)
    if campaign_id is not None:
        conditions.append(BonusGrant.campaign_id == campaign_id)
    return and_(true(), *conditions)


def _grant_totals(db: Session, where, now: datetime) -> dict[uuid.UUID, dict]:
    """Per campaign: credited, spent, expired (swept or overdue) and outstanding coins."""
    overdue = BonusGrant.expires_at <= now
    rows = db.execute(
        select(
            BonusGrant.campaign_id,
            func.count(BonusGrant.id),
            func.count(func.distinct(BonusGrant.user_id)),
            func.coalesce(func.sum(BonusGrant.coins_granted), 0),
            func.coalesce(func.sum(BonusGrant.coins_expired + case((overdue, BonusGrant.coins_remaining), else_=0)), 0),
            func.coalesce(func.sum(case((overdue, 0), else_=BonusGrant.coins_remaining)), 0),
        ).where(where).group_by(BonusGrant.campaign_id)
    ).all()
    totals = {}
    for campaign_id, grants, users, granted, expired, outstanding in rows:
        granted, expired, outstanding = int(granted), int(expired), int(outstanding)
        totals[campaign_id] = {
            "bonuses": int(grants), "recipients": int(users), "coins_distributed": granted,
            "coins_expired": expired, "coins_outstanding": outstanding,
            "coins_spent": granted - expired - outstanding,
        }
    return totals


def _purchases(db: Session, where) -> dict[uuid.UUID, tuple[int, Decimal]]:
    """Per campaign: recipients with a paid purchase after their bonus, and that revenue."""
    rows = db.execute(
        select(
            BonusGrant.campaign_id,
            func.count(func.distinct(BonusGrant.user_id)),
            func.coalesce(func.sum(CoinPurchase.amount), 0),
        )
        .join(
            CoinPurchase,
            and_(
                CoinPurchase.user_id == BonusGrant.user_id,
                CoinPurchase.payment_status == "paid",
                CoinPurchase.paid_at >= BonusGrant.created_at,
            ),
        )
        .where(where)
        .group_by(BonusGrant.campaign_id)
    ).all()
    return {campaign_id: (int(users), Decimal(revenue)) for campaign_id, users, revenue in rows}


def _daily_window(date_from: datetime | None, date_to: datetime | None, now: datetime) -> tuple[datetime, datetime]:
    end = date_to or now
    start = date_from or end - timedelta(days=DEFAULT_DAILY_DAYS)
    return start, end


def daily_series(db: Session, *, date_from, date_to, campaign_id, now) -> list[dict]:
    start, end = _daily_window(date_from, date_to, now)
    day = cast(func.timezone("UTC", BonusGrant.created_at), Date)
    where = _period(start, end, campaign_id)
    rows = db.execute(
        select(day, func.count(BonusGrant.id), func.coalesce(func.sum(BonusGrant.coins_granted), 0))
        .where(where).group_by(day).order_by(day)
    ).all()
    return [{"date": value if isinstance(value, date) else date.fromisoformat(str(value)),
             "recipients": int(count), "coins": int(coins)} for value, count, coins in rows]


def period_too_long(date_from: datetime | None, date_to: datetime | None, now: datetime) -> bool:
    start, end = _daily_window(date_from, date_to, now)
    return end - start > timedelta(days=MAX_DAILY_DAYS) or end < start


def _campaign_stats(campaign: BonusCampaign, totals: dict, purchases: tuple[int, Decimal]) -> dict:
    remaining_recipients, remaining_coins = _remaining(campaign)
    paying, revenue = purchases
    return {
        "campaign_id": campaign.id,
        "campaign_code": campaign.campaign_code,
        "name": campaign.name,
        "is_default": campaign.campaign_code is None,
        "recipients": totals.get("recipients", 0),
        "coins_distributed": totals.get("coins_distributed", 0),
        "coins_spent": totals.get("coins_spent", 0),
        "coins_expired": totals.get("coins_expired", 0),
        "coins_outstanding": totals.get("coins_outstanding", 0),
        "paying_users": paying,
        "revenue_inr": revenue.quantize(Decimal("0.01")),
        "remaining_recipients": remaining_recipients,
        "remaining_coins": remaining_coins,
    }


def bonus_analytics(db: Session, *, date_from=None, date_to=None, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    where = _period(date_from, date_to, None)
    totals = _grant_totals(db, where, now)
    purchases = _purchases(db, where)
    campaigns = db.scalars(select(BonusCampaign)).all()
    by_campaign = [
        _campaign_stats(c, totals.get(c.id, {}), purchases.get(c.id, (0, Decimal(0))))
        for c in campaigns
    ]
    by_campaign.sort(key=lambda row: (-row["recipients"], not row["is_default"], row["campaign_code"] or ""))
    recipients = db.scalar(select(func.count(func.distinct(BonusGrant.user_id))).where(where)) or 0
    paying = db.scalar(
        select(func.count(func.distinct(BonusGrant.user_id)))
        .join(CoinPurchase, and_(
            CoinPurchase.user_id == BonusGrant.user_id,
            CoinPurchase.payment_status == "paid",
            CoinPurchase.paid_at >= BonusGrant.created_at,
        ))
        .where(where)
    ) or 0
    return {
        "date_from": date_from,
        "date_to": date_to,
        "total_bonuses": sum(t["bonuses"] for t in totals.values()),
        "total_coins_credited": sum(t["coins_distributed"] for t in totals.values()),
        "recipients": int(recipients),
        "coins_spent": sum(t["coins_spent"] for t in totals.values()),
        "coins_expired": sum(t["coins_expired"] for t in totals.values()),
        "coins_outstanding": sum(t["coins_outstanding"] for t in totals.values()),
        "paying_users": int(paying),
        "revenue_inr": sum((p[1] for p in purchases.values()), Decimal(0)).quantize(Decimal("0.01")),
        "by_campaign": by_campaign,
        "daily": daily_series(db, date_from=date_from, date_to=date_to, campaign_id=None, now=now),
    }


def campaign_bonus_analytics(db: Session, campaign: BonusCampaign, *, date_from=None, date_to=None, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    where = _period(date_from, date_to, campaign.id)
    totals = _grant_totals(db, where, now).get(campaign.id, {})
    purchases = _purchases(db, where).get(campaign.id, (0, Decimal(0)))
    return {
        "campaign": _campaign_stats(campaign, totals, purchases),
        "date_from": date_from,
        "date_to": date_to,
        "daily": daily_series(db, date_from=date_from, date_to=date_to, campaign_id=campaign.id, now=now),
    }
