"""Request and response schemas for host presence endpoints."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool


PresenceStatus = Literal["offline", "online", "available", "busy", "away"]


class HostPresenceData(BaseModel):
    status: PresenceStatus = Field(description="Redis connection/call state: offline, online, available, busy, or away.")
    accepting_calls: bool = Field(description="Whether the host prefers to receive new calls; independent from being connected.")
    current_call_id: UUID | None = Field(default=None, description="Call currently reserving or occupying this host, when applicable.")


class HostPresenceResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Host presence retrieved successfully", "data": {"status": "available", "accepting_calls": True, "current_call_id": None}}]})
    success: bool = True
    message: str = "Host presence retrieved successfully"
    data: HostPresenceData


class HostAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"accepting_calls": True}]})

    accepting_calls: StrictBool = Field(description="True to accept new incoming calls, false to stop receiving new calls.")


class HostAvailabilityResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Host availability updated successfully", "data": {"status": "available", "accepting_calls": True, "current_call_id": None}}]})
    success: bool = True
    message: str = "Host availability updated successfully"
    data: HostPresenceData


class HostWebSocketTicketData(BaseModel):
    ticket: str = Field(description="Opaque short-lived, single-use ticket; pass as the WebSocket `ticket` query parameter.")
    expires_in: int = Field(description="Ticket lifetime in seconds.")
    websocket_path: str = Field(default="/api/v1/ws/host", description="WebSocket path that accepts this ticket.")


class HostWebSocketTicketResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "WebSocket ticket created successfully", "data": {"ticket": "<single_use_ticket>", "expires_in": 60, "websocket_path": "/api/v1/ws/host"}}]})
    success: bool = True
    message: str = "WebSocket ticket created successfully"
    data: HostWebSocketTicketData
