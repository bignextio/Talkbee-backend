"""Request and response schemas for host presence endpoints."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool


PresenceStatus = Literal["offline", "online", "available", "busy", "away"]


class HostPresenceData(BaseModel):
    status: PresenceStatus
    accepting_calls: bool
    current_call_id: UUID | None = None


class HostPresenceResponse(BaseModel):
    success: bool = True
    message: str = "Host presence retrieved successfully"
    data: HostPresenceData


class HostAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepting_calls: StrictBool


class HostAvailabilityResponse(BaseModel):
    success: bool = True
    message: str = "Host availability updated successfully"
    data: HostPresenceData


class HostWebSocketTicketData(BaseModel):
    ticket: str
    expires_in: int
    websocket_path: str = "/api/v1/ws/host"


class HostWebSocketTicketResponse(BaseModel):
    success: bool = True
    message: str = "WebSocket ticket created successfully"
    data: HostWebSocketTicketData
