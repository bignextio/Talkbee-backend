"""Keep accepting hosts reachable while the app is closed, like a phone call.

A host who turns calls on stays available after leaving the app as long as
one of their phones can ring through a push (see push_service). Calls ring
by push only when the host has no open app connection; an open app keeps
ringing in-app as before. The host stops being available when they turn
calls off, after HOST_MISSED_CALLS_LIMIT unanswered calls in a row, or
when no phone of theirs can be reached any more.
"""

import asyncio
import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.host import Host
from app.services import push_service
from app.services.presence_service import PresenceError, PresenceService
from app.services.push_service import PushService

logger = logging.getLogger(__name__)

RING_EVENTS = {"incoming_call"}
STOP_RINGING_EVENTS = {"call_cancelled", "call_timeout"}


def _host_user(db: Session, host_id: UUID) -> UUID | None:
    return db.scalar(select(Host.user_id).where(Host.id == host_id))


def _can_ring(user_id: UUID) -> bool:
    with SessionLocal() as db:
        return push_service.can_ring(push_service.targets_for_user(db, user_id))


async def sync_push_presence(
    presence: PresenceService,
    *,
    host_id: UUID,
    user_id: UUID,
    accepting: bool,
    can_ring: bool,
) -> None:
    """Match the push connection to the host's choice and their phones."""

    if accepting and can_ring:
        await presence.register_push_presence(host_id, user_id)
    else:
        await presence.unregister_push_presence(host_id)


async def refresh_after_token_change(db: Session, presence: PresenceService, user_id: UUID) -> None:
    """After a phone registers or removes its token: renew or drop background availability."""

    host_id = db.scalar(select(Host.id).where(Host.user_id == user_id, Host.is_active.is_(True)))
    if host_id is None:
        return
    state = await presence.get_host_presence(host_id, user_id=user_id)
    can_ring = push_service.can_ring(push_service.targets_for_user(db, user_id))
    await sync_push_presence(
        presence, host_id=host_id, user_id=user_id, accepting=bool(state.get("accepting_calls")), can_ring=can_ring
    )


async def after_availability_change(presence: PresenceService, *, host_id: UUID, user_id: UUID, accepting: bool) -> None:
    """Called when the host turns calls on or off. Never fails the request."""

    try:
        if accepting:
            await presence.reset_missed_calls(host_id)
        can_ring = await asyncio.to_thread(_can_ring, user_id) if accepting else False
        await sync_push_presence(presence, host_id=host_id, user_id=user_id, accepting=accepting, can_ring=can_ring)
    except Exception:
        logger.exception("Background availability update failed host_id=%s", host_id)


async def turn_off(presence: PresenceService, push: PushService, *, host_id: UUID, user_id: UUID, reason: str) -> None:
    """Stop offering calls to a host who is away, and tell them why."""

    try:
        await presence.set_host_availability(host_id, False, user_id=user_id)
    except PresenceError:
        logger.warning("Could not turn calls off host_id=%s", host_id)
    await presence.unregister_push_presence(host_id)
    await presence.reset_missed_calls(host_id)
    logger.info("Host calls turned off host_id=%s reason=%s", host_id, reason)
    if reason == "missed_calls":
        targets = await asyncio.to_thread(_targets, user_id)
        outcome = await push.send_notice(
            targets,
            title="You're offline for calls",
            body="You missed several calls in a row, so calls are turned off. Open EmoTalker to go online again.",
            kind="calls_turned_off",
        )
        await asyncio.to_thread(_record, outcome)


def _targets(user_id: UUID) -> list[push_service.PushTarget]:
    with SessionLocal() as db:
        return push_service.targets_for_user(db, user_id)


def _record(outcome: push_service.PushOutcome) -> None:
    with SessionLocal() as db:
        push_service.record_outcome(db, outcome)
        db.commit()


def _resolve_user(host_id: UUID) -> UUID | None:
    with SessionLocal() as db:
        return _host_user(db, host_id)


async def handle_host_event(presence: PresenceService, push: PushService, kind: str, host_id: str, data: dict) -> None:
    """Outbox hook: push call events to a host whose app is closed."""

    if kind not in RING_EVENTS | STOP_RINGING_EVENTS:
        return
    host_uuid = UUID(str(host_id))
    user_id = await asyncio.to_thread(_resolve_user, host_uuid)
    if user_id is None:
        return

    if kind in STOP_RINGING_EVENTS:
        targets = await asyncio.to_thread(_targets, user_id)
        outcome = await push.send_call_ended(targets, str(data.get("call_id", "")))
        await asyncio.to_thread(_record, outcome)
        if kind == "call_timeout":
            streak = await presence.record_missed_call(host_uuid)
            if streak >= settings.HOST_MISSED_CALLS_LIMIT:
                await turn_off(presence, push, host_id=host_uuid, user_id=user_id, reason="missed_calls")
        return

    # incoming_call: an open app rings in-app; only a closed app needs a push.
    if await presence.live_connection_count(host_uuid) > 0:
        return
    targets = await asyncio.to_thread(_targets, user_id)
    outcome = await push.send_incoming_call(targets, data)
    await asyncio.to_thread(_record, outcome)
    remaining = [t for t in targets if t.id not in set(outcome.dead)]
    if not push_service.can_ring(remaining):
        # No phone can ring any more: stop showing this host as available.
        await turn_off(presence, push, host_id=host_uuid, user_id=user_id, reason="unreachable")
