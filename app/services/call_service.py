"""Call creation and host incoming-call lifecycle operations."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
import jwt

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.call import Call
from app.models.host import Host
from app.models.outbox_event import OutboxEvent
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.call import CallEndReason, CallType, RejectCallRequest, StartCallRequest
from app.services.presence_service import PresenceConflict, PresenceService
from app.services.livekit_service import LiveKitService
from app.services.call_termination_service import enqueue_call_cleanup
from app.services.call_reconnect_service import expire_reconnect_grace

ACTIVE = ("initiated", "ringing", "accepted", "connecting", "ongoing")

def _prepare_call(db: Session, caller: User, payload: StartCallRequest) -> Call:
    try:
        # Authentication may already have started this request-scoped session's
        # transaction while loading `caller`; use that transaction rather than
        # attempting to begin a second one.
        db.execute(select(User).where(User.id == caller.id).with_for_update()).scalar_one()
        host = db.execute(select(Host).where(Host.id == payload.host_id).with_for_update()).scalar_one_or_none()
        if not caller.is_active:
            raise HTTPException(401, "Caller account is inactive")
        if host is None:
            raise HTTPException(404, "Host not found")
        host_user = db.get(User, host.user_id)
        if host.user_id == caller.id:
            raise HTTPException(400, "You cannot call your own host profile")
        if not host_user or not host_user.is_active:
            raise HTTPException(400, "Host account is inactive")
        if not host.is_active:
            raise HTTPException(400, "Hosting is disabled")
        enabled = host.audio_enabled if payload.call_type == CallType.AUDIO else host.video_enabled
        rate = host.audio_coins_per_minute if payload.call_type == CallType.AUDIO else host.video_coins_per_minute
        if not enabled:
            raise HTTPException(400, f"Host does not support {payload.call_type.value}")
        if rate is None or rate <= 0:
            raise HTTPException(400, "Host rate is not configured")
        wallet = db.execute(select(Wallet).where(Wallet.user_id == caller.id).with_for_update()).scalar_one_or_none()
        minimum = rate * settings.CALL_MINIMUM_INITIAL_BALANCE_MINUTES
        if wallet is None or wallet.balance_coins < minimum:
            raise HTTPException(400, "Insufficient coin balance")
        conflict = db.scalar(select(Call.id).where(Call.status.in_(ACTIVE), ((Call.caller_id == caller.id) | (Call.host_id == host.id))).limit(1))
        if conflict:
            raise HTTPException(409, "Caller or host already has an active call")
        now = datetime.now(timezone.utc)
        call_id = uuid.uuid4()
        call = Call(id=call_id, caller_id=caller.id, host_id=host.id, room_name=f"talkbee_{call_id}", call_type=payload.call_type.value, status="initiated", coins_per_minute=rate, expires_at=now + timedelta(seconds=settings.CALL_RING_TIMEOUT_SECONDS))
        db.add(call)
        db.commit()
        db.refresh(call)
        return call
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Caller or host already has an active call") from exc
    except Exception:
        db.rollback()
        raise

def _ring_call(db: Session, call_id: uuid.UUID, caller: User) -> Call:
    try:
        call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one()
        if call.status != "initiated":
            raise HTTPException(409, "Call could not be started")
        call.status = "ringing"
        host = db.get(Host, call.host_id)
        payload = {
            "call_id": str(call.id), "caller_id": str(caller.id),
            "caller_name": caller.name, "caller_profile_image": caller.profile_picture,
            "call_type": call.call_type, "coins_per_minute": call.coins_per_minute,
            "status": "ringing", "created_at": call.created_at.isoformat(),
            "expires_at": call.expires_at.isoformat(), "host_id": str(host.id),
        }
        db.add(OutboxEvent(event_type="incoming_call", aggregate_id=call.id, payload=payload))
        db.commit()
        db.refresh(call)
        return call
    except Exception:
        db.rollback()
        raise

async def start_call(db: Session, caller: User, payload: StartCallRequest, presence: PresenceService):
    call = await run_in_threadpool(_prepare_call, db, caller, payload)
    try:
        await presence.reserve_host(db, call.host_id, call.id)
    except PresenceConflict as exc:
        await run_in_threadpool(_fail_call, db, call.id, "host_unavailable")
        raise HTTPException(409, "Host is currently unavailable") from exc
    except Exception as exc:
        await run_in_threadpool(_fail_call, db, call.id, "reservation_failed")
        raise HTTPException(503, "Host availability is temporarily unavailable") from exc
    try:
        call = await run_in_threadpool(_ring_call, db, call.id, caller)
    except Exception as exc:
        await run_in_threadpool(_fail_call, db, call.id, "notification_queue_failed")
        try:
            await presence.release_host_reservation(db, call.host_id, call.id)
        except Exception:
            pass
        raise HTTPException(500, "Call could not be started") from exc
    return {"success": True, "message": "Call initiated successfully", "data": {
        "call_id": call.id, "room_name": call.room_name, "host_id": call.host_id,
        "call_type": call.call_type, "status": call.status,
        "coins_per_minute": call.coins_per_minute, "created_at": call.created_at,
    }}

def _fail_call(db: Session, call_id: uuid.UUID, reason: str):
    call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one_or_none()
    if call and call.status == "initiated":
        call.status = "failed"
        call.failure_reason = reason
        db.commit()

def _host_for_user(db: Session, user_id: uuid.UUID) -> Host:
    host = db.scalar(select(Host).where(Host.user_id == user_id))
    if not host:
        raise HTTPException(404, "Host profile not found")
    if not host.is_active:
        raise HTTPException(400, "Host account is inactive")
    return host

def _transition_host_call(db: Session, user_id: uuid.UUID, call_id: uuid.UUID, action: str, reason: str | None = None):
    try:
        host = _host_for_user(db, user_id)
        call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one_or_none()
        if call is None:
            raise HTTPException(404, "Call not found")
        if call.host_id != host.id:
            raise HTTPException(403, "You are not assigned to this call")
        now = datetime.now(timezone.utc)
        if call.status != "ringing":
            raise HTTPException(409, "Call is no longer ringing")
        if call.expires_at and call.expires_at <= now:
            raise HTTPException(409, "Call has expired")
        call.status = "accepted" if action == "accept" else "rejected"
        if action == "accept":
            call.answered_at = now
        else:
            call.rejected_at = now
            call.failure_reason = reason or "host_rejected"
        event_kind = "call_accepted" if action == "accept" else "call_rejected"
        db.add(OutboxEvent(event_type=event_kind, aggregate_id=call.id, payload={"target_id": str(call.caller_id), "target_type": "caller", "host_id": str(call.host_id), "call_id": str(call.id), "status": call.status, **({"reason": call.failure_reason} if action == "reject" else {})}))
        db.commit()
        return call.id, call.host_id, call.caller_id, call.status, call.call_type, call.room_name
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

async def accept_call(db: Session, user: User, call_id: uuid.UUID, presence: PresenceService):
    result = await run_in_threadpool(_transition_host_call, db, user.id, call_id, "accept")
    _, host_id, _, _, _, _ = result
    try:
        await presence.mark_host_busy(db, host_id, call_id)
    except Exception:
        # PostgreSQL is authoritative; timeout/reconciliation can repair Redis.
        pass
    return {"success": True, "message": "Call accepted successfully", "data": {"call_id": result[0], "status": result[3], "call_type": result[4], "room_name": result[5]}}

async def reject_call(db: Session, user: User, call_id: uuid.UUID, reason: str, presence: PresenceService):
    result = await run_in_threadpool(_transition_host_call, db, user.id, call_id, "reject", reason)
    try:
        await presence.release_host_reservation(db, result[1], call_id)
    except Exception:
        pass
    return {"success": True, "message": "Call rejected successfully", "data": {"call_id": result[0], "status": result[3]}}

def _incoming_calls(db: Session, user_id: uuid.UUID):
    host = _host_for_user(db, user_id)
    now = datetime.now(timezone.utc)
    rows = db.execute(select(Call, User).join(User, User.id == Call.caller_id).where(Call.host_id == host.id, Call.status == "ringing", Call.expires_at > now).order_by(Call.created_at).limit(100)).all()
    return [{"call_id": c.id, "caller_id": u.id, "caller_name": u.name, "caller_profile_image": u.profile_picture, "call_type": c.call_type, "coins_per_minute": c.coins_per_minute, "status": c.status, "created_at": c.created_at, "expires_at": c.expires_at} for c, u in rows]

async def get_incoming_calls(db: Session, user: User):
    return {"success": True, "message": "Incoming calls retrieved successfully", "data": await run_in_threadpool(_incoming_calls, db, user.id)}

def _cancel_call(db: Session, caller_id: uuid.UUID, call_id: uuid.UUID):
    try:
        call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one_or_none()
        if call is None:
            raise HTTPException(404, "Call not found")
        if call.caller_id != caller_id:
            raise HTTPException(403, "You are not assigned to this call")
        if call.status != "ringing":
            raise HTTPException(409, "Call is no longer ringing")
        call.status = "cancelled"
        db.add(OutboxEvent(event_type="call_cancelled", aggregate_id=call.id, payload={"host_id": str(call.host_id), "call_id": str(call.id), "status": "cancelled"}))
        result = call.host_id
        db.commit()
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

async def cancel_call(db: Session, user: User, call_id: uuid.UUID, presence: PresenceService):
    host_id = await run_in_threadpool(_cancel_call, db, user.id, call_id)
    try:
        await presence.release_host_reservation(db, host_id, call_id)
    except Exception:
        pass
    return {"success": True, "message": "Call cancelled successfully", "data": {"call_id": call_id, "status": "cancelled"}}

def _end_call(db: Session, call_id: uuid.UUID, user: User, reason: CallEndReason):
    """Authorize and persist an active-call termination under a row lock."""
    try:
        try:
            call_id = uuid.UUID(str(call_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(404, "Call not found") from exc
        call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
        if call is None:
            raise HTTPException(404, "Call not found")

        host = db.get(Host, call.host_id)
        if call.caller_id != user.id and (host is None or host.user_id != user.id):
            raise HTTPException(403, "You are not a participant in this call")

        # There is no administrator role/authorization dependency in this API.
        # Participants may only request a normal manual end; disconnect/failure
        # reasons are reserved for trusted internal lifecycle processing.
        if reason is not CallEndReason.USER_ENDED:
            raise HTTPException(403, "This termination reason is reserved for trusted system actions")

        if expire_reconnect_grace(db, call, datetime.now(timezone.utc)):
            result = (call.id, call.status, call.duration_seconds, call.ended_at, call.host_id)
            db.commit()
            return result
        if call.status == "ended":
            result = (call.id, call.status, call.duration_seconds, call.ended_at, call.host_id)
            db.rollback()
            return result
        if call.status != "accepted":
            raise HTTPException(409, f"A call in {call.status} state cannot be ended here")

        now = datetime.now(timezone.utc)
        call.status = "ended"
        call.ended_at = now
        call.duration_seconds = (
            max(0, int((now - call.connected_at).total_seconds()))
            if call.connected_at is not None else 0
        )
        call.termination_requested_at = call.termination_requested_at or now
        call.termination_reason = "user_ended"
        call.updated_at = now
        enqueue_call_cleanup(db, call)

        event_data = {
            "call_id": str(call.id), "status": "ended", "reason": "user_ended",
            "duration_seconds": call.duration_seconds, "ended_at": now.isoformat(),
        }
        for target_type, target_id in (("caller", call.caller_id), ("host", call.host_id)):
            db.add(OutboxEvent(event_type="call_ended", aggregate_id=call.id, payload={
                **event_data, "target_type": target_type, "target_id": str(target_id),
                "host_id": str(call.host_id),
            }))
        result = (call.id, call.status, call.duration_seconds, call.ended_at, call.host_id)
        db.commit()
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

async def end_call(
    db: Session,
    call_id: uuid.UUID,
    user: User,
    reason: CallEndReason,
):
    """Commit call termination and durable cleanup/notification jobs."""
    result = await run_in_threadpool(_end_call, db, call_id, user, reason)
    call_id, call_status, duration, ended_at, _host_id = result
    return {"success": True, "message": "Call ended successfully", "data": {
        "call_id": call_id, "status": call_status,
        "duration_seconds": duration, "ended_at": ended_at,
    }}

def _participant_for_call(db: Session, call_id: uuid.UUID, user: User):
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if call is None:
        raise HTTPException(404, "Call not found")
    role = None
    if call.caller_id == user.id:
        role = "caller"
    else:
        host = db.get(Host, call.host_id)
        if host is not None and host.user_id == user.id:
            role = "host"
    if role is None:
        raise HTTPException(403, "You are not a participant in this call")
    if expire_reconnect_grace(db, call, datetime.now(timezone.utc)):
        db.commit()
    if call.status != "accepted" or call.termination_requested_at is not None:
        raise HTTPException(409, "Call is not accepted or is no longer available")
    if call.call_type not in {"audio", "video"}:
        raise HTTPException(422, "Call has an invalid media type")
    try:
        room_name = LiveKitService._validate_room_name(call.room_name)
    except ValueError as exc:
        raise HTTPException(422, "Call has an invalid room name") from exc
    return {
        "call_id": call.id,
        "room_name": room_name,
        "call_type": call.call_type,
        "role": role,
        "identity": user.id,
        "participant_name": user.name or str(user.id),
    }

async def generate_participant_token(db: Session, call_id: uuid.UUID, user: User, livekit: LiveKitService):
    details = await run_in_threadpool(_participant_for_call, db, call_id, user)
    ttl = settings.LIVEKIT_PARTICIPANT_TOKEN_TTL_SECONDS
    try:
        token = await run_in_threadpool(
            livekit.generate_participant_token,
            details["room_name"], str(details["identity"]),
            details["participant_name"], details["call_type"], ttl,
        )
    except ValueError as exc:
        raise HTTPException(422, "Call room or participant information is invalid") from exc
    except Exception as exc:
        # Do not expose SDK or signing details to API consumers.
        raise HTTPException(503, "LiveKit token service is unavailable") from exc
    # LiveKit SDK v2 emits integer exp claims. Read the expiry from the freshly
    # signed token so the API timestamp matches the actual JWT lifetime.
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        expires_at = datetime.fromtimestamp(claims["exp"], tz=timezone.utc)
    except Exception as exc:
        raise HTTPException(503, "LiveKit token service is unavailable") from exc
    return {
        "success": True,
        "message": "LiveKit token generated successfully",
        "data": {
            "call_id": details["call_id"],
            "room_name": details["room_name"],
            "call_type": details["call_type"],
            "livekit_url": settings.LIVEKIT_URL,
            "participant": {"identity": details["identity"], "role": details["role"]},
            "token": token,
            "expires_at": expires_at,
        },
    }
