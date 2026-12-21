"""Read and record the authoritative host earnings ledger.

Each billed minute records the host's share in coins (legacy) and in paise
(exact rupees). It becomes withdrawable at ``available_at``, after the
HOST_EARNINGS_HOLD_DAYS hold. Payouts that are pending, processing or paid
hold the balance; failed, rejected, cancelled and reversed ones return it.
"""
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.host_earning import HostEarning
from app.models.host_payout import HostPayout
from app.services.pricing_service import coins_to_paise, paise_to_rupees


def record_interval_earning(
    db: Session,
    host_id: uuid.UUID,
    call_id: uuid.UUID,
    interval: int,
    coins: int,
    *,
    amount_paise: int | None = None,
    earned_at: datetime | None = None,
    config: Settings = settings,
) -> HostEarning:
    if isinstance(coins, bool) or not isinstance(coins, int) or coins < 0:
        raise ValueError("Host earnings must be a nonnegative integer")
    if amount_paise is None:
        amount_paise = coins_to_paise(coins, config)
    if isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise < 0:
        raise ValueError("Host earnings amount must be a nonnegative integer of paise")
    earned_at = earned_at or datetime.now(timezone.utc)
    earning = HostEarning(
        host_id=host_id,
        call_id=call_id,
        billing_interval=interval,
        coins_earned=coins,
        amount_paise=amount_paise,
        available_at=earned_at + timedelta(days=config.HOST_EARNINGS_HOLD_DAYS),
        status="pending",
    )
    db.add(earning)
    db.flush()
    return earning


def earnings_balance(
    db: Session, host_id: uuid.UUID, *, now: datetime | None = None
) -> dict[str, int]:
    """All amounts in paise. ``available`` is what the host can withdraw now."""

    now = now or datetime.now(timezone.utc)
    counted = HostEarning.status != "reversed"
    matured = HostEarning.available_at <= now
    earned, matured_total, coins_total, coins_on_hold = db.execute(
        select(
            func.coalesce(func.sum(HostEarning.amount_paise), 0),
            func.coalesce(func.sum(case((matured, HostEarning.amount_paise), else_=0)), 0),
            func.coalesce(func.sum(HostEarning.coins_earned), 0),
            func.coalesce(func.sum(case((matured, 0), else_=HostEarning.coins_earned)), 0),
        ).where(HostEarning.host_id == host_id, counted)
    ).one()
    rows = db.execute(
        select(HostPayout.status, func.coalesce(func.sum(HostPayout.amount_paise), 0))
        .where(HostPayout.host_id == host_id, HostPayout.status.in_(("PENDING_APPROVAL", "PROCESSING", "PAID")))
        .group_by(HostPayout.status)
    ).all()
    by_status = {status: int(total) for status, total in rows}
    paid = by_status.get("PAID", 0)
    in_payout = by_status.get("PENDING_APPROVAL", 0) + by_status.get("PROCESSING", 0)
    earned, matured_total = int(earned), int(matured_total)
    return {
        "total_earned_paise": earned,
        "on_hold_paise": earned - matured_total,
        "available_paise": max(0, matured_total - paid - in_payout),
        "in_payout_paise": in_payout,
        "withdrawn_paise": paid,
        "total_earned_coins": int(coins_total),
        "on_hold_coins": int(coins_on_hold),
    }


def summarize_host_earnings(
    db: Session, host_id: uuid.UUID, *, now: datetime | None = None, config: Settings = settings
) -> dict[str, Any]:
    balance = earnings_balance(db, host_id, now=now)
    return {
        # Legacy coin fields, kept for older app versions.
        "total_earned_coins": balance["total_earned_coins"],
        "available_coins": balance["available_paise"] // config.COIN_VALUE_PAISE,
        "pending_coins": balance["on_hold_coins"],
        # Rupee amounts.
        "currency": "INR",
        "total_earned_paise": balance["total_earned_paise"],
        "on_hold_paise": balance["on_hold_paise"],
        "available_paise": balance["available_paise"],
        "in_payout_paise": balance["in_payout_paise"],
        "withdrawn_paise": balance["withdrawn_paise"],
        "total_earned_inr": paise_to_rupees(balance["total_earned_paise"]),
        "on_hold_inr": paise_to_rupees(balance["on_hold_paise"]),
        "available_inr": paise_to_rupees(balance["available_paise"]),
        "in_payout_inr": paise_to_rupees(balance["in_payout_paise"]),
        "withdrawn_inr": paise_to_rupees(balance["withdrawn_paise"]),
        "earnings_hold_days": config.HOST_EARNINGS_HOLD_DAYS,
        "payout_minimum_inr": paise_to_rupees(config.PAYOUT_MIN_AMOUNT_INR * 100),
    }
