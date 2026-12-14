"""Application wrapper for LiveKit tokens and room management."""

from datetime import timedelta
from typing import Any
from uuid import UUID

from livekit import api

from app.core.config import settings


class LiveKitService:
    """Reusable asynchronous LiveKit server client."""

    def __init__(self) -> None:
        missing = [
            key
            for key, value in (
                ("LIVEKIT_URL", settings.LIVEKIT_URL),
                ("LIVEKIT_API_KEY", settings.LIVEKIT_API_KEY),
                ("LIVEKIT_API_SECRET", settings.LIVEKIT_API_SECRET),
            )
            if not value.strip()
        ]
        if missing:
            raise RuntimeError(
                "LiveKit configuration is missing: " + ", ".join(missing)
            )
        self._client = api.LiveKitAPI(
            url=settings.LIVEKIT_URL,
            api_key=settings.LIVEKIT_API_KEY,
            api_secret=settings.LIVEKIT_API_SECRET,
        )

    @staticmethod
    def _validate_room_name(room_name: str) -> str:
        if not isinstance(room_name, str) or not room_name.strip():
            raise ValueError("room_name must be a non-empty string")
        if len(room_name) > 255:
            raise ValueError("room_name must be at most 255 characters")
        return room_name.strip()

    @staticmethod
    def _sign_participant_token(
        identity: str,
        participant_name: str,
        ttl: timedelta,
        grants: api.VideoGrants,
    ) -> str:
        """Sign grants with the one configured LiveKit credential pair."""
        return (
            api.AccessToken(
                api_key=settings.LIVEKIT_API_KEY,
                api_secret=settings.LIVEKIT_API_SECRET,
            )
            .with_identity(identity)
            .with_name(participant_name)
            .with_ttl(ttl)
            .with_grants(grants)
            .to_jwt()
        )

    def generate_token(
        self,
        room_name: str,
        user_id: str,
        participant_name: str,
        can_publish: bool = True,
    ) -> str:
        """Create a room-scoped participant token valid for one hour."""
        room_name = self._validate_room_name(room_name)
        try:
            identity = str(UUID(str(user_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("user_id must be a valid UUID") from exc
        if not isinstance(participant_name, str) or not participant_name.strip():
            raise ValueError("participant_name must be a non-empty string")
        if len(participant_name.strip()) > 128:
            raise ValueError("participant_name must be at most 128 characters")

        return self._sign_participant_token(
            identity,
            participant_name.strip(),
            timedelta(hours=1),
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=can_publish,
                can_subscribe=True,
                can_publish_data=can_publish,
            ),
        )

    def generate_participant_token(
        self,
        room_name: str,
        participant_identity: str,
        participant_name: str,
        call_type: str,
        ttl_seconds: int,
    ) -> str:
        """Create a short-lived call-scoped token with media-specific grants."""
        room_name = self._validate_room_name(room_name)
        try:
            identity = str(UUID(str(participant_identity)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("participant_identity must be a valid UUID") from exc
        if call_type not in {"audio", "video"}:
            raise ValueError("call_type must be 'audio' or 'video'")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a positive integer")
        if not isinstance(participant_name, str) or not participant_name.strip():
            participant_name = identity
        participant_name = participant_name.strip()[:128]

        sources = ["microphone"]
        if call_type == "video":
            sources.append("camera")
        return self._sign_participant_token(
            identity,
            participant_name,
            timedelta(seconds=ttl_seconds),
            api.VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_publish=True,
                    can_subscribe=True,
                    can_publish_data=False,
                    can_publish_sources=sources,
                    room_admin=False,
                    room_create=False,
                    room_list=False,
                    room_record=False,
            ),
        )

    @staticmethod
    def _error_code(error: Exception) -> str:
        code = getattr(error, "code", "")
        return str(getattr(code, "name", code)).upper()

    async def create_room(
        self,
        room_name: str,
        max_participants: int = 2,
    ) -> dict[str, Any]:
        """Create a room idempotently and return its information."""
        room_name = self._validate_room_name(room_name)
        if isinstance(max_participants, bool) or not isinstance(max_participants, int):
            raise ValueError("max_participants must be a positive integer")
        if max_participants < 1:
            raise ValueError("max_participants must be a positive integer")

        request = api.CreateRoomRequest(
            name=room_name,
            max_participants=max_participants,
        )
        try:
            room = await self._client.room.create_room(request)
        except Exception as exc:
            # A prior request, or a concurrent request, may already have created it.
            if self._error_code(exc) not in {"ALREADY_EXISTS", "ALREADYEXISTS"}:
                raise
            existing = await self._find_room(room_name)
            if existing is None:
                raise
            room = existing
        return self._room_dict(room)

    async def _find_room(self, room_name: str) -> Any | None:
        response = await self._client.room.list_rooms(
            api.ListRoomsRequest(names=[room_name])
        )
        return next(
            (room for room in response.rooms if room.name == room_name), None
        )

    @staticmethod
    def _room_dict(room: Any) -> dict[str, Any]:
        return {
            "name": room.name,
            "num_participants": room.num_participants,
            "max_participants": room.max_participants,
            "creation_time": getattr(room, "creation_time", None),
            "metadata": getattr(room, "metadata", ""),
        }

    async def get_room(self, room_name: str) -> dict[str, Any] | None:
        """Return room details, or ``None`` when the room does not exist."""
        room_name = self._validate_room_name(room_name)
        room = await self._find_room(room_name)
        return self._room_dict(room) if room is not None else None

    async def room_snapshot(self, room_name: str) -> dict[str, Any] | None:
        """Return the room's SID, creation time and current participants.

        ``None`` when the room does not exist. Used when lifecycle webhooks
        were not delivered, so billing can still learn that a call connected.
        """
        room_name = self._validate_room_name(room_name)
        room = await self._find_room(room_name)
        if room is None:
            return None
        response = await self._client.room.list_participants(
            api.ListParticipantsRequest(room=room_name)
        )
        created_ms = getattr(room, "creation_time_ms", 0) or getattr(room, "creation_time", 0) * 1000
        return {
            "sid": room.sid,
            "created_ms": int(created_ms),
            "participants": [
                {
                    "identity": participant.identity,
                    "sid": participant.sid,
                    "joined_ms": int(
                        getattr(participant, "joined_at_ms", 0)
                        or getattr(participant, "joined_at", 0) * 1000
                    ),
                    "state": int(participant.state),
                }
                for participant in response.participants
            ],
        }

    async def delete_room(self, room_name: str) -> bool:
        """Delete a room; return ``False`` when it was already absent."""
        room_name = self._validate_room_name(room_name)
        try:
            await self._client.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception as exc:
            if self._error_code(exc) in {"NOT_FOUND", "NOTFOUND"}:
                return False
            raise
        return True

    async def aclose(self) -> None:
        """Close the SDK's shared HTTP client."""
        await self._client.aclose()
