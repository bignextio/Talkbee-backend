"""Retryable room cleanup for persisted call termination requests."""
import asyncio
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.call import Call
from app.models.outbox_event import OutboxEvent
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService


def _termination_snapshot(call_id: uuid.UUID):
    with SessionLocal() as db:
        call = db.get(Call, call_id)
        if call is None or call.termination_requested_at is None or call.termination_completed_at is not None:
            return None
        return call.id, call.room_name, call.host_id, call.caller_id, call.status, call.termination_reason


def _finalize_termination(call_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID] | None:
    with SessionLocal() as db:
        try:
            call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
            if call is None or call.termination_requested_at is None or call.termination_completed_at is not None:
                db.rollback()
                return None
            if call.status in {"rejected", "cancelled"}:
                db.rollback()
                return None
            now = datetime.now(timezone.utc)
            if call.status not in {"ended", "failed"}:
                call.status = "ended"
                call.ended_at = call.ended_at or now
                if call.connected_at is not None:
                    call.duration_seconds = max(0, int((call.ended_at - call.connected_at).total_seconds()))
                targets = (("host", str(call.host_id)), ("caller", str(call.caller_id)))
                for target_type, target_id in targets:
                    db.add(OutboxEvent(event_type="call_ended", aggregate_id=call.id, payload={
                        "target_type": target_type, "target_id": target_id,
                        "host_id": str(call.host_id), "call_id": str(call.id), "status": "ended",
                    }))
            call.termination_completed_at = now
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
    """Delete the LiveKit room outside SQL locks, then persist the final state."""
    snapshot = _termination_snapshot(call_id)
    if snapshot is None:
        return False
    _call_id, room_name, _host_id, _caller_id, status, _reason = snapshot
    await livekit.delete_room(room_name)
    finalized = await asyncio.to_thread(_finalize_termination, call_id)
    if finalized and presence is not None:
        host_id, ended_call_id = finalized
        try:
            with SessionLocal() as db:
                await presence.release_host_busy(db, host_id, ended_call_id)
        except Exception:
            # PostgreSQL is authoritative; Redis state can be reconciled later.
            pass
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
        room_name, host_id, status = call.room_name, call.host_id, call.status
    if status not in {"failed", "rejected", "cancelled"}:
        await livekit.delete_room(room_name)
    if presence is not None and status in {"ended", "failed"}:
        try:
            with SessionLocal() as db:
                await presence.release_host_busy(db, host_id, call_id)
        except Exception:
            pass
