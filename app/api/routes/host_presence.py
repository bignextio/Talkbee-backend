"""Authenticated host presence REST and WebSocket endpoints."""

import asyncio
import logging
import time
from collections import deque
from typing import Annotated, Literal, Union
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Path,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.dependencies import get_current_user, get_presence_service
from app.models.host import Host
from app.models.user import User
from app.schemas.host_presence import (
    HostAvailabilityRequest,
    HostAvailabilityResponse,
    HostPresenceData,
    HostPresenceResponse,
    HostWebSocketTicketData,
    HostWebSocketTicketResponse,
)
from app.services.presence_service import (
    PresenceConflict,
    PresenceService,
    PresenceStorageUnavailable,
)


logger = logging.getLogger(__name__)
router = APIRouter(tags=["Host Presence"])


class _HeartbeatEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["heartbeat"]


class _AvailabilityData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepting_calls: StrictBool


class _SetAvailabilityEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["set_availability"]
    data: _AvailabilityData


class _SetAwayEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: Literal["set_away"]


_ClientEvent = Annotated[
    Union[_HeartbeatEvent, _SetAvailabilityEvent, _SetAwayEvent],
    Field(discriminator="event"),
]
_CLIENT_EVENT_ADAPTER = TypeAdapter(_ClientEvent)
_MAX_MESSAGE_BYTES = 4096
_MAX_MESSAGES_PER_MINUTE = 30
_MAX_INVALID_MESSAGES = 3


def _owned_host(db: Session, user_id: UUID) -> Host:
    host = db.scalar(select(Host).where(Host.user_id == user_id))
    if host is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Host profile not found for this account",
        )
    if not host.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Host account is not active",
        )
    return host


def _active_host_ids(user_id: UUID) -> tuple[UUID, UUID]:
    """Load the authenticated user and active host in a worker thread."""
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            raise PermissionError("Account is not active")
        host = db.scalar(
            select(Host).where(
                Host.user_id == user_id,
                Host.is_active.is_(True),
            )
        )
        if host is None:
            raise PermissionError("Active host profile not found")
        return host.id, user.id


def _presence_data(value: dict) -> HostPresenceData:
    return HostPresenceData(
        status=value["status"],
        accepting_calls=value["accepting_calls"],
        current_call_id=value["current_call_id"],
    )


def _raise_presence_http_error(exc: Exception) -> None:
    if isinstance(exc, PresenceConflict):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, PresenceStorageUnavailable):
        raise HTTPException(
            status_code=503,
            detail="Host presence is temporarily unavailable",
        ) from exc
    raise exc


@router.post(
    "/api/v1/hosts/me/presence/ws-ticket",
    response_model=HostWebSocketTicketResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Host WebSocket Ticket",
    description="Issues a short-lived, single-use ticket for the active host account. Pass it as the `ticket` query parameter when opening `/api/v1/ws/host`; do not put a long-lived JWT in the WebSocket URL.",
    responses={201:{"description":"Single-use WebSocket ticket created."},401:{"description":"Authentication required."},403:{"description":"Host account is inactive."},404:{"description":"Host profile not found."},503:{"description":"Redis presence service is unavailable."}},
)
async def create_host_websocket_ticket(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
) -> HostWebSocketTicketResponse:
    """Issue a short-lived, single-use ticket for the host WebSocket."""
    await run_in_threadpool(_owned_host, db, current_user.id)
    try:
        ticket = await presence.create_websocket_ticket(current_user.id)
    except PresenceStorageUnavailable as exc:
        _raise_presence_http_error(exc)
    return HostWebSocketTicketResponse(
        data=HostWebSocketTicketData(
            ticket=ticket,
            expires_in=presence.ticket_ttl_seconds,
        )
    )


@router.get(
    "/api/v1/hosts/me/presence",
    response_model=HostPresenceResponse,
    summary="Get My Host Presence",
    description="Returns the authenticated active host's Redis presence state. `status` reflects connection/busy state; `accepting_calls` is the host's separate preference for receiving new calls.",
    responses={200:{"description":"Current host presence returned."},401:{"description":"Authentication required."},403:{"description":"Host account is inactive."},404:{"description":"Host profile not found."},503:{"description":"Redis presence service is unavailable."}},
)
async def get_my_host_presence(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
) -> HostPresenceResponse:
    """Return Redis-backed presence for the authenticated active host."""
    host = await run_in_threadpool(_owned_host, db, current_user.id)
    try:
        value = await presence.get_host_presence(host.id, user_id=current_user.id)
    except PresenceStorageUnavailable as exc:
        _raise_presence_http_error(exc)
    return HostPresenceResponse(data=_presence_data(value))


@router.patch(
    "/api/v1/hosts/me/availability",
    response_model=HostAvailabilityResponse,
    tags=["Host Presence"],
    summary="Set Host Accepting-Calls Preference",
    description="Sets whether the authenticated active host wants to receive new calls. This Redis preference is distinct from the host profile's database active flag; Redis requires a live WebSocket connection before availability can be enabled.",
    responses={200:{"description":"Accepting-calls preference updated."},401:{"description":"Authentication required."},403:{"description":"Host account is inactive."},404:{"description":"Host profile not found."},409:{"description":"Availability cannot be changed in the current busy state."},503:{"description":"Redis presence service is unavailable."}},
)
async def set_my_host_availability(
    request: HostAvailabilityRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
) -> HostAvailabilityResponse:
    """Change accepting-calls preference for the authenticated host."""
    host = await run_in_threadpool(_owned_host, db, current_user.id)
    try:
        value = await presence.set_host_availability(
            host.id,
            request.accepting_calls,
            user_id=current_user.id,
        )
    except (PresenceConflict, PresenceStorageUnavailable) as exc:
        _raise_presence_http_error(exc)
    return HostAvailabilityResponse(data=_presence_data(value))


async def _close_socket(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except RuntimeError:
        pass


async def _next_websocket_activity(
    websocket: WebSocket,
    pubsub,
    timeout: float,
):
    """Wait for a client message or a server event without blocking the loop."""
    client_task = asyncio.create_task(websocket.receive())
    event_task = asyncio.create_task(
        pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
    )
    tasks = {client_task, event_task}
    try:
        done, pending = await asyncio.wait(
            tasks,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            return None, None
        if client_task in done:
            return "client", client_task.result()
        return "server", event_task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/api/v1/ws/host")
async def host_presence_websocket(
    websocket: WebSocket,
    ticket: Annotated[str, Query(min_length=32, max_length=128, description="Short-lived, single-use ticket returned by POST /api/v1/hosts/me/presence/ws-ticket.")],
) -> None:
    """Authenticate once with a ticket and maintain this device's presence."""
    presence: PresenceService | None = getattr(
        websocket.app.state, "presence_service", None
    )
    if presence is None:
        await _close_socket(websocket, 1011, "Presence service unavailable")
        return

    try:
        user_id = await presence.consume_websocket_ticket(ticket)
    except PresenceStorageUnavailable:
        await _close_socket(websocket, 1011, "Presence service unavailable")
        return
    if user_id is None:
        await _close_socket(websocket, 4401, "Invalid or expired ticket")
        return

    try:
        host_id, user_id = await run_in_threadpool(_active_host_ids, user_id)
    except PermissionError:
        await _close_socket(websocket, 4403, "Active host account required")
        return
    except Exception as exc:
        logger.warning("Host presence authentication failed (%s)", type(exc).__name__)
        await _close_socket(websocket, 1011, "Unable to authenticate host")
        return

    connection_id = str(uuid4())
    pubsub = None
    registered = False
    try:
        await websocket.accept()
        logger.info("WebSocket connected: user_id=%s", user_id)
        pubsub = await presence.subscribe_host_events(host_id)
        current = await presence.register_connection(host_id, user_id, connection_id)
        registered = True
        await websocket.send_json(
            {"event": "presence_connected", "data": _presence_data(current).model_dump(mode="json")}
        )

        last_heartbeat = time.monotonic()
        message_times: deque[float] = deque()
        invalid_messages = 0

        while True:
            timeout = (
                settings.HOST_PRESENCE_HEARTBEAT_SECONDS
                + settings.HOST_PRESENCE_RECONNECT_GRACE_SECONDS
                - (time.monotonic() - last_heartbeat)
            )
            if timeout <= 0:
                await _close_socket(websocket, 1001, "Heartbeat timed out")
                break

            source, message = await _next_websocket_activity(
                websocket, pubsub, timeout
            )
            if source is None:
                await _close_socket(websocket, 1001, "Heartbeat timed out")
                break
            if source == "server":
                if message and isinstance(message.get("data"), str):
                    try:
                        await websocket.send_text(message["data"])
                    except WebSocketDisconnect:
                        break
                continue

            if message.get("type") == "websocket.disconnect":
                break
            raw_message = message.get("text")
            if raw_message is None:
                raw_bytes = message.get("bytes") or b""
                if len(raw_bytes) > _MAX_MESSAGE_BYTES:
                    await _close_socket(websocket, 1009, "Message too large")
                    break
                invalid_messages += 1
                await websocket.send_json(
                    {"event": "error", "data": {"code": "invalid_message"}}
                )
                if invalid_messages >= _MAX_INVALID_MESSAGES:
                    await _close_socket(websocket, 1008, "Invalid messages")
                    break
                continue
            if len(raw_message.encode("utf-8")) > _MAX_MESSAGE_BYTES:
                await _close_socket(websocket, 1009, "Message too large")
                break

            now = time.monotonic()
            while message_times and now - message_times[0] >= 60:
                message_times.popleft()
            message_times.append(now)
            if len(message_times) > _MAX_MESSAGES_PER_MINUTE:
                await _close_socket(websocket, 1008, "Message rate exceeded")
                break

            try:
                client_event = _CLIENT_EVENT_ADAPTER.validate_json(raw_message)
            except ValidationError:
                invalid_messages += 1
                await websocket.send_json(
                    {"event": "error", "data": {"code": "invalid_message"}}
                )
                if invalid_messages >= _MAX_INVALID_MESSAGES:
                    await _close_socket(websocket, 1008, "Invalid messages")
                    break
                continue

            if isinstance(client_event, _HeartbeatEvent):
                try:
                    value = await presence.heartbeat(host_id, connection_id)
                except PresenceConflict:
                    await _close_socket(websocket, 1001, "Connection expired")
                    break
                last_heartbeat = time.monotonic()
                await websocket.send_json(
                    {
                        "event": "heartbeat_ack",
                        "data": {"status": value["status"]},
                    }
                )
            else:
                try:
                    active_host_id, _ = await run_in_threadpool(
                        _active_host_ids, user_id
                    )
                    if active_host_id != host_id:
                        raise PermissionError("Host profile changed")
                    if isinstance(client_event, _SetAwayEvent):
                        await presence.set_host_away(host_id, user_id=user_id)
                    else:
                        await presence.set_host_availability(
                            host_id,
                            client_event.data.accepting_calls,
                            user_id=user_id,
                        )
                except PermissionError:
                    await websocket.send_json(
                        {"event": "error", "data": {"code": "host_inactive"}}
                    )
                except PresenceConflict as exc:
                    await websocket.send_json(
                        {
                            "event": "error",
                            "data": {"code": "availability_conflict", "message": str(exc)},
                        }
                    )
                except PresenceStorageUnavailable:
                    await websocket.send_json(
                        {"event": "error", "data": {"code": "presence_unavailable"}}
                    )
    except WebSocketDisconnect:
        pass
    except PresenceStorageUnavailable:
        await _close_socket(websocket, 1011, "Presence service unavailable")
    except Exception as exc:
        logger.warning("Host presence WebSocket ended (%s)", type(exc).__name__)
        await _close_socket(websocket, 1011, "Presence connection failed")
    finally:
        logger.info("WebSocket disconnected: user_id=%s", user_id)
        if pubsub is not None:
            try:
                await pubsub.unsubscribe()
                await pubsub.aclose()
            except Exception:
                pass
        if registered:
            try:
                await presence.unregister_connection(host_id, connection_id)
            except PresenceStorageUnavailable as exc:
                logger.warning("Presence unregister failed (%s)", type(exc).__name__)
