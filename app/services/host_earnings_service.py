"""Read and record the authoritative host earnings ledger."""
import uuid
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.models.host_earning import HostEarning


def record_interval_earning(db: Session, host_id: uuid.UUID, call_id: uuid.UUID, interval: int, coins: int) -> HostEarning:
    if isinstance(coins, bool) or not isinstance(coins, int) or coins < 0:
        raise ValueError("Host earnings must be a nonnegative integer")
    earning = HostEarning(host_id=host_id, call_id=call_id, billing_interval=interval, coins_earned=coins, status="pending")
    db.add(earning)
    db.flush()
    return earning


def summarize_host_earnings(db: Session, host_id: uuid.UUID) -> dict[str, int]:
    rows = db.execute(
        select(HostEarning.status, func.coalesce(func.sum(HostEarning.coins_earned), 0))
        .where(HostEarning.host_id == host_id)
        .group_by(HostEarning.status)
    ).all()
    amounts = {status: int(total) for status, total in rows}
    pending = amounts.get("pending", 0)
    available = amounts.get("available", 0)
    return {"total_earned_coins": pending + available, "available_coins": available, "pending_coins": pending}
