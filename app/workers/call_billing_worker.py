"""Recoverable interval billing worker; run with ``python -m app.workers.call_billing_worker``."""
import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis import RedisConnectionManager
from app.models.call import Call
from app.services.billing_service import process_next_billing_interval
from app.services.call_termination_service import process_termination_request
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService

logger = logging.getLogger(__name__)


def _candidate_call_ids():
    with SessionLocal() as db:
        return db.scalars(
            select(Call.id)
            .where(
                or_(
                    and_(Call.status == "accepted", Call.connected_at.is_not(None), Call.termination_requested_at.is_(None)),
                    and_(Call.status == "ended", Call.connected_at.is_not(None), Call.billing_reconciled_at.is_(None), Call.termination_completed_at.is_(None)),
                    and_(Call.termination_requested_at.is_not(None), Call.termination_completed_at.is_(None)),
                )
            )
            .order_by(Call.created_at)
            .limit(200)
        ).all()


def _process_interval(call_id):
    with SessionLocal() as db:
        return process_next_billing_interval(db, call_id, datetime.now(timezone.utc))


async def run() -> None:
    redis_manager = RedisConnectionManager()
    redis = await redis_manager.connect()
    presence = PresenceService(redis)
    livekit = LiveKitService()
    try:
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
                            if result in {"insufficient_balance", "termination_pending"}:
                                await process_termination_request(call_id, livekit, presence)
                            break
                    except Exception as exc:
                        logger.warning("Billing call %s deferred (%s)", call_id, type(exc).__name__)
            except Exception as exc:
                logger.error("Billing worker scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(settings.CALL_BILLING_POLL_SECONDS)
    finally:
        await livekit.aclose()
        await redis_manager.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
