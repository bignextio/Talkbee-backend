"""Schema and registration checks for incoming call APIs."""
import pytest
from pydantic import ValidationError
from app.main import app
from app.schemas.call import CallType, StartCallRequest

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
