"""Learn that a call connected from LiveKit room state when webhooks are lost.

Billing starts at ``Call.connected_at``, which the LiveKit webhook sets once
both participants' ``participant_joined`` events arrive. If those webhooks are
never delivered (misconfigured LiveKit server, wrong signing key, network
loss) the call is never billed. The billing worker therefore also asks LiveKit
who is in the room and applies the same rules here.
"""
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.host import Host

# livekit.ParticipantInfo.State: JOINING=0, JOINED=1, ACTIVE=2, DISCONNECTED=3.
_PRESENT_STATES = {1, 2}


def observe_connection(
    call: Call,
    host_user_id: UUID | str | None,
    snapshot: dict[str, Any] | None,
    now: datetime,
) -> bool:
    """Set ``connected_at`` from a room snapshot when both people are in it.

    Mirrors the webhook rules: only accepted, not-yet-connected, not-ending
    calls; only the caller's and host's own identities; never overrides a
    newer session the webhook already recorded. Returns ``True`` when the
    call was marked connected. Mutates ``call`` only in that case.
    """
    if call.status != "accepted" or call.connected_at is not None:
        return False
    if call.termination_requested_at is not None or call.livekit_room_finished_at is not None:
        return False
    if not snapshot or not snapshot.get("sid") or int(snapshot.get("created_ms") or 0) <= 0:
        return False
    if call.livekit_room_sid is not None and call.livekit_room_sid != snapshot["sid"]:
        # Webhooks know a different room session; leave it to them.
        return False
    if host_user_id is None:
        return False

    roles = {str(call.caller_id): "caller", str(host_user_id): "host"}
    present: dict[str, dict[str, Any]] = {}
    for participant in snapshot.get("participants") or []:
        role = roles.get(str(participant.get("identity")))
        joined_ms = int(participant.get("joined_ms") or 0)
        if (
            role is None
            or participant.get("state") not in _PRESENT_STATES
            or not participant.get("sid")
            or joined_ms <= 0
        ):
            continue
        if role not in present or joined_ms > present[role]["joined_ms"]:
            present[role] = {"sid": participant["sid"], "joined_ms": joined_ms}
    if set(present) != {"caller", "host"}:
        return False

    for role, seen in present.items():
        if getattr(call, f"{role}_reconnect_deadline") is not None:
            return False  # in a reconnect grace period: the webhook path owns it
        current_sid = getattr(call, f"{role}_session_sid")
        current_joined = getattr(call, f"{role}_session_joined_ms")
        if current_sid not in (None, seen["sid"]) and (
            current_joined is not None and seen["joined_ms"] <= current_joined
        ):
            return False  # older than the session already recorded

    for role, seen in present.items():
        setattr(call, f"{role}_session_sid", seen["sid"])
        setattr(call, f"{role}_session_joined_ms", seen["joined_ms"])
        if getattr(call, f"{role}_joined_at") is None:
            setattr(
                call,
                f"{role}_joined_at",
                datetime.fromtimestamp(seen["joined_ms"] / 1000, tz=timezone.utc),
            )
    call.livekit_room_sid = snapshot["sid"]
    call.livekit_room_created_ms = int(snapshot["created_ms"])
    call.connected_at = datetime.fromtimestamp(
        max(seen["joined_ms"] for seen in present.values()) / 1000, tz=timezone.utc
    )
    call.updated_at = now
    return True


def apply_room_snapshot(
    db: Session, call_id: UUID, snapshot: dict[str, Any] | None, now: datetime
) -> bool:
    """Lock the call and apply ``observe_connection``; commits only on change."""
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if call is None:
        db.rollback()
        return False
    host_user_id = db.scalar(select(Host.user_id).where(Host.id == call.host_id))
    if observe_connection(call, host_user_id, snapshot, now):
        db.commit()
        return True
    db.rollback()
    return False
