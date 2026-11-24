"""Unit tests for LiveKit token and room behavior without a LiveKit server."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import jwt
import pytest
from app.services import livekit_service as service_module
from app.services.livekit_service import LiveKitService


API_KEY = "test-api-key"
API_SECRET = "test-api-secret-with-at-least-32-bytes"
ROOM = "test-room"
USER_ID = str(uuid4())


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(service_module.settings, "LIVEKIT_API_KEY", API_KEY)
    monkeypatch.setattr(service_module.settings, "LIVEKIT_API_SECRET", API_SECRET)
    result = LiveKitService.__new__(LiveKitService)
    result._client = MagicMock()
    return result


def decoded_token(service, *, can_publish=True):
    token = service.generate_token(
        ROOM, USER_ID, "Alice", can_publish=can_publish
    )
    return jwt.decode(
        token,
        API_SECRET,
        algorithms=["HS256"],
        issuer=API_KEY,
        options={"verify_aud": False},
    )


def test_token_contains_expected_identity_room_and_permissions(service):
    claims = decoded_token(service)
    assert claims["sub"] == USER_ID
    assert claims["name"] == "Alice"
    assert claims["video"]["room"] == ROOM
    assert claims["video"]["roomJoin"] is True
    assert claims["video"]["canPublish"] is True
    assert claims["video"]["canSubscribe"] is True
    assert API_SECRET not in claims.values()


def test_token_can_disable_publishing(service):
    claims = decoded_token(service, can_publish=False)
    assert claims["video"]["canPublish"] is False
    assert claims["video"]["canPublishData"] is False


@pytest.mark.parametrize(
    ("call_type", "sources"),
    [("audio", ["MICROPHONE"]), ("video", ["MICROPHONE", "CAMERA"])],
)
def test_call_token_has_restricted_media_grants(service, call_type, sources):
    token = service.generate_participant_token(
        ROOM, USER_ID, "Alice", call_type, ttl_seconds=600
    )
    claims = jwt.decode(
        token, API_SECRET, algorithms=["HS256"], issuer=API_KEY,
        options={"verify_aud": False},
    )
    grants = claims["video"]
    assert claims["sub"] == USER_ID
    assert grants["room"] == ROOM
    assert grants["roomJoin"] is True
    assert grants["canPublish"] is True
    assert grants["canSubscribe"] is True
    assert grants["canPublishData"] is False
    assert grants["canPublishSources"] == sources
    assert not grants.get("roomAdmin", False)
    assert claims["exp"] - claims["nbf"] == 600


def test_call_token_rejects_unsupported_media_type(service):
    with pytest.raises(ValueError, match="call_type"):
        service.generate_participant_token(ROOM, USER_ID, "Alice", "screen", 600)


@pytest.mark.parametrize(
    ("room_name", "user_id"),
    [(" ", USER_ID), (ROOM, "not-a-uuid")],
)
def test_token_rejects_invalid_room_or_identity(service, room_name, user_id):
    with pytest.raises(ValueError):
        service.generate_token(room_name, user_id, "Alice")


def test_create_room_passes_participant_limit(service):
    room = SimpleNamespace(
        name=ROOM, num_participants=0, max_participants=4,
        creation_time=12, metadata="",
    )
    service._client.room.create_room = AsyncMock(return_value=room)
    result = asyncio.run(service.create_room(ROOM, 4))
    request = service._client.room.create_room.await_args.args[0]
    assert request.name == ROOM
    assert request.max_participants == 4
    assert result["max_participants"] == 4


def test_duplicate_room_creation_returns_existing_room(service):
    class DuplicateError(Exception):
        code = "ALREADY_EXISTS"

    room = SimpleNamespace(name=ROOM, num_participants=1, max_participants=2)
    service._client.room.create_room = AsyncMock(side_effect=DuplicateError())
    service._client.room.list_rooms = AsyncMock(
        return_value=SimpleNamespace(rooms=[room])
    )
    assert asyncio.run(service.create_room(ROOM))["name"] == ROOM


def test_get_room_and_missing_room(service):
    room = SimpleNamespace(name=ROOM, num_participants=1, max_participants=2)
    service._client.room.list_rooms = AsyncMock(
        side_effect=[SimpleNamespace(rooms=[room]), SimpleNamespace(rooms=[])]
    )
    assert asyncio.run(service.get_room(ROOM))["num_participants"] == 1
    assert asyncio.run(service.get_room("missing")) is None


def test_delete_room_and_missing_room(service):
    service._client.room.delete_room = AsyncMock(return_value=None)
    assert asyncio.run(service.delete_room(ROOM)) is True

    class MissingError(Exception):
        code = "NOT_FOUND"

    service._client.room.delete_room.side_effect = MissingError()
    assert asyncio.run(service.delete_room(ROOM)) is False


def test_authentication_and_unexpected_errors_propagate(service):
    for code in ("UNAUTHENTICATED", "INTERNAL"):
        class APIError(Exception):
            pass

        error = APIError(code)
        error.code = code
        service._client.room.create_room = AsyncMock(side_effect=error)
        with pytest.raises(APIError):
            asyncio.run(service.create_room(ROOM))


def test_client_initialization_requires_complete_configuration(monkeypatch):
    monkeypatch.setattr(service_module.settings, "LIVEKIT_URL", "")
    with pytest.raises(RuntimeError, match="LIVEKIT_URL"):
        LiveKitService()


def test_close_closes_shared_client(service):
    service._client.aclose = AsyncMock()
    asyncio.run(service.aclose())
    service._client.aclose.assert_awaited_once()
