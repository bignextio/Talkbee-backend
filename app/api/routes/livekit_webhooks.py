"""Verified LiveKit lifecycle webhook integration for billing."""
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from livekit import api
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.dependencies import get_livekit_service, get_presence_service
from app.models.call import Call
from app.models.host import Host
from app.models.outbox_event import OutboxEvent
from app.models.livekit_webhook_event import LiveKitWebhookEvent
from app.services.billing_service import process_next_billing_interval
from app.services.call_termination_service import enqueue_call_cleanup, process_termination_request
from app.services.call_reconnect_service import expire_reconnect_grace
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/webhooks", tags=["LiveKit Webhooks"])


def _record_event(
    event_id: str, event_type: str, room_name: str, identity: str, occurred_at: datetime,
    room_sid: str = "", room_created_ms: int = 0,
    participant_sid: str = "", participant_joined_ms: int = 0,
):
    """Atomically deduplicate a signed event and apply database lifecycle state."""
    with SessionLocal() as db:
        try:
            if db.get(LiveKitWebhookEvent, event_id) is not None:
                return "duplicate", None
            db.add(LiveKitWebhookEvent(id=event_id))
            db.flush()
            call = db.scalar(select(Call).where(Call.room_name == room_name).with_for_update())
            if call is None:
                db.commit()
                return "ignored", None

            host_user_id = db.scalar(select(Host.user_id).where(Host.id == call.host_id))
            now = datetime.now(timezone.utc)
            if expire_reconnect_grace(db, call, now):
                db.commit()
                return "termination_requested", call.id
            role = "caller" if identity == str(call.caller_id) else (
                "host" if identity == str(host_user_id) else None
            )
            if (call.status in {"initiated", "ringing"} and
                (event_type == "room_finished" or (event_type == "participant_left" and role))):
                call.status = "failed"
                call.ended_at = occurred_at
                call.updated_at = now
                call.failure_reason = "room_closed_before_connection"
                call.termination_requested_at = call.termination_requested_at or now
                call.termination_reason = call.termination_reason or "connection_failed"
                enqueue_call_cleanup(db, call)
                for target_type, target_id in (("host", call.host_id), ("caller", call.caller_id)):
                    db.add(OutboxEvent(event_type="call_ended", aggregate_id=call.id, payload={
                        "target_type": target_type, "target_id": str(target_id),
                        "host_id": str(call.host_id), "call_id": str(call.id), "status": call.status,
                        "reason": call.termination_reason, "duration_seconds": 0,
                        "ended_at": occurred_at.isoformat(),
                    }))
                db.commit()
                return "termination_requested", call.id
            if call.status != "accepted" or call.termination_requested_at is not None:
                db.commit()
                return "recorded", call.id
            if event_type not in {"participant_joined", "participant_left", "room_finished"}:
                db.commit()
                return "recorded", call.id
            if (event_type != "room_finished" and role is None) or not room_sid or room_created_ms <= 0:
                logger.warning("Ignoring LiveKit event %s with untrusted identity or missing room lifecycle", event_id)
                db.commit()
                return "recorded", call.id
            if call.livekit_room_sid != room_sid:
                if call.livekit_room_sid is not None and (
                    call.livekit_room_created_ms is None or room_created_ms <= call.livekit_room_created_ms
                ):
                    if room_created_ms == call.livekit_room_created_ms:
                        logger.warning("Ignoring ambiguously ordered LiveKit room lifecycle in event %s", event_id)
                    db.commit()
                    return "recorded", call.id
                if event_type != "room_finished" and (not participant_sid or participant_joined_ms <= 0):
                    logger.warning("Ignoring LiveKit event %s with missing participant session", event_id)
                    db.commit()
                    return "recorded", call.id
                if call.livekit_room_sid is not None:
                    for participant in ("caller", "host"):
                        if getattr(call, f"{participant}_session_sid") and getattr(call, f"{participant}_reconnect_deadline") is None:
                            setattr(call, f"{participant}_reconnect_deadline", now + timedelta(seconds=30))
                        setattr(call, f"{participant}_session_sid", None)
                        setattr(call, f"{participant}_session_joined_ms", None)
                call.livekit_room_sid = room_sid
                call.livekit_room_created_ms = room_created_ms
                call.livekit_room_finished_at = None

            if event_type == "room_finished":
                # Seconds-only webhook times cannot order a finish against a
                # join in the same second. Prefer not to close a newer session.
                if call.livekit_room_finished_at is None and all(
                    joined is None or joined < int(occurred_at.timestamp()) * 1000
                    for joined in (call.caller_session_joined_ms, call.host_session_joined_ms)
                ):
                    call.livekit_room_finished_at = occurred_at
                    for participant in ("caller", "host"):
                        if getattr(call, f"{participant}_reconnect_deadline") is None:
                            setattr(call, f"{participant}_reconnect_deadline", occurred_at + timedelta(seconds=30))
                elif call.livekit_room_finished_at is None:
                    logger.warning("Ignoring ambiguously ordered LiveKit room-finished event %s", event_id)
            elif participant_sid and participant_joined_ms > 0 and call.livekit_room_finished_at is None:
                sid_field = f"{role}_session_sid"
                joined_field = f"{role}_session_joined_ms"
                deadline_field = f"{role}_reconnect_deadline"
                current_sid = getattr(call, sid_field)
                current_joined = getattr(call, joined_field)
                if event_type == "participant_joined":
                    if current_sid == participant_sid:
                        pass
                    elif current_joined is None or participant_joined_ms > current_joined:
                        setattr(call, sid_field, participant_sid)
                        setattr(call, joined_field, participant_joined_ms)
                        setattr(call, deadline_field, None)
                        initial_field = f"{role}_joined_at"
                        if getattr(call, initial_field) is None:
                            setattr(call, initial_field, datetime.fromtimestamp(participant_joined_ms / 1000, tz=timezone.utc))
                        if (call.caller_joined_at and call.host_joined_at and
                            call.caller_session_sid and call.host_session_sid and
                            call.caller_session_joined_ms is not None and call.host_session_joined_ms is not None and
                            call.caller_reconnect_deadline is None and call.host_reconnect_deadline is None and
                            call.connected_at is None):
                            call.connected_at = datetime.fromtimestamp(
                                max(call.caller_session_joined_ms, call.host_session_joined_ms) / 1000,
                                tz=timezone.utc,
                            )
                            db.commit()
                            return "connected", call.id
                elif current_sid != participant_sid and (
                    current_joined is None or participant_joined_ms > current_joined
                ):
                    if participant_joined_ms < (int(occurred_at.timestamp()) + 1) * 1000:
                        setattr(call, sid_field, participant_sid)
                        setattr(call, joined_field, participant_joined_ms)
                        setattr(call, deadline_field, occurred_at + timedelta(seconds=30))
                elif current_sid == participant_sid and current_joined == participant_joined_ms:
                    if (participant_joined_ms < (int(occurred_at.timestamp()) + 1) * 1000 and
                        getattr(call, deadline_field) is None):
                        setattr(call, deadline_field, occurred_at + timedelta(seconds=30))
            else:
                logger.warning("Ignoring LiveKit event %s with missing or closed participant session", event_id)
            if expire_reconnect_grace(db, call, now):
                db.commit()
                return "termination_requested", call.id
            db.commit()
            return "recorded", call.id
        except IntegrityError:
            db.rollback()
            # A concurrent delivery of the same signed event won the unique key.
            if db.get(LiveKitWebhookEvent, event_id) is not None:
                return "duplicate", None
            raise
        except Exception:
            db.rollback()
            raise


def _charge_initial_interval(call_id):
    with SessionLocal() as db:
        return process_next_billing_interval(db, call_id, datetime.now(timezone.utc))


@router.post(
    "/livekit", summary="Process LiveKit Room Webhook",
    description="Accepts signed LiveKit lifecycle events. Trusted participant departures start a 30-second reconnect grace period; billing continues until reconnection or expiry. Duplicate event IDs are ignored. Clients must not call this endpoint.",
    responses={200:{"description":"Webhook event accepted or recognized as a duplicate.","content":{"application/json":{"schema":{"type":"object","properties":{"success":{"type":"boolean"},"message":{"type":"string"},"duplicate":{"type":"boolean"}}},"example":{"success":True,"message":"Webhook processed","duplicate":False}}}},400:{"description":"Malformed webhook event."},401:{"description":"LiveKit signature verification failed."},503:{"description":"LiveKit integration is unavailable."}},
)
async def livekit_webhook(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization", description="LiveKit webhook JWT authorization header."),
    livekit: LiveKitService = Depends(get_livekit_service),
    presence: PresenceService = Depends(get_presence_service),
):
    try:
        body = (await request.body()).decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Malformed webhook body") from exc
    if not authorization:
        raise HTTPException(status_code=401, detail="LiveKit webhook authentication required")
    try:
        receiver = api.WebhookReceiver(api.TokenVerifier(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET))
        event = receiver.receive(body, authorization)
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid LiveKit webhook signature") from exc
    if not event.id or not event.room.name or event.created_at <= 0:
        raise HTTPException(status_code=400, detail="Webhook event ID, room and creation time are required")
    occurred_at = datetime.fromtimestamp(event.created_at, tz=timezone.utc)
    identity = event.participant.identity if event.HasField("participant") else ""
    participant_sid = event.participant.sid if event.HasField("participant") else ""
    participant_joined_ms = (event.participant.joined_at_ms or event.participant.joined_at * 1000) if event.HasField("participant") else 0
    room_created_ms = event.room.creation_time_ms or event.room.creation_time * 1000
    try:
        result, call_id = await run_in_threadpool(
            _record_event, event.id, event.event, event.room.name, identity, occurred_at,
            event.room.sid, room_created_ms, participant_sid, participant_joined_ms,
        )
    except Exception as exc:
        logger.warning("LiveKit webhook database processing failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="LiveKit webhook processing is temporarily unavailable") from exc

    if call_id is not None and result == "connected":
        billing_result = await run_in_threadpool(_charge_initial_interval, call_id)
        if billing_result == "insufficient_balance":
            await process_termination_request(call_id, livekit, presence)
    elif call_id is not None and result == "termination_requested":
        await process_termination_request(call_id, livekit, presence)
    return {"success": True, "message": "Webhook processed", "duplicate": result == "duplicate"}
