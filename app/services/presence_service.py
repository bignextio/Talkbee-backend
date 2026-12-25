"""Redis-backed host presence, WebSocket tickets, and call reservations."""

import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.call import Call


PRESENCE_KEY_PREFIX = "talkbee:presence:host:"
CONNECTION_KEY_PREFIX = "talkbee:presence:connection:"
# Connection IDs are global keys, so the push connection embeds the host ID.
PUSH_CONNECTION_PREFIX = "push-"
MISSED_CALLS_KEY_PREFIX = "talkbee:presence:missed:"
TICKET_KEY_PREFIX = "talkbee:presence:ws-ticket:"
EVENT_KEY_SUFFIX = ":events"


class PresenceError(Exception):
    """Base class for safe errors returned by presence operations."""


class PresenceStorageUnavailable(PresenceError):
    """Redis is unavailable or rejected a presence operation."""


class PresenceConflict(PresenceError):
    """The requested state conflicts with current host or call state."""

    def __init__(
        self,
        message: str,
        *,
        message_key: str = "presence.conflict",
        message_params: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.message_key = message_key
        self.message_params = message_params or {}


class PresenceForbidden(PresenceError):
    """The requested operation is not allowed for the authenticated host."""


_PRESENCE_SCRIPT = r"""
local base = KEYS[1]
local connections = KEYS[2]
local connection_key = KEYS[3]
local reservation = KEYS[4]
local operation = ARGV[1]
local host_id = ARGV[2]
local user_id = ARGV[3]
local connection_id = ARGV[4]
local connection_ttl = tonumber(ARGV[5])
local accepting = ARGV[6]
local now = ARGV[7]
local reservation_ttl = tonumber(ARGV[8])
local call_id = ARGV[9]
local connection_prefix = ARGV[10]
local removed = 0

-- Availability reads must not create Redis records for offline hosts.
if operation == 'availability_read' and redis.call('EXISTS', base) == 0 then
    return {0, 'offline', '0', '', 0, 0}
end

redis.call('HSETNX', base, 'host_id', host_id)
redis.call('HSETNX', base, 'accepting_calls', '0')
redis.call('HSETNX', base, 'away', '0')
redis.call('HSETNX', base, 'current_call_id', '')
if user_id ~= '' then redis.call('HSET', base, 'user_id', user_id) end

local members = redis.call('SMEMBERS', connections)
for _, member in ipairs(members) do
    if redis.call('EXISTS', connection_prefix .. member) == 0 then
        redis.call('SREM', connections, member)
        removed = removed + 1
    end
end

local result = 1
if operation == 'register' then
    redis.call('SET', connection_key, cjson.encode({
        host_id = host_id, user_id = user_id, connection_id = connection_id
    }), 'EX', connection_ttl)
    redis.call('SADD', connections, connection_id)
elseif operation == 'heartbeat' then
    if redis.call('SISMEMBER', connections, connection_id) == 0
        or redis.call('EXISTS', connection_key) == 0 then
        result = 5
    else
        redis.call('EXPIRE', connection_key, connection_ttl)
    end
elseif operation == 'unregister' then
    redis.call('DEL', connection_key)
    redis.call('SREM', connections, connection_id)
elseif operation == 'availability' then
    if redis.call('SCARD', connections) == 0 then
        result = 3
    elseif (redis.call('HGET', base, 'current_call_id') or '') ~= ''
        or redis.call('EXISTS', reservation) == 1 then
        if accepting == '0' then
            redis.call('HSET', base, 'accepting_calls', accepting)
        else
            result = 2
        end
    else
        redis.call('HSET', base, 'accepting_calls', accepting)
        redis.call('HSET', base, 'away', '0')
    end
elseif operation == 'away' then
    if redis.call('SCARD', connections) == 0 then
        result = 3
    elseif (redis.call('HGET', base, 'current_call_id') or '') ~= ''
        or redis.call('EXISTS', reservation) == 1 then
        result = 2
    else
        redis.call('HSET', base, 'away', '1')
    end
elseif operation == 'reserve' then
    if redis.call('SCARD', connections) == 0
        or redis.call('HGET', base, 'accepting_calls') ~= '1'
        or redis.call('HGET', base, 'away') == '1'
        or (redis.call('HGET', base, 'current_call_id') or '') ~= ''
        or redis.call('EXISTS', reservation) == 1 then
        result = 2
    else
        redis.call('SET', reservation, call_id, 'EX', reservation_ttl)
    end
elseif operation == 'release_reservation' then
    if redis.call('GET', reservation) ~= call_id then
        result = 4
    else
        redis.call('DEL', reservation)
    end
elseif operation == 'mark_busy' then
    local reserved_call_id = redis.call('GET', reservation) or ''
    local current = redis.call('HGET', base, 'current_call_id') or ''
    if current == call_id then
        -- Idempotent retry after an accepted call was already promoted.
    elseif reserved_call_id == call_id or (reserved_call_id == '' and current == '') then
        redis.call('DEL', reservation)
        redis.call('HSET', base, 'current_call_id', call_id)
    else
        result = 4
    end
elseif operation == 'release_busy' then
    if (redis.call('HGET', base, 'current_call_id') or '') ~= call_id then
        result = 4
    else
        redis.call('HDEL', base, 'current_call_id')
    end
elseif operation ~= 'refresh' and operation ~= 'availability_read' then
    return redis.error_reply('unknown presence operation')
end

members = redis.call('SMEMBERS', connections)
for _, member in ipairs(members) do
    if redis.call('EXISTS', connection_prefix .. member) == 0 then
        redis.call('SREM', connections, member)
        removed = removed + 1
    end
end

local count = redis.call('SCARD', connections)
local current_call_id = redis.call('HGET', base, 'current_call_id') or ''
local reservation_call_id = redis.call('GET', reservation) or ''
local accepting_calls = redis.call('HGET', base, 'accepting_calls') or '0'
local status = 'offline'
if count > 0 then
    if current_call_id ~= '' or reservation_call_id ~= '' then
        status = 'busy'
    elseif redis.call('HGET', base, 'away') == '1' then
        status = 'away'
    elseif accepting_calls == '1' then
        status = 'available'
    else
        status = 'online'
    end
end
redis.call('HSET', base,
    'host_id', host_id,
    'status', status,
    'updated_at', now)
return {result, status, accepting_calls, current_call_id, count, removed}
"""

_CONSUME_TICKET_SCRIPT = """
local value = redis.call('GET', KEYS[1])
if not value then return false end
redis.call('DEL', KEYS[1])
return value
"""


class PresenceService:
    """Own presence operations over one application-scoped Redis client."""

    def __init__(
        self,
        redis: Redis,
        *,
        heartbeat_seconds: int | None = None,
        ttl_seconds: int | None = None,
        reconnect_grace_seconds: int | None = None,
        reservation_ttl_seconds: int | None = None,
        ticket_ttl_seconds: int | None = None,
    ) -> None:
        self.redis = redis
        self.heartbeat_seconds = (
            heartbeat_seconds or settings.HOST_PRESENCE_HEARTBEAT_SECONDS
        )
        self.ttl_seconds = ttl_seconds or settings.HOST_PRESENCE_TTL_SECONDS
        self.reconnect_grace_seconds = (
            reconnect_grace_seconds
            if reconnect_grace_seconds is not None
            else settings.HOST_PRESENCE_RECONNECT_GRACE_SECONDS
        )
        self.reservation_ttl_seconds = (
            reservation_ttl_seconds
            or settings.HOST_PRESENCE_RESERVATION_TTL_SECONDS
        )
        self.ticket_ttl_seconds = (
            ticket_ttl_seconds or settings.HOST_PRESENCE_WS_TICKET_TTL_SECONDS
        )
        self._logger = logging.getLogger(__name__)

    @staticmethod
    def _keys(host_id: UUID | str) -> tuple[str, str, str]:
        host_id = str(host_id)
        base = f"{PRESENCE_KEY_PREFIX}{host_id}"
        return (
            base,
            f"{base}:connections",
            f"talkbee:presence:reservation:{host_id}",
        )

    async def _operate(
        self,
        operation: str,
        host_id: UUID | str,
        *,
        user_id: UUID | str | None = None,
        connection_id: str = "",
        accepting_calls: bool | None = None,
        call_id: UUID | str = "",
        connection_ttl: int | None = None,
    ) -> dict[str, Any]:
        base, connections, reservation = self._keys(host_id)
        connection_key = (
            f"{CONNECTION_KEY_PREFIX}{connection_id}"
            if connection_id
            else f"{CONNECTION_KEY_PREFIX}_unused"
        )
        args = [
            operation,
            str(host_id),
            str(user_id) if user_id is not None else "",
            connection_id,
            connection_ttl or self.ttl_seconds,
            "1" if accepting_calls else "0",
            datetime.now(timezone.utc).isoformat(),
            self.reservation_ttl_seconds,
            str(call_id),
            CONNECTION_KEY_PREFIX,
        ]
        try:
            result = await self.redis.eval(
                _PRESENCE_SCRIPT,
                4,
                base,
                connections,
                connection_key,
                reservation,
                *args,
            )
        except RedisError as exc:
            self._logger.warning(
                "Presence Redis operation failed operation=%s host_id=%s error=%s",
                operation, host_id, type(exc).__name__,
            )
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        return {
            "code": int(result[0]),
            "status": str(result[1]),
            "accepting_calls": str(result[2]) == "1",
            "current_call_id": str(result[3]) or None,
            "connection_count": int(result[4]),
            "expired_connections_removed": int(result[5]),
        }

    @staticmethod
    def _check_result(result: dict[str, Any], operation: str) -> None:
        if result["code"] == 3:
            raise PresenceConflict(
                "Host must have an active WebSocket connection",
                message_key="presence.active_connection_required",
            )
        if result["code"] == 2:
            raise PresenceConflict(
                "Host is busy or unavailable",
                message_key="presence.host_busy_or_unavailable",
            )
        if result["code"] == 4:
            raise PresenceConflict(
                f"Call does not own the host {operation}",
                message_key="presence.operation_not_owned",
                message_params={"operation": operation},
            )
        if result["code"] == 5:
            raise PresenceConflict(
                "WebSocket connection has expired",
                message_key="presence.connection_expired",
            )

    async def create_websocket_ticket(
        self,
        user_id: UUID | str,
        *,
        tokens_invalidated_at: datetime | None,
    ) -> str:
        """Create a cryptographically random, short-lived, single-use ticket."""
        import secrets

        for _ in range(3):
            ticket = secrets.token_urlsafe(32)
            try:
                created = await self.redis.set(
                    f"{TICKET_KEY_PREFIX}{ticket}",
                    json.dumps({
                        "user_id": str(user_id),
                        "tokens_invalidated_at": (
                            tokens_invalidated_at.isoformat()
                            if tokens_invalidated_at is not None
                            else None
                        ),
                    }),
                    ex=self.ticket_ttl_seconds,
                    nx=True,
                )
            except RedisError as exc:
                raise PresenceStorageUnavailable(
                    "Presence storage is temporarily unavailable"
                ) from exc
            if created:
                return ticket
        raise PresenceStorageUnavailable("Unable to issue a WebSocket ticket")

    async def consume_websocket_ticket(
        self,
        ticket: str,
    ) -> tuple[UUID, datetime | None] | None:
        """Atomically consume a ticket, making reuse and expiration fail."""
        try:
            user_id = await self.redis.eval(
                _CONSUME_TICKET_SCRIPT,
                1,
                f"{TICKET_KEY_PREFIX}{ticket}",
            )
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        if not user_id:
            return None
        try:
            payload = json.loads(user_id)

            if not isinstance(payload, dict):
                return None

            if set(payload) != {
                "user_id",
                "tokens_invalidated_at",
            }:
                return None

            cutoff = payload["tokens_invalidated_at"]

            if cutoff is not None:
                cutoff = datetime.fromisoformat(cutoff)

                if cutoff.utcoffset() is None:
                    return None

            return UUID(payload["user_id"]), cutoff

        except (ValueError, TypeError, AttributeError):
            return None

    async def register_connection(
        self,
        host_id: UUID | str,
        user_id: UUID | str,
        connection_id: str,
    ) -> dict[str, Any]:
        """Register one device connection with its own Redis TTL."""
        result = await self._operate(
            "register",
            host_id,
            user_id=user_id,
            connection_id=connection_id,
        )
        await self._publish_presence_update(
            host_id,
            self._public_presence(result),
        )
        self._logger.info(
            "Host presence connection registered host_id=%s connection_count=%d status=%s ttl_seconds=%d",
            host_id, result["connection_count"], result["status"], self.ttl_seconds,
        )
        return result

    async def heartbeat(
        self,
        host_id: UUID | str,
        connection_id: str,
    ) -> dict[str, Any]:
        """Renew only the TTL belonging to this connection ID."""
        result = await self._operate(
            "heartbeat", host_id, connection_id=connection_id
        )
        self._check_result(result, "heartbeat")
        self._logger.debug(
            "Host presence heartbeat refreshed host_id=%s connection_id=%s status=%s ttl_seconds=%d",
            host_id, connection_id, result["status"], self.ttl_seconds,
        )
        return result

    async def unregister_connection(
        self,
        host_id: UUID | str,
        connection_id: str,
    ) -> dict[str, Any]:
        """Remove one device without affecting a host's other connections."""
        result = await self._operate(
            "unregister", host_id, connection_id=connection_id
        )
        self._logger.info(
            "Host presence connection removed host_id=%s connection_count=%d status=%s",
            host_id, result["connection_count"], result["status"],
        )
        await self._publish_presence_update(host_id, self._public_presence(result))
        return result

    @staticmethod
    def push_connection_id(host_id: UUID | str) -> str:
        """The connection that keeps a host reachable by push while the app is closed."""
        return f"{PUSH_CONNECTION_PREFIX}{host_id}"

    async def register_push_presence(
        self,
        host_id: UUID | str,
        user_id: UUID | str,
    ) -> dict[str, Any]:
        """Keep an accepting host available without an open app, for a long TTL.

        Calls then reach the host through a push notification. Renewed each
        time the app registers its push token.
        """
        result = await self._operate(
            "register",
            host_id,
            user_id=user_id,
            connection_id=self.push_connection_id(host_id),
            connection_ttl=settings.HOST_PUSH_PRESENCE_TTL_SECONDS,
        )
        await self._publish_presence_update(host_id, self._public_presence(result))
        self._logger.info(
            "Host push presence registered host_id=%s status=%s", host_id, result["status"]
        )
        return result

    async def unregister_push_presence(self, host_id: UUID | str) -> dict[str, Any]:
        """Stop reaching the host while the app is closed."""
        result = await self._operate(
            "unregister", host_id, connection_id=self.push_connection_id(host_id)
        )
        await self._publish_presence_update(host_id, self._public_presence(result))
        self._logger.info(
            "Host push presence removed host_id=%s status=%s", host_id, result["status"]
        )
        return result

    async def live_connection_count(self, host_id: UUID | str) -> int:
        """Open app connections (WebSockets) of a host, not counting push."""
        _, connections, _ = self._keys(host_id)
        try:
            members = await self.redis.smembers(connections)
            count = 0
            for member in members:
                member = member.decode() if isinstance(member, bytes) else str(member)
                if member.startswith(PUSH_CONNECTION_PREFIX):
                    continue
                if await self.redis.exists(f"{CONNECTION_KEY_PREFIX}{member}"):
                    count += 1
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        return count

    async def record_missed_call(self, host_id: UUID | str) -> int:
        """Count unanswered calls in a row; returns the new streak."""
        key = f"{MISSED_CALLS_KEY_PREFIX}{host_id}"
        try:
            streak = int(await self.redis.incr(key))
            await self.redis.expire(key, 7 * 24 * 3600)
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        return streak

    async def reset_missed_calls(self, host_id: UUID | str) -> None:
        try:
            await self.redis.delete(f"{MISSED_CALLS_KEY_PREFIX}{host_id}")
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc

    async def get_host_presence(
        self,
        host_id: UUID | str,
        *,
        user_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Return current status after atomically removing expired connections."""
        result = await self._operate("refresh", host_id, user_id=user_id)
        return self._public_presence(result)

    async def get_host_availability(self, host_ids: list[UUID]) -> dict[UUID, str]:
        """What a caller should see for each connected host, in one Redis pipeline.

        The existing Lua operation prunes expired connection keys and derives
        status from live connections, accepting_calls, away, reservation and
        current_call_id. Returns, for hosts with a live connection only:

        - ``available``: connected, accepting calls and free.
        - ``in_call``: on a call right now.
        - ``busy``: another caller is ringing them (reserved, no call yet).
        - ``away``: connected but marked away.
        - ``not_accepting``: connected but has calls turned off.

        Offline hosts are left out.
        """
        unique_ids = list(dict.fromkeys(host_ids))
        if not unique_ids:
            return {}
        try:
            pipeline = self.redis.pipeline(transaction=False)
            for host_id in unique_ids:
                base, connections, reservation = self._keys(host_id)
                unused_connection_key = f"{CONNECTION_KEY_PREFIX}_unused"
                args = [
                    "availability_read", str(host_id), "", "", self.ttl_seconds,
                    "0", datetime.now(timezone.utc).isoformat(),
                    self.reservation_ttl_seconds, "", CONNECTION_KEY_PREFIX,
                ]
                pipeline.eval(
                    _PRESENCE_SCRIPT, 4, base, connections,
                    unused_connection_key, reservation, *args,
                )
            results = await pipeline.execute()
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc

        states: dict[UUID, str] = {}
        for host_id, result in zip(unique_ids, results, strict=True):
            if int(result[0]) != 1 or int(result[4]) <= 0:
                continue
            status = str(result[1])
            if status == "busy":
                states[host_id] = "in_call" if str(result[3]) else "busy"
            elif status == "available" and str(result[2]) == "1" and not str(result[3]):
                states[host_id] = "available"
            elif status == "away":
                states[host_id] = "away"
            elif status in {"online", "available"}:
                states[host_id] = "not_accepting"
        self._logger.debug(
            "Host availability Redis read candidates=%d connected=%d",
            len(unique_ids), len(states),
        )
        return states

    async def get_available_host_ids(self, host_ids: list[UUID]) -> set[UUID]:
        """Hosts that are connected, accepting calls and free right now."""
        states = await self.get_host_availability(host_ids)
        return {host_id for host_id, state in states.items() if state == "available"}

    async def set_host_availability(
        self,
        host_id: UUID | str,
        accepting_calls: bool,
        *,
        user_id: UUID | str,
    ) -> dict[str, Any]:
        """Set a host's call preference without overriding a busy state."""
        result = await self._operate(
            "availability",
            host_id,
            user_id=user_id,
            accepting_calls=accepting_calls,
        )
        self._check_result(result, "availability")
        await self._publish_presence_update(host_id, self._public_presence(result))
        return self._public_presence(result)

    async def set_host_away(
        self,
        host_id: UUID | str,
        *,
        user_id: UUID | str,
    ) -> dict[str, Any]:
        """Mark a connected, non-busy host temporarily unavailable."""
        result = await self._operate("away", host_id, user_id=user_id)
        self._check_result(result, "away status")
        await self._publish_presence_update(host_id, self._public_presence(result))
        return self._public_presence(result)

    async def reserve_host(
        self,
        db: Session,
        host_id: UUID | str,
        call_id: UUID | str,
    ) -> bool:
        """Atomically reserve an available host for a persisted pending call."""
        await self._validate_call_state(
            db, host_id, call_id, {"initiated", "ringing"}
        )
        result = await self._operate("reserve", host_id, call_id=call_id)
        self._check_result(result, "reservation")
        if result["code"] != 1:
            raise PresenceConflict(
                "Host could not be reserved",
                message_key="presence.reservation_failed",
            )
        await self._publish_presence_update(host_id, self._public_presence(result))
        return True

    async def mark_host_busy(
        self,
        db: Session,
        host_id: UUID | str,
        call_id: UUID | str,
    ) -> dict[str, Any]:
        """Promote a matching reservation after PostgreSQL accepts the call."""
        await self._validate_call_state(db, host_id, call_id, {"accepted"})
        result = await self._operate("mark_busy", host_id, call_id=call_id)
        self._check_result(result, "reservation")
        if result["code"] != 1:
            raise PresenceConflict(
                "Host reservation does not match this call",
                message_key="presence.reservation_mismatch",
            )
        await self._publish_presence_update(host_id, self._public_presence(result))
        return self._public_presence(result)

    async def release_host_reservation(
        self,
        db: Session,
        host_id: UUID | str,
        call_id: UUID | str,
    ) -> bool:
        """Release only this call's reservation after a terminal DB state."""
        await self._validate_call_state(
            db, host_id, call_id, {"rejected", "cancelled", "failed"}
        )
        result = await self._operate(
            "release_reservation", host_id, call_id=call_id
        )
        if result["code"] == 4:
            return False
        self._check_result(result, "reservation")
        if result["code"] != 1:
            return False
        await self._publish_presence_update(host_id, self._public_presence(result))
        return True

    async def release_host_busy(
        self,
        db: Session,
        host_id: UUID | str,
        call_id: UUID | str,
    ) -> bool:
        """Release busy state only after PostgreSQL marks the call terminal."""
        await self._validate_call_state(db, host_id, call_id, {"ended", "failed"})
        result = await self._operate("release_busy", host_id, call_id=call_id)
        if result["code"] == 4:
            return False
        self._check_result(result, "busy state")
        if result["code"] != 1:
            return False
        await self._publish_presence_update(host_id, self._public_presence(result))
        return True

    async def cleanup_expired_connections(self) -> int:
        """Prune expired IDs from every host connection set."""
        removed = 0
        pattern = f"{PRESENCE_KEY_PREFIX}*:connections"
        try:
            async for key in self.redis.scan_iter(match=pattern, count=100):
                key = str(key)
                host_id = key[len(PRESENCE_KEY_PREFIX) : -len(":connections")]
                base, _, _ = self._keys(host_id)
                previous_status = await self.redis.hget(base, "status")
                result = await self._operate("refresh", host_id)
                removed += result["expired_connections_removed"]
                if result["expired_connections_removed"]:
                    self._logger.info(
                        "Expired host presence connections pruned host_id=%s count=%d status=%s",
                        host_id, result["expired_connections_removed"], result["status"],
                    )
                if previous_status != result["status"]:
                    await self._publish_presence_update(
                        host_id, self._public_presence(result)
                    )
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        if removed:
            self._logger.info("Presence cleanup removed expired connections count=%d", removed)
        return removed

    async def cleanup_loop(self) -> None:
        """Periodically detect TTL expiration and transition empty hosts offline."""
        import asyncio
        interval = max(1, min(self.heartbeat_seconds, self.ttl_seconds // 2))
        while True:
            try:
                await self.cleanup_expired_connections()
            except PresenceStorageUnavailable as exc:
                self._logger.warning(
                    "Presence cleanup failed (%s)", type(exc).__name__
                )
            await asyncio.sleep(interval)

    async def publish_host_event(
        self,
        host_id: UUID | str,
        event: str,
        data: dict[str, Any],
    ) -> None:
        """Publish a host-scoped server event to active WebSocket workers."""
        if event not in {"presence_updated", "incoming_call", "call_ended", "call_cancelled", "call_timeout", "call.insufficient_balance"}:
            raise ValueError("Unsupported host presence event")
        try:
            await self.redis.publish(
                f"{PRESENCE_KEY_PREFIX}{host_id}{EVENT_KEY_SUFFIX}",
                json.dumps({"event": event, "data": data}, default=str),
            )
        except RedisError as exc:
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc

    async def _publish_presence_update(
        self,
        host_id: UUID | str,
        data: dict[str, Any],
    ) -> None:
        """Broadcast state best-effort after the atomic Redis write succeeds."""
        try:
            await self.publish_host_event(host_id, "presence_updated", data)
        except PresenceStorageUnavailable as exc:
            self._logger.warning(
                "Presence event publish failed (%s)", type(exc).__name__
            )

    async def subscribe_host_events(self, host_id: UUID | str):
        """Open a Pub/Sub subscription using the shared connection pool."""
        pubsub = self.redis.pubsub()
        try:
            await pubsub.subscribe(
                f"{PRESENCE_KEY_PREFIX}{host_id}{EVENT_KEY_SUFFIX}"
            )
        except RedisError as exc:
            await pubsub.aclose()
            raise PresenceStorageUnavailable(
                "Presence storage is temporarily unavailable"
            ) from exc
        return pubsub

    async def _validate_call_state(
        self,
        db: Session,
        host_id: UUID | str,
        call_id: UUID | str,
        allowed_states: set[str],
    ) -> None:
        """Use PostgreSQL call state as the authority for reservation changes."""

        def validate() -> None:
            try:
                parsed_call_id = UUID(str(call_id))
                parsed_host_id = UUID(str(host_id))
            except ValueError as exc:
                raise PresenceConflict(
                    "Invalid call or host identifier",
                    message_key="presence.invalid_identifier",
                ) from exc
            call = db.get(Call, parsed_call_id)
            if call is None or call.host_id != parsed_host_id:
                raise PresenceConflict(
                    "Call does not belong to this host",
                    message_key="presence.call_host_mismatch",
                )
            from app.models.host import Host

            host = db.get(Host, parsed_host_id)
            if host is None or not host.is_active:
                raise PresenceConflict(
                    "Host account is not active",
                    message_key="host.account_inactive",
                )
            if call.status not in allowed_states:
                raise PresenceConflict(
                    f"Call state {call.status!r} does not allow this operation",
                    message_key="presence.invalid_call_state",
                    message_params={"status": call.status},
                )

        await run_in_threadpool(validate)

    @staticmethod
    def _public_presence(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": result["status"],
            "accepting_calls": result["accepting_calls"],
            "current_call_id": result["current_call_id"],
        }
