"""Integer coin billing calculations and atomic per-call interval posting."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.host_earning import HostEarning
from app.models.outbox_event import OutboxEvent
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.host_earnings_service import record_interval_earning
from app.services.wallet_service import expire_promo_coins_locked, get_wallet_for_update, record_locked_wallet_change
from app.services.call_termination_service import enqueue_call_cleanup
from app.services.call_reconnect_service import expire_reconnect_grace
from app.services.referral_service import reward_qualified_call
from app.services.pricing_service import host_share, paise_to_rupees


def calculate_call_charge(coins_per_minute: int) -> dict[str, int]:
    if isinstance(coins_per_minute, bool) or not isinstance(coins_per_minute, int) or coins_per_minute <= 0:
        raise ValueError("coins_per_minute must be positive")
    split = host_share(coins_per_minute)
    return {
        "caller_charge": coins_per_minute,
        "host_earnings": split["host_coins"],
        "platform_revenue": split["platform_coins"],
    }


def scheduled_interval_at(connected_at: datetime, interval: int) -> datetime:
    if connected_at.tzinfo is None or connected_at.utcoffset() is None:
        raise ValueError("connected_at must be timezone-aware")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 0:
        raise ValueError("billing interval must be a nonnegative integer")
    return connected_at + timedelta(seconds=60 * interval)


def eligible_intervals(connected_at: datetime, until: datetime) -> int:
    """Count starts due at or before `until`; zero before connection time."""
    if connected_at.tzinfo is None or connected_at.utcoffset() is None or until.tzinfo is None or until.utcoffset() is None:
        raise ValueError("billing timestamps must be timezone-aware")
    elapsed = (until - connected_at).total_seconds()
    return 0 if elapsed < 0 else int(elapsed // 60) + 1


def request_termination(db: Session, call_id: uuid.UUID, reason: str, now: datetime | None = None) -> bool:
    """Persist a durable termination intent without doing network I/O."""
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if call is None or call.status not in {"accepted", "ended"}:
        return False
    if call.termination_requested_at is not None:
        return False
    call.termination_requested_at = now or datetime.now(timezone.utc)
    call.termination_reason = reason
    enqueue_call_cleanup(db, call)
    for target_type, target_id in (("host", str(call.host_id)), ("caller", str(call.caller_id))):
        db.add(OutboxEvent(
            event_type="call.insufficient_balance",
            aggregate_id=call.id,
            payload={"target_type": target_type, "target_id": target_id, "host_id": str(call.host_id), "call_id": str(call.id), "message": "Your coin balance is insufficient to continue this call."},
        ))
    return True


def process_next_billing_interval(db: Session, call_id: uuid.UUID, now: datetime | None = None) -> str:
    """Atomically charge the next due interval or durably request termination."""
    trusted_now = now or datetime.now(timezone.utc)
    if trusted_now.tzinfo is None or trusted_now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    try:
        call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
        if call is None:
            db.rollback()
            return "not_billable"
        if expire_reconnect_grace(db, call, trusted_now):
            db.commit()
            return "termination_pending"
        if call.termination_requested_at is not None and call.termination_completed_at is None:
            db.rollback()
            return "termination_pending"
        if call.connected_at is None:
            db.rollback()
            return "not_billable"
        if call.status not in {"accepted", "ended"}:
            db.rollback()
            return "not_billable"

        upper_bound = call.ended_at if call.status == "ended" else trusted_now
        if upper_bound is None:
            db.rollback()
            return "not_billable"
        last_interval = db.scalar(select(func.max(HostEarning.billing_interval)).where(HostEarning.call_id == call.id))
        interval = 0 if last_interval is None else last_interval + 1
        scheduled_at = scheduled_interval_at(call.connected_at, interval)
        if scheduled_at > upper_bound:
            if call.status == "ended" and call.billing_reconciled_at is None:
                call.billing_reconciled_at = trusted_now
                db.flush()
                reward_qualified_call(db, call.id)
                db.commit()
            else:
                db.rollback()
            return "not_due"

        idempotency_key = f"call:{call.id}:billing_interval:{interval}"
        existing_tx = db.scalar(select(WalletTransaction).where(WalletTransaction.idempotency_key == idempotency_key))
        existing_earning = db.scalar(select(HostEarning.id).where(HostEarning.call_id == call.id, HostEarning.billing_interval == interval))
        if existing_tx is not None or existing_earning is not None:
            if existing_tx is not None and existing_earning is not None:
                db.rollback()
                return "already_billed"
            raise RuntimeError("Partial billing ledger state violates atomic billing invariant")

        charge = calculate_call_charge(call.coins_per_minute)
        wallet = db.scalar(select(Wallet).where(Wallet.user_id == call.caller_id).with_for_update())
        if wallet is not None:
            expire_promo_coins_locked(db, wallet, trusted_now)
        if wallet is None or wallet.balance_coins < charge["caller_charge"]:
            call.termination_requested_at = trusted_now
            call.termination_reason = "insufficient_balance"
            enqueue_call_cleanup(db, call)
            for target_type, target_id in (("host", str(call.host_id)), ("caller", str(call.caller_id))):
                db.add(OutboxEvent(event_type="call.insufficient_balance", aggregate_id=call.id,
                    payload={"target_type": target_type, "target_id": target_id, "host_id": str(call.host_id), "call_id": str(call.id), "message": "Your coin balance is insufficient to continue this call."}))
            db.commit()
            return "insufficient_balance"

        record_locked_wallet_change(
            db, wallet, charge["caller_charge"], "debit", idempotency_key,
            call_id=call.id, description=f"TalkBee {call.call_type} call",
        )
        host_paise = host_share(call.coins_per_minute)["host_paise"]
        record_interval_earning(
            db, call.host_id, call.id, interval, charge["host_earnings"],
            amount_paise=host_paise, earned_at=trusted_now,
        )
        call.coins_charged += charge["caller_charge"]
        call.host_earnings_coins += charge["host_earnings"]
        call.platform_revenue_coins += charge["platform_revenue"]
        call.host_earnings = Decimal(call.host_earnings or 0) + paise_to_rupees(host_paise)
        call.last_billed_at = scheduled_at
        db.commit()
        return "billed"
    except Exception:
        db.rollback()
        raise
