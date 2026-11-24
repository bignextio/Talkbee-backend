"""Public call request and response schemas."""
from datetime import datetime
from enum import Enum
from uuid import UUID
from pydantic import BaseModel, ConfigDict

class CallType(str, Enum):
    AUDIO = "audio"
    VIDEO = "video"

class StartCallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host_id: UUID
    call_type: CallType

class CallResponseData(BaseModel):
    call_id: UUID
    room_name: str
    host_id: UUID
    call_type: CallType
    status: str
    coins_per_minute: int
    created_at: datetime

class StartCallResponse(BaseModel):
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
    model_config = ConfigDict(extra="forbid")
    reason: str = "host_rejected"

class AcceptCallResponse(BaseModel):
    success: bool = True
    message: str = "Call accepted successfully"
    data: dict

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
    success: bool = True
    message: str = "LiveKit token generated successfully"
    data: CallTokenData
