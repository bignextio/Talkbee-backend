"""Public call request and response schemas."""
from datetime import datetime
from enum import Enum
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field

class CallType(str, Enum):
    AUDIO = "audio"
    VIDEO = "video"

class StartCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"host_id": "11111111-1111-4111-8111-111111111111", "call_type": "audio"}]})
    host_id: UUID = Field(description="UUID of the host profile to call.")
    call_type: CallType = Field(description="Requested media type. The host must have this media enabled and priced.")

class CallResponseData(BaseModel):
    call_id: UUID
    room_name: str
    host_id: UUID
    call_type: CallType
    status: str
    coins_per_minute: int
    created_at: datetime

class StartCallResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Call initiated successfully", "data": {"call_id": "22222222-2222-4222-8222-222222222222", "room_name": "talkbee_22222222-2222-4222-8222-222222222222", "host_id": "11111111-1111-4111-8111-111111111111", "call_type": "audio", "status": "ringing", "coins_per_minute": 10, "created_at": "2026-11-18T10:30:00Z"}}]})
    success: bool = True
    message: str = "Call initiated successfully"
    data: CallResponseData

class IncomingCallEvent(BaseModel):
    call_id: UUID
    caller_id: UUID
    caller_name: str | None
    caller_profile_image: str | None
    call_type: CallType
    coins_per_minute: int
    status: str
    created_at: datetime
    expires_at: datetime

class RejectCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"reason": "host_rejected"}]})
    reason: str = Field(default="host_rejected", description="Reason recorded when rejecting the incoming call.")

class CallEndReason(str, Enum):
    USER_ENDED = "user_ended"
    CALLER_DISCONNECTED = "caller_disconnected"
    HOST_DISCONNECTED = "host_disconnected"
    CONNECTION_FAILED = "connection_failed"
    ADMIN_TERMINATED = "admin_terminated"

class EndCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"reason": "user_ended"}]})
    reason: CallEndReason = Field(default=CallEndReason.USER_ENDED, description="Public participants may request only user_ended. Disconnect, failure, and administrator reasons are reserved for trusted backend workflows.")

class EndCallData(BaseModel):
    call_id: UUID
    status: str
    duration_seconds: int
    ended_at: datetime

class EndCallResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Call ended successfully", "data": {"call_id": "22222222-2222-4222-8222-222222222222", "status": "ended", "duration_seconds": 325, "ended_at": "2026-11-18T10:35:25Z"}}]})
    success: bool = True
    message: str
    data: EndCallData

class AcceptCallResponse(BaseModel):
    success: bool = True
    message: str = "Call accepted successfully"
    data: dict

class CallAcceptedData(BaseModel):
    call_id: UUID = Field(description="Unique call identifier.")
    status: str = Field(description="Accepted call status.")
    call_type: CallType = Field(description="Media type stored for the call.")
    room_name: str = Field(description="Stored LiveKit room name. Participant tokens are requested separately.")

class CallStateData(BaseModel):
    call_id: UUID = Field(description="Unique call identifier.")
    status: str = Field(description="Resulting call status.")

class CallStateResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Call rejected successfully", "data": {"call_id": "22222222-2222-4222-8222-222222222222", "status": "rejected"}}]})
    success: bool = True
    message: str
    data: CallStateData

class CallAcceptedResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Call accepted successfully", "data": {"call_id": "22222222-2222-4222-8222-222222222222", "status": "accepted", "call_type": "audio", "room_name": "talkbee_22222222-2222-4222-8222-222222222222"}}]})
    success: bool = True
    message: str = "Call accepted successfully"
    data: CallAcceptedData

class IncomingCallItem(BaseModel):
    call_id: UUID
    caller_id: UUID
    caller_name: str | None
    caller_profile_image: str | None
    call_type: CallType
    coins_per_minute: int
    status: str
    created_at: datetime
    expires_at: datetime

class IncomingCallsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Incoming calls retrieved successfully", "data": [{"call_id": "22222222-2222-4222-8222-222222222222", "caller_id": "33333333-3333-4333-8333-333333333333", "caller_name": "Jordan", "caller_profile_image": None, "call_type": "audio", "coins_per_minute": 10, "status": "ringing", "created_at": "2026-11-18T10:30:00Z", "expires_at": "2026-11-18T10:30:30Z"}]}]})
    success: bool = True
    message: str = "Incoming calls retrieved successfully"
    data: list[IncomingCallItem]

class CallTokenParticipant(BaseModel):
    identity: UUID
    role: str

class CallTokenData(BaseModel):
    call_id: UUID
    room_name: str
    call_type: CallType
    livekit_url: str
    participant: CallTokenParticipant
    token: str
    expires_at: datetime

class CallTokenResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "LiveKit token generated successfully", "data": {"call_id": "22222222-2222-4222-8222-222222222222", "room_name": "talkbee_22222222-2222-4222-8222-222222222222", "call_type": "audio", "livekit_url": "wss://livekit.example.com", "participant": {"identity": "33333333-3333-4333-8333-333333333333", "role": "caller"}, "token": "<short_lived_livekit_jwt>", "expires_at": "2026-11-18T10:40:00Z"}}]})
    success: bool = True
    message: str = "LiveKit token generated successfully"
    data: CallTokenData
