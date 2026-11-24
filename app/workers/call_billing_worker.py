"""Recoverable interval billing worker; run with ``python -m app.workers.call_billing_worker``."""
import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.call import Call
from app.services.billing_service import process_next_billing_interval
from app.services.call_termination_service import enqueue_call_cleanup

logger = logging.getLogger(__name__)


def _candidate_call_ids():
    with SessionLocal() as db:
        return db.scalars(
            select(Call.id)
            .where(
                or_(
                    and_(Call.status == "accepted", Call.connected_at.is_not(None), Call.termination_requested_at.is_(None)),
                    and_(Call.status == "ended", Call.connected_at.is_not(None), Call.billing_reconciled_at.is_(None)),
                    and_(Call.termination_requested_at.is_not(None), Call.termination_completed_at.is_(None)),
                )
            )
            .order_by(Call.created_at)
            .limit(200)
        ).all()


def _process_interval(call_id):
    with SessionLocal() as db:
        return process_next_billing_interval(db, call_id, datetime.now(timezone.utc))


def _ensure_cleanup_event(call_id):
    """Backfill outbox work for pending termination requests created earlier."""
    with SessionLocal() as db:
        call = db.get(Call, call_id)
        if call is not None and call.termination_requested_at is not None and call.termination_completed_at is None:
            enqueue_call_cleanup(db, call)
            db.commit()


async def run() -> None:
    while True:
        try:
            call_ids = await asyncio.to_thread(_candidate_call_ids)
            for call_id in call_ids:
                try:
                    # Every interval is an independent atomic transaction.
                    for _ in range(1000):
                        result = await asyncio.to_thread(_process_interval, call_id)
                        if result == "billed" or result == "already_billed":
                            continue
                        if result == "termination_pending":
                            await asyncio.to_thread(_ensure_cleanup_event, call_id)
                        break
                except Exception as exc:
                    logger.warning("Billing call %s deferred (%s)", call_id, type(exc).__name__)
        except Exception as exc:
            logger.error("Billing worker scan failed (%s)", type(exc).__name__)
        await asyncio.sleep(settings.CALL_BILLING_POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
