"""Schema and registration checks for incoming call APIs."""
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4
from fastapi import HTTPException
from fastapi.testclient import TestClient
import jwt
from pydantic import ValidationError
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_livekit_service
from app.main import app
from app.schemas.call import CallType, StartCallRequest
from app.services import call_service
from app.services.call_service import _participant_for_call, _prepare_call
from sqlalchemy.exc import InvalidRequestError

def test_start_call_request_accepts_supported_media_and_uuid():
    request = StartCallRequest.model_validate({"host_id": "11111111-1111-4111-8111-111111111111", "call_type": "audio"})
    assert request.call_type is CallType.AUDIO


def test_prepare_call_reuses_transaction_started_by_authentication():
    caller = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host_user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )
    host = SimpleNamespace(
        id=uuid4(), user_id=host_user.id, is_active=True,
        audio_enabled=True, video_enabled=False,
        audio_coins_per_minute=10, video_coins_per_minute=None,
    )
    wallet = SimpleNamespace(balance_coins=100)

    class QueryResult:
        def __init__(self, value):
            self.value = value

        def scalar_one(self):
            return self.value

        def scalar_one_or_none(self):
            return self.value

    db = MagicMock()
    db.begin.side_effect = InvalidRequestError(
        "A transaction is already begun on this Session."
    )
    participants = {
        caller.id: caller,
        host_user.id: host_user,
    }

    locked_users = [
        participants[user_id]
        for user_id in sorted(participants, key=str)
    ]

    db.scalar.side_effect = [
        host_user.id,
        *locked_users,
        None,
    ]

    db.execute.side_effect = [
        QueryResult(host),
        QueryResult(wallet),
    ]

    call = _prepare_call(
        db,
        caller,
        StartCallRequest(host_id=host.id, call_type="audio"),
    )

    assert call.caller_id == caller.id
    assert call.host_id == host.id
    assert call.status == "initiated"
    db.begin.assert_not_called()
    db.commit.assert_called_once()

@pytest.mark.parametrize("body", [
    {"host_id": "not-a-uuid", "call_type": "audio"},
    {"host_id": "11111111-1111-4111-8111-111111111111", "call_type": "text"},
])
def test_start_call_request_rejects_invalid_host_or_media(body):
    with pytest.raises(ValidationError):
        StartCallRequest.model_validate(body)

def test_call_endpoints_are_registered_in_openapi():
    paths = app.openapi()["paths"]
    assert "/api/v1/calls/start" in paths
    assert "/api/v1/calls/{call_id}/accept" in paths
    assert "/api/v1/calls/{call_id}/reject" in paths
    assert "/api/v1/calls/{call_id}/cancel" in paths
    assert "/api/v1/hosts/me/calls/incoming" in paths
    assert "/api/v1/calls/{call_id}/token" in paths
    assert "/api/v1/calls/{call_id}/end" in paths
    assert "/api/v1/calls/history" in paths
    assert "/api/v1/calls/active" in paths
    assert "/api/v1/calls/{call_id}" in paths


@pytest.mark.parametrize(("role", "call_type"), [("caller", "audio"), ("host", "video")])
def test_participant_token_endpoint_returns_configured_livekit_url(
    monkeypatch, role, call_type
):
    call_id = uuid4()
    user_id = uuid4()
    user = SimpleNamespace(id=user_id, name="Participant")
    db = object()
    livekit = MagicMock()
    livekit.generate_participant_token.return_value = jwt.encode(
        {"exp": 1893456000}, "test-secret-with-at-least-32-bytes", algorithm="HS256"
    )
    details = {
        "call_id": call_id,
        "room_name": "test-room",
        "call_type": call_type,
        "role": role,
        "identity": user_id,
        "participant_name": user.name,
    }
    participant_lookup = MagicMock(return_value=details)
    monkeypatch.setattr(call_service, "_participant_for_call", participant_lookup)
    monkeypatch.setattr(
        call_service.settings, "LIVEKIT_URL", "wss://livekit.appmaker24.com"
    )
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_livekit_service, lambda: livekit)
    # This route test overrides all services; application startup would try to
    # connect to real Redis/LiveKit, which are outside the behavior under test.
    client = TestClient(app)
    try:
        response = client.post(f"/api/v1/calls/{call_id}/token")
    finally:
        client.close()

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["livekit_url"] == "wss://livekit.appmaker24.com"
    assert data["call_type"] == call_type
    assert data["participant"]["role"] == role
    participant_lookup.assert_called_once_with(db, call_id, user)
    livekit.generate_participant_token.assert_called_once_with(
        "test-room", str(user_id), user.name, call_type,
        call_service.settings.LIVEKIT_PARTICIPANT_TOKEN_TTL_SECONDS,
    )


def test_token_participant_resolution_uses_caller_identity_and_stored_room():
    caller_id = uuid4()

    call = SimpleNamespace(
        id=uuid4(),
        caller_id=caller_id,
        host_id=uuid4(),
        status="accepted",
        call_type="audio",
        room_name="talkbee_existing",
        termination_requested_at=None,
        caller_reconnect_deadline=None,
        host_reconnect_deadline=None,
    )

    user = SimpleNamespace(
        id=caller_id,
        name="Caller",
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host_user = SimpleNamespace(
        id=uuid4(),
        name="Host",
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host = SimpleNamespace(
        id=call.host_id,
        user_id=host_user.id,
        is_active=True,
    )

    class DB:
        def scalar(self, _query):
            return call

        def get(self, model, key, **kwargs):
            if model.__name__ == "Host":
                return host if key == host.id else None

            if model.__name__ == "User":
                return {
                    user.id: user,
                    host_user.id: host_user,
                }.get(key)

            return None

    result = _participant_for_call(DB(), call.id, user)

    assert result["role"] == "caller"
    assert result["identity"] == caller_id
    assert result["room_name"] == "talkbee_existing"


def test_token_participant_resolution_checks_host_ownership():
    host_user_id = uuid4()
    host_id = uuid4()

    call = SimpleNamespace(
        id=uuid4(),
        caller_id=uuid4(),
        host_id=host_id,
        status="accepted",
        call_type="video",
        room_name="talkbee_video",
        termination_requested_at=None,
        caller_reconnect_deadline=None,
        host_reconnect_deadline=None,
    )

    host = SimpleNamespace(
        id=host_id,
        user_id=host_user_id,
        is_active=True,
    )

    user = SimpleNamespace(
        id=host_user_id,
        name="Host",
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    caller = SimpleNamespace(
        id=call.caller_id,
        name="Caller",
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    class DB:
        def scalar(self, _query):
            return call

        def get(self, model, key, **kwargs):
            if model.__name__ == "Host":
                return host if key == host.id else None

            if model.__name__ == "User":
                return {
                    user.id: user,
                    caller.id: caller,
                }.get(key)

            return None

    result = _participant_for_call(DB(), call.id, user)

    assert result["role"] == "host"
    assert result["identity"] == host_user_id
@pytest.mark.parametrize("status", ["initiated", "ringing", "rejected", "cancelled", "failed", "ended"])
def test_token_participant_resolution_rejects_unaccepted_call(status):
    caller_id = uuid4()
    call = SimpleNamespace(id=uuid4(), caller_id=caller_id, host_id=uuid4(), status=status, call_type="audio", room_name="talkbee_room")
    class DB:
        def scalar(self, _query):
            return call
        def get(self, _model, _key):
            return call
    with pytest.raises(HTTPException) as error:
        _participant_for_call(DB(), call.id, SimpleNamespace(id=caller_id, name="Caller"))
    assert error.value.status_code == 409
