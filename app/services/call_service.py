"""Call creation and host incoming-call lifecycle operations."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
import jwt

from fastapi import HTTPException
from app.core.exceptions import LocalizedHTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.account_status import (
    is_account_suspended,
    is_account_pending_deletion,
    is_account_deleted,
    is_account_access_allowed,
)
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
from app.services.pricing_service import call_rate
from app.services.wallet_service import expire_promo_coins_locked

ACTIVE = ("initiated", "ringing", "accepted", "connecting", "ongoing")

def _prepare_call(
    db: Session,
    caller: User,
    payload: StartCallRequest,
) -> Call:
    try:
        # Identify both participant accounts before acquiring row locks.
        caller_id = caller.id

        host_user_id = db.scalar(
            select(Host.user_id).where(
                Host.id == payload.host_id
            )
        )

        participant_ids = {caller_id}

        if host_user_id is not None:
            participant_ids.add(host_user_id)

        # Match the deterministic user locking order used by referrals.
        # Account deletion acquires the same user row locks.
        locked_participants = {}

        for participant_id in sorted(participant_ids, key=str):
            participant = db.scalar(
                select(User)
                .where(User.id == participant_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )

            if participant is not None:
                locked_participants[participant_id] = participant

        caller = locked_participants.get(caller_id)

        if caller is None:
            raise LocalizedHTTPException(
                401,
                "call.caller_inactive",
            )

        # Acquire the host profile lock after participant account locks.
        host = db.execute(
            select(Host)
            .where(Host.id == payload.host_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

        # Reject if host ownership changed during lock acquisition.
        if host is not None and host.user_id != host_user_id:
            raise LocalizedHTTPException(
                409,
                "call.host_unavailable",
            )

        if getattr(caller, "blocked_at", None) is not None:
            raise HTTPException(
                status_code=403,
                detail="This account is blocked.",
            )

        if not caller.is_active:
            raise LocalizedHTTPException(
                401,
                "call.caller_inactive",
            )

        # BIGNEXT-35: Prevent suspended callers from starting calls.
        if is_account_pending_deletion(caller) or is_account_deleted(caller):
            raise LocalizedHTTPException(
                403,
                "account_deletion.not_allowed",
            )

        if is_account_suspended(caller):
            raise LocalizedHTTPException(
                403,
                "auth.account_suspended",
            )

        if host is None:
            raise LocalizedHTTPException(
                404,
                "host.not_found",
            )

        host_user = locked_participants.get(host.user_id)

        if host.user_id == caller.id:
            raise LocalizedHTTPException(
                400,
                "call.self_call_not_allowed",
            )

        if (
            not host_user
            or not host_user.is_active
            or getattr(host_user, "blocked_at", None) is not None
        ):
            raise LocalizedHTTPException(
                400,
                "call.host_inactive",
            )

        # BIGNEXT-35: Prevent direct calls to suspended hosts.
        if not is_account_access_allowed(host_user):
            raise LocalizedHTTPException(
                409,
                "call.host_unavailable",
            )
        if not host.is_active:
            raise LocalizedHTTPException(
                400,
                "call.hosting_disabled",
            )

        enabled = (
            host.audio_enabled
            if payload.call_type == CallType.AUDIO
            else host.video_enabled
        )

        # Global price from settings; hosts no longer set their own.
        rate = call_rate(payload.call_type.value)

        if not enabled:
            raise LocalizedHTTPException(
                400,
                "call.media_not_supported",
                message_params={
                    "call_type": payload.call_type.value,
                },
            )

        if rate is None or rate <= 0:
            raise LocalizedHTTPException(
                400,
                "call.rate_not_configured",
            )

        wallet = db.execute(
            select(Wallet)
            .where(Wallet.user_id == caller.id)
            .with_for_update()
        ).scalar_one_or_none()

        if wallet is not None:
            # Expired promotional coins do not count towards the minimum.
            expire_promo_coins_locked(db, wallet)

        minimum = (
            rate
            * settings.CALL_MINIMUM_INITIAL_BALANCE_MINUTES
        )

        if wallet is None or wallet.balance_coins < minimum:
            raise LocalizedHTTPException(
                400,
                "wallet.insufficient_balance",
            )

        conflict = db.scalar(
            select(Call.id)
            .where(
                Call.status.in_(ACTIVE),
                (
                    (Call.caller_id == caller.id)
                    | (Call.host_id == host.id)
                ),
            )
            .limit(1)
        )

        if conflict:
            raise LocalizedHTTPException(
                409,
                "call.active_conflict",
            )

        now = datetime.now(timezone.utc)
        call_id = uuid.uuid4()

        call = Call(
            id=call_id,
            caller_id=caller.id,
            host_id=host.id,
            room_name=f"talkbee_{call_id}",
            call_type=payload.call_type.value,
            status="initiated",
            coins_per_minute=rate,
            expires_at=now + timedelta(
                seconds=settings.CALL_RING_TIMEOUT_SECONDS
            ),
        )

        db.add(call)
        db.commit()
        db.refresh(call)

        return call

    except HTTPException:
        db.rollback()
        raise

    except IntegrityError as exc:
        db.rollback()

        raise LocalizedHTTPException(
            409,
            "call.active_conflict",
        ) from exc

    except Exception:
        db.rollback()
        raise

def _ring_call(
    db: Session,
    call_id: uuid.UUID,
    caller: User,
) -> Call:
    try:
        call = db.execute(
            select(Call)
            .where(Call.id == call_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

        if call.status != "initiated":
            raise LocalizedHTTPException(
                409,
                "call.start_failed",
            )

        # BIGNEXT-35: Recheck account eligibility
        # after the Redis reservation.
        caller = db.get(
            User,
            call.caller_id,
            populate_existing=True,
        )

        if caller is not None and getattr(caller, "blocked_at", None) is not None:
            raise HTTPException(
                status_code=403,
                detail="This account is blocked.",
            )

        if caller is None or getattr(caller, "deleted_at", None) is not None or not caller.is_active:
            raise LocalizedHTTPException(
                401,
                "call.caller_inactive",
            )

        if is_account_pending_deletion(caller) or is_account_deleted(caller):
            raise LocalizedHTTPException(
                403,
                "account_deletion.not_allowed",
            )

        if is_account_suspended(caller):
            raise LocalizedHTTPException(
                403,
                "auth.account_suspended",
            )

        host = db.get(
            Host,
            call.host_id,
            populate_existing=True,
        )

        if host is None or not host.is_active:
            raise LocalizedHTTPException(
                409,
                "call.host_unavailable",
            )

        host_user = db.get(
            User,
            host.user_id,
            populate_existing=True,
        )

        if (
            host_user is None
            or getattr(host_user, "blocked_at", None) is not None
            or not is_account_access_allowed(host_user)
        ):
            raise LocalizedHTTPException(
                409,
                "call.host_unavailable",
            )

        call.status = "ringing"

        payload = {
            "call_id": str(call.id),
            "caller_id": str(caller.id),
            "caller_name": caller.name,
            "caller_profile_image": caller.profile_picture,
            "call_type": call.call_type,
            "coins_per_minute": call.coins_per_minute,
            "status": "ringing",
            "created_at": call.created_at.isoformat(),
            "expires_at": call.expires_at.isoformat(),
            "host_id": str(host.id),
        }

        db.add(
            OutboxEvent(
                event_type="incoming_call",
                aggregate_id=call.id,
                payload=payload,
            )
        )

        db.commit()
        db.refresh(call)

        return call

    except Exception:
        db.rollback()
        raise


async def start_call(
    db: Session,
    caller: User,
    payload: StartCallRequest,
    presence: PresenceService,
):
    call = await run_in_threadpool(_prepare_call, db, caller, payload)
    call_id = call.id
    host_id = call.host_id

    try:
        await presence.reserve_host(db, host_id, call_id)
    except PresenceConflict as exc:
        await run_in_threadpool(_fail_call, db, call_id, "host_unavailable")
        raise LocalizedHTTPException(409, "call.host_unavailable") from exc
    except Exception as exc:
        await run_in_threadpool(_fail_call, db, call_id, "reservation_failed")
        raise LocalizedHTTPException(503, "host.availability_unavailable") from exc

    try:
        call = await run_in_threadpool(_ring_call, db, call_id, caller)
    except Exception as exc:
        # BIGNEXT-35: Preserve eligibility errors and release the reservation.
        failure_reason = (
            "host_unavailable"
            if isinstance(exc, HTTPException)
            else "notification_queue_failed"
        )
        try:
            await run_in_threadpool(_fail_call, db, call_id, failure_reason)
        finally:
            try:
                await presence.release_host_reservation(db, host_id, call_id)
            except Exception:
                pass

        if isinstance(exc, HTTPException):
            raise
        raise LocalizedHTTPException(500, "call.start_failed") from exc

    return {
        "success": True,
        "message": "Call initiated successfully",
        "data": {
            "call_id": call.id,
            "room_name": call.room_name,
            "host_id": call.host_id,
            "call_type": call.call_type,
            "status": call.status,
            "coins_per_minute": call.coins_per_minute,
            "created_at": call.created_at,
        },
    }


def _fail_call(db: Session, call_id: uuid.UUID, reason: str):
    call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one_or_none()
    if call and call.status == "initiated":
        call.status = "failed"
        call.failure_reason = reason
        db.commit()

def _host_for_user(
    db: Session, user_id: uuid.UUID, *, check_account: bool = True,
) -> Host:
    host = db.scalar(
        select(Host).where(Host.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if not host:
        raise LocalizedHTTPException(404, "host.profile_not_found")
    if not host.is_active:
        raise LocalizedHTTPException(400, "call.host_inactive")
    user = db.get(User, user_id, populate_existing=True)
    if getattr(user, "blocked_at", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="This account is blocked.",
        )
    if check_account:
        if user is None or not user.is_active:
            raise LocalizedHTTPException(403, "auth.account_inactive")
        if is_account_pending_deletion(user) or is_account_deleted(user):
            raise LocalizedHTTPException(403, "account_deletion.not_allowed")
        if is_account_suspended(user):
            raise LocalizedHTTPException(403, "auth.account_suspended")
    return host


def _transition_host_call(db: Session, user_id: uuid.UUID, call_id: uuid.UUID, action: str, reason: str | None = None):
    try:
        host = _host_for_user(db, user_id, check_account=(action == "accept"))
        call = db.execute(
            select(Call).where(Call.id == call_id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if call is None:
            raise LocalizedHTTPException(404, "call.not_found")
        if call.host_id != host.id:
            raise LocalizedHTTPException(403, "call.not_assigned")
        now = datetime.now(timezone.utc)
        if call.status != "ringing":
            raise LocalizedHTTPException(409, "call.not_ringing")
        if call.expires_at and call.expires_at <= now:
            raise LocalizedHTTPException(409, "call.expired")

        # BIGNEXT-35: Recheck both accounts before acceptance.
        if action == "accept":
            _host_for_user(db, user_id)
            caller = db.get(User, call.caller_id, populate_existing=True)
            if (
                caller is None
                or getattr(caller, "blocked_at", None) is not None
                or not is_account_access_allowed(caller)
            ):
                raise LocalizedHTTPException(409, "call.not_accepted")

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


async def _reset_missed_calls(presence: PresenceService, host_id) -> None:
    """The host answered (accepted or declined), so they are not away."""
    try:
        await presence.reset_missed_calls(host_id)
    except Exception:
        pass

async def accept_call(db: Session, user: User, call_id: uuid.UUID, presence: PresenceService):
    result = await run_in_threadpool(_transition_host_call, db, user.id, call_id, "accept")
    _, host_id, _, _, _, _ = result
    try:
        await presence.mark_host_busy(db, host_id, call_id)
    except Exception:
        # PostgreSQL is authoritative; timeout/reconciliation can repair Redis.
        pass
    await _reset_missed_calls(presence, host_id)
    return {"success": True, "message": "Call accepted successfully", "data": {"call_id": result[0], "status": result[3], "call_type": result[4], "room_name": result[5]}}

async def reject_call(db: Session, user: User, call_id: uuid.UUID, reason: str, presence: PresenceService):
    result = await run_in_threadpool(_transition_host_call, db, user.id, call_id, "reject", reason)
    try:
        await presence.release_host_reservation(db, result[1], call_id)
    except Exception:
        pass
    await _reset_missed_calls(presence, result[1])
    return {"success": True, "message": "Call rejected successfully", "data": {"call_id": result[0], "status": result[3]}}

def _incoming_calls(db: Session, user_id: uuid.UUID):
    host = _host_for_user(db, user_id)
    now = datetime.now(timezone.utc)
    # BIGNEXT-35: Exclude inactive and currently suspended callers.
    rows = db.execute(
        select(Call, User)
        .join(User, User.id == Call.caller_id)
        .where(
            Call.host_id == host.id,
            Call.status == "ringing",
            Call.expires_at > now,
            User.is_active.is_(True),
            User.blocked_at.is_(None),
            User.is_deletion_requested.is_(False),
            User.deleted_at.is_(None),
            or_(User.suspended_until.is_(None), User.suspended_until <= now),
        )
        .order_by(Call.created_at)
        .limit(100)
    ).all()
    return [{"call_id": c.id, "caller_id": u.id, "caller_name": u.name, "caller_profile_image": u.profile_picture, "call_type": c.call_type, "coins_per_minute": c.coins_per_minute, "status": c.status, "created_at": c.created_at, "expires_at": c.expires_at} for c, u in rows]

async def get_incoming_calls(db: Session, user: User):
    return {"success": True, "message": "Incoming calls retrieved successfully", "data": await run_in_threadpool(_incoming_calls, db, user.id)}

def _cancel_call(db: Session, caller_id: uuid.UUID, call_id: uuid.UUID):
    try:
        call = db.execute(select(Call).where(Call.id == call_id).with_for_update()).scalar_one_or_none()
        if call is None:
            raise LocalizedHTTPException(404, "call.not_found")
        if call.caller_id != caller_id:
            raise LocalizedHTTPException(403, "call.not_assigned")
        if call.status != "ringing":
            raise LocalizedHTTPException(409, "call.not_ringing")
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
            raise LocalizedHTTPException(404, "call.not_found") from exc
        call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
        if call is None:
            raise LocalizedHTTPException(404, "call.not_found")

        host = db.get(Host, call.host_id)
        if call.caller_id != user.id and (host is None or host.user_id != user.id):
            raise LocalizedHTTPException(403, "call.not_participant")

        # There is no administrator role/authorization dependency in this API.
        # Participants may only request a normal manual end; disconnect/failure
        # reasons are reserved for trusted internal lifecycle processing.
        if reason is not CallEndReason.USER_ENDED:
            raise LocalizedHTTPException(403, "call.reserved_termination_reason")

        if expire_reconnect_grace(db, call, datetime.now(timezone.utc)):
            result = (call.id, call.status, call.duration_seconds, call.ended_at, call.host_id)
            db.commit()
            return result
        if call.status == "ended":
            result = (call.id, call.status, call.duration_seconds, call.ended_at, call.host_id)
            db.rollback()
            return result
        if call.status != "accepted":
            raise LocalizedHTTPException(
                409,
                "call.invalid_end_state",
                message_params={
                    "status": call.status,
                },
            )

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

def _participant_for_call(
    db: Session,
    call_id: uuid.UUID,
    user: User,
):
    call = db.scalar(
        select(Call)
        .where(Call.id == call_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if call is None:
        raise LocalizedHTTPException(
            404,
            "call.not_found",
        )

    role = None
    host = None

    if call.caller_id == user.id:
        role = "caller"
    else:
        host = db.get(
            Host,
            call.host_id,
            populate_existing=True,
        )

        if host is not None and host.user_id == user.id:
            role = "host"

    if role is None:
        raise LocalizedHTTPException(
            403,
            "call.not_participant",
        )

    if expire_reconnect_grace(
        db,
        call,
        datetime.now(timezone.utc),
    ):
        db.commit()

    if (
        call.status != "accepted"
        or call.termination_requested_at is not None
    ):
        raise LocalizedHTTPException(
            409,
            "call.not_accepted",
        )

    # BIGNEXT-35: Recheck the requesting account.
    current_user = db.get(
        User,
        user.id,
        populate_existing=True,
    )

    if current_user is None or not current_user.is_active:
        raise LocalizedHTTPException(
            403,
            "auth.account_inactive",
        )

    if getattr(current_user, "blocked_at", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="This account is blocked.",
        )

    if is_account_pending_deletion(current_user) or is_account_deleted(current_user):
        raise LocalizedHTTPException(
            403,
            "account_deletion.not_allowed",
        )

    if is_account_suspended(current_user):
        raise LocalizedHTTPException(
            403,
            "auth.account_suspended",
        )

    # BIGNEXT-35: Recheck host profile eligibility.
    host = db.get(
        Host,
        call.host_id,
        populate_existing=True,
    )

    if host is None or not host.is_active:
        raise LocalizedHTTPException(
            409,
            "call.not_accepted",
        )

    if role == "host" and host.user_id != current_user.id:
        raise LocalizedHTTPException(
            403,
            "call.not_participant",
        )

    # BIGNEXT-35: Recheck the other participant.
    other_user_id = (
        host.user_id
        if role == "caller"
        else call.caller_id
    )

    other_user = db.get(
        User,
        other_user_id,
        populate_existing=True,
    )

    if (
        other_user is None
        or getattr(other_user, "blocked_at", None) is not None
        or not is_account_access_allowed(other_user)
    ):
        raise LocalizedHTTPException(
            409,
            "call.not_accepted",
        )

    if call.call_type not in {"audio", "video"}:
        raise LocalizedHTTPException(
            422,
            "call.invalid_media_type",
        )

    try:
        room_name = LiveKitService._validate_room_name(
            call.room_name
        )

    except ValueError as exc:
        raise LocalizedHTTPException(
            422,
            "call.invalid_room_name",
        ) from exc

    return {
        "call_id": call.id,
        "room_name": room_name,
        "call_type": call.call_type,
        "role": role,
        "identity": current_user.id,
        "participant_name": (
            current_user.name or str(current_user.id)
        ),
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
        raise LocalizedHTTPException(422, "call.invalid_participant_info") from exc
    except Exception as exc:
        # Do not expose SDK or signing details to API consumers.
        raise LocalizedHTTPException(503, "common.livekit_unavailable") from exc
    # LiveKit SDK v2 emits integer exp claims. Read the expiry from the freshly
    # signed token so the API timestamp matches the actual JWT lifetime.
    try:
        claims = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        expires_at = datetime.fromtimestamp(claims["exp"], tz=timezone.utc)
    except Exception as exc:
        raise LocalizedHTTPException(503, "common.livekit_unavailable") from exc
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
