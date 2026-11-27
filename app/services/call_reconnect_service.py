"""Reconnect deadline handling under the caller's existing call-row lock."""
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.call import Call
from app.services.call_termination_service import enqueue_call_cleanup


def expire_reconnect_grace(db: Session, call: Call, now: datetime) -> bool:
    if call.status != "accepted" or call.termination_requested_at is not None:
        return False
    deadlines = [
        value for value in (call.caller_reconnect_deadline, call.host_reconnect_deadline)
        if value is not None
    ]
    if not deadlines or min(deadlines) > now:
        return False
    deadline = min(deadlines)
    call.ended_at = deadline
    call.termination_requested_at = now
    if call.connected_at is None:
        call.status = "failed"
        call.failure_reason = "room_closed_before_connection"
        call.termination_reason = "connection_failed"
        call.updated_at = now
    else:
        call.status = "ended"
        call.duration_seconds = max(0, int((deadline - call.connected_at).total_seconds()))
        call.updated_at = now
        call.termination_reason = "caller_disconnected" if call.caller_reconnect_deadline == deadline else "host_disconnected"
    enqueue_call_cleanup(db, call)
    return True
