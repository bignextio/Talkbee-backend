
"""Durable call termination finalization and retryable external cleanup."""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.call import Call
from app.models.outbox_event import OutboxEvent
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService

logger = logging.getLogger(__name__)


def enqueue_call_cleanup(db, call: Call) -> None:
    """Persist one cleanup job in the existing transactional outbox."""

    exists = db.scalar(
        select(OutboxEvent.id)
        .where(
            OutboxEvent.event_type == "call_cleanup",
            OutboxEvent.aggregate_id == call.id,
        )
        .limit(1)
    )

    if exists is None:
        db.add(
            OutboxEvent(
                event_type="call_cleanup",
                aggregate_id=call.id,
                payload={"call_id": str(call.id)},
            )
        )


def _persist_terminal_state(call_id: uuid.UUID):
    """Commit terminal call state and notification intent before network I/O."""

    with SessionLocal() as db:
        try:
            call = db.scalar(
                select(Call)
                .where(Call.id == call_id)
                .with_for_update()
            )

            if (
                call is None
                or call.termination_requested_at is None
                or call.termination_completed_at is not None
            ):
                db.rollback()
                return None

            if call.status in {
                "rejected",
                "cancelled",
                "initiated",
                "ringing",
            }:
                db.rollback()
                return None

            now = datetime.now(timezone.utc)

            if call.status == "accepted":
                call.status = "ended"

                call.ended_at = call.ended_at or (
                    call.termination_requested_at
                    if call.termination_reason == "system_terminated"
                    else now
                )

                call.duration_seconds = (
                    max(
                        0,
                        int(
                            (
                                call.ended_at - call.connected_at
                            ).total_seconds()
                        ),
                    )
                    if call.connected_at is not None
                    else 0
                )

                call.updated_at = now

            if call.status in {"ended", "failed"}:
                existing = db.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "call_ended",
                        OutboxEvent.aggregate_id == call.id,
                    )
                ).all()

                existing_targets = {
                    event.payload.get("target_type")
                    for event in existing
                }

                ended_data = {
                    "call_id": str(call.id),
                    "status": call.status,
                    "reason": (
                        call.termination_reason
                        or "system_terminated"
                    ),
                    "duration_seconds": call.duration_seconds,
                    "ended_at": (
                        call.ended_at.isoformat()
                        if call.ended_at
                        else None
                    ),
                }

                for target_type, target_id in (
                    ("caller", call.caller_id),
                    ("host", call.host_id),
                ):
                    if target_type not in existing_targets:
                        db.add(
                            OutboxEvent(
                                event_type="call_ended",
                                aggregate_id=call.id,
                                payload={
                                    **ended_data,
                                    "target_type": target_type,
                                    "target_id": str(target_id),
                                    "host_id": str(call.host_id),
                                },
                            )
                        )

            result = (
                call.id,
                call.room_name,
                call.host_id,
                call.status,
            )

            db.commit()
            return result

        except Exception:
            db.rollback()
            raise


def _mark_cleanup_complete(
    call_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID] | None:

    with SessionLocal() as db:
        try:
            call = db.scalar(
                select(Call)
                .where(Call.id == call_id)
                .with_for_update()
            )

            if (
                call is None
                or call.termination_requested_at is None
                or call.termination_completed_at is not None
            ):
                db.rollback()
                return None

            call.termination_completed_at = datetime.now(
                timezone.utc
            )

            result = (call.host_id, call.id)

            db.commit()
            return result

        except Exception:
            db.rollback()
            raise


async def process_termination_request(
    call_id: uuid.UUID,
    livekit: LiveKitService,
    presence: PresenceService | None = None,
) -> bool:
    """Persist call state, release matching presence, delete room, then mark done.

    Terminal call state is committed before external cleanup.

    A failure leaves termination_completed_at unset so the
    billing/cleanup worker can safely retry after a restart.
    """

    snapshot = await asyncio.to_thread(
        _persist_terminal_state,
        call_id,
    )

    if snapshot is None:
        return False

    _call_id, room_name, host_id, status = snapshot

    if presence is not None and status in {"ended", "failed"}:

        # Release only presence state belonging to this call.
        # Matching call IDs protect newer reservations and calls.
        with SessionLocal() as db:

            # Failed calls may still have a ringing reservation.
            if status == "failed":
                await presence.release_host_reservation(
                    db,
                    host_id,
                    call_id,
                )

            # Release busy state for ended or failed calls.
            await presence.release_host_busy(
                db,
                host_id,
                call_id,
            )

    logger.info(
        "Deleting LiveKit room",
        extra={
            "call_id": str(call_id),
            "livekit_room_name": room_name,
            "call_status": status,
            "deletion_reason": "terminal_call_cleanup",
            "initiating_function": "process_termination_request",
            "timestamp": datetime.now(
                timezone.utc
            ).isoformat(),
        },
    )

    await livekit.delete_room(room_name)

    finalized = await asyncio.to_thread(
        _mark_cleanup_complete,
        call_id,
    )

    return finalized is not None


async def close_call_room(
    call_id: uuid.UUID,
    livekit: LiveKitService,
    presence: PresenceService | None = None,
) -> None:
    """Clean up a room after a trusted participant-left/room-finished event."""

    with SessionLocal() as db:
        call = db.get(Call, call_id)

        if call is None:
            return

        room_name = call.room_name
        host_id = call.host_id
        status = call.status

    if status in {
        "ended",
        "failed",
        "rejected",
        "cancelled",
    }:
        logger.info(
            "Deleting LiveKit room",
            extra={
                "call_id": str(call_id),
                "livekit_room_name": room_name,
                "call_status": status,
                "deletion_reason": "terminal_room_close",
                "initiating_function": "close_call_room",
                "timestamp": datetime.now(
                    timezone.utc
                ).isoformat(),
            },
        )

        await livekit.delete_room(room_name)

    if presence is not None and status in {"ended", "failed"}:
        with SessionLocal() as db:
            await presence.release_host_busy(
                db,
                host_id,
                call_id,
            )
