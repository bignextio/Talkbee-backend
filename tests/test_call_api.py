"""Schema and registration checks for incoming call APIs."""
import pytest
from types import SimpleNamespace
from uuid import uuid4
from fastapi import HTTPException
from pydantic import ValidationError
from app.main import app
from app.schemas.call import CallType, StartCallRequest
from app.services.call_service import _participant_for_call

def test_start_call_request_accepts_supported_media_and_uuid():
    request = StartCallRequest.model_validate({"host_id": "11111111-1111-4111-8111-111111111111", "call_type": "audio"})
    assert request.call_type is CallType.AUDIO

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


def test_token_participant_resolution_uses_caller_identity_and_stored_room():
    caller_id = uuid4()
    call = SimpleNamespace(id=uuid4(), caller_id=caller_id, host_id=uuid4(), status="accepted", call_type="audio", room_name="talkbee_existing", termination_requested_at=None, caller_reconnect_deadline=None, host_reconnect_deadline=None)
    user = SimpleNamespace(id=caller_id, name="Caller")
    class DB:
        def scalar(self, _query):
            return call
        def get(self, model, _key):
            return call
    result = _participant_for_call(DB(), call.id, user)
    assert result["role"] == "caller"
    assert result["identity"] == caller_id
    assert result["room_name"] == "talkbee_existing"


def test_token_participant_resolution_checks_host_ownership():
    host_user_id = uuid4()
    host_id = uuid4()
    call = SimpleNamespace(id=uuid4(), caller_id=uuid4(), host_id=host_id, status="accepted", call_type="video", room_name="talkbee_video", termination_requested_at=None, caller_reconnect_deadline=None, host_reconnect_deadline=None)
    host = SimpleNamespace(user_id=host_user_id)
    user = SimpleNamespace(id=host_user_id, name="Host")
    class DB:
        def scalar(self, _query):
            return call
        def get(self, model, _key):
            return call if model.__name__ == "Call" else host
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
