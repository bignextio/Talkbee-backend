"""Recoverable interval billing worker; run with ``python -m app.workers.call_billing_worker``."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, or_, select, tuple_

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.call import Call
from app.services.billing_service import process_next_billing_interval
from app.services.call_connection_service import apply_room_snapshot
from app.services.call_termination_service import enqueue_call_cleanup

logger = logging.getLogger(__name__)

# How far back to look for accepted calls whose join webhooks never arrived.
CONNECTION_FALLBACK_WINDOW = timedelta(hours=8)


def _candidate_calls(
    after: tuple[datetime, UUID] | None = None,
    until: datetime | None = None,
) -> list[tuple[datetime, UUID]]:
    with SessionLocal() as db:
        query = select(Call.created_at, Call.id).where(
            or_(
                and_(Call.status == "accepted", Call.connected_at.is_not(None), Call.termination_requested_at.is_(None)),
                and_(Call.status == "accepted", Call.termination_requested_at.is_(None),
                     or_(Call.caller_reconnect_deadline.is_not(None), Call.host_reconnect_deadline.is_not(None))),
                and_(Call.status == "ended", Call.connected_at.is_not(None), Call.billing_reconciled_at.is_(None)),
                and_(Call.termination_requested_at.is_not(None), Call.termination_completed_at.is_(None)),
            )
        )
        if after is not None:
            query = query.where(tuple_(Call.created_at, Call.id) > tuple_(*after))
        if until is not None:
            query = query.where(Call.created_at <= until)
        return [(row.created_at, row.id) for row in db.execute(
            query.order_by(Call.created_at, Call.id).limit(200)
        ).all()]


def _process_interval(call_id):
    with SessionLocal() as db:
        return process_next_billing_interval(db, call_id, datetime.now(timezone.utc))


def _ensure_cleanup_event(call_id):
    """Backfill outbox work for pending termination requests created earlier."""
    with SessionLocal() as db:
        call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
        if call is not None and call.termination_requested_at is not None and call.termination_completed_at is None:
            enqueue_call_cleanup(db, call)
            db.commit()


def _unconnected_calls(now: datetime) -> list[tuple[UUID, str]]:
    """Accepted calls that billing can't start because ``connected_at`` is unset."""
    with SessionLocal() as db:
        rows = db.execute(
            select(Call.id, Call.room_name)
            .where(
                Call.status == "accepted",
                Call.connected_at.is_(None),
                Call.termination_requested_at.is_(None),
                Call.created_at >= now - CONNECTION_FALLBACK_WINDOW,
            )
            .order_by(Call.created_at, Call.id)
            .limit(200)
        ).all()
        return [(row.id, row.room_name) for row in rows]


def _apply_snapshot(call_id, snapshot):
    with SessionLocal() as db:
        return apply_room_snapshot(db, call_id, snapshot, datetime.now(timezone.utc))


async def _observe_connections(livekit) -> None:
    """Start billing for calls whose LiveKit join webhooks were lost.

    Asks LiveKit who is in each room; when both the caller and host are
    there, ``connected_at`` is set and the scan below bills from that time.
    """
    if livekit is None:
        return
    for call_id, room_name in await asyncio.to_thread(_unconnected_calls, datetime.now(timezone.utc)):
        try:
            snapshot = await livekit.room_snapshot(room_name)
            if snapshot is not None and await asyncio.to_thread(_apply_snapshot, call_id, snapshot):
                logger.warning(
                    "Call %s connected from LiveKit room state; its join webhooks were not received",
                    call_id,
                )
        except Exception as exc:
            logger.warning("Connection check for call %s deferred (%s)", call_id, type(exc).__name__)


async def _run_cycle(livekit=None) -> None:
    await _observe_connections(livekit)
    cutoff = datetime.now(timezone.utc)
    cursor = None
    while True:
        calls = await asyncio.to_thread(_candidate_calls, cursor, cutoff)
        if not calls:
            break
        for _, call_id in calls:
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
        cursor = calls[-1]


def _livekit_or_none():
    try:
        from app.services.livekit_service import LiveKitService

        return LiveKitService()
    except Exception as exc:
        logger.error("LiveKit room checks disabled (%s); billing relies on webhooks only", type(exc).__name__)
        return None


async def run() -> None:
    livekit = _livekit_or_none()
    while True:
        try:
            await _run_cycle(livekit)
        except Exception as exc:
            logger.error("Billing worker scan failed (%s)", type(exc).__name__)
        await asyncio.sleep(settings.CALL_BILLING_POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
