"""Safe, role-aware call history and detail response schemas."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CallHistoryParticipant(BaseModel):
    id: UUID = Field(description="The other participant's TalkBee user ID.")
    name: str | None = Field(description="Public display name, when available.")
    profile_image: str | None = Field(description="Public profile image URL, when available.")
    role: str = Field(description="The other participant's role in this call.")


class CallHistoryItem(BaseModel):
    id: UUID
    participant: CallHistoryParticipant
    call_type: str
    status: str
    display_status: str
    coins_per_minute: int
    duration_seconds: int
    coins_charged: int | None = Field(default=None, description="Visible only to the caller.")
    host_earnings_coins: int | None = Field(default=None, description="Visible only to the assigned host.")
    started_at: datetime | None
    connected_at: datetime | None
    ended_at: datetime | None
    created_at: datetime
    end_reason: str | None = None


class CallHistoryPagination(BaseModel):
    page: int
    limit: int
    total: int
    total_pages: int
    has_next: bool
    has_previous: bool


class CallHistoryData(BaseModel):
    items: list[CallHistoryItem]
    pagination: CallHistoryPagination


class CallHistoryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Call history retrieved successfully",
        "data": {
            "items": [{
                "id": "22222222-2222-4222-8222-222222222222",
                "participant": {"id": "11111111-1111-4111-8111-111111111111", "name": "Rahul", "profile_image": "https://example.com/profile.jpg", "role": "host"},
                "call_type": "audio", "status": "ended", "display_status": "completed",
                "coins_per_minute": 10, "duration_seconds": 325, "coins_charged": 60,
                "started_at": "2026-11-18T10:00:00Z", "connected_at": "2026-11-18T10:00:05Z",
                "ended_at": "2026-11-18T10:05:30Z", "created_at": "2026-11-18T10:00:00Z",
                "end_reason": "user_ended",
            }],
            "pagination": {"page": 1, "limit": 20, "total": 1, "total_pages": 1, "has_next": False, "has_previous": False},
        },
    }]})
    success: bool = True
    message: str
    data: CallHistoryData


class DirectionalHistoryPerson(BaseModel):
    id: UUID = Field(description="Host profile ID for outgoing calls, or user ID for incoming calls.")
    name: str | None = Field(description="Public display name.")
    profile_picture: str | None = Field(description="Public profile picture URL.")


class DirectionalHistoryItem(BaseModel):
    call_id: UUID = Field(description="Unique call session ID.")
    host: DirectionalHistoryPerson | None = Field(default=None, description="Host details; present in outgoing history.")
    caller: DirectionalHistoryPerson | None = Field(default=None, description="Caller details; present in incoming history.")
    call_type: Literal["audio", "video"] = Field(description="Call media type: audio or video.")
    call_status: Literal["completed", "missed", "rejected", "cancelled", "failed"] = Field(
        description="Terminal call status."
    )
    started_at: datetime | None = Field(description="Call initiation timestamp.")
    ended_at: datetime | None = Field(description="Call end timestamp, when recorded.")
    duration_seconds: int = Field(description="Connected duration in seconds; zero when never connected.")


class DirectionalHistoryPagination(BaseModel):
    page: int = Field(description="One-based page number.")
    limit: int = Field(description="Maximum items requested for this page.")
    total: int = Field(description="Total records visible to the authenticated participant.")


class DirectionalHistoryResponse(BaseModel):
    """Outgoing caller history or incoming host history."""
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "data": [{"call_id": "22222222-2222-4222-8222-222222222222", "host": {"id": "33333333-3333-4333-8333-333333333333", "name": "John Host", "profile_picture": "https://example.com/host.jpg"}, "call_type": "video", "call_status": "completed", "started_at": "2026-11-12T10:30:00Z", "ended_at": "2026-11-12T10:45:00Z", "duration_seconds": 900}], "pagination": {"page": 1, "limit": 20, "total": 1}},
        {"success": True, "data": [{"call_id": "44444444-4444-4444-8444-444444444444", "caller": {"id": "55555555-5555-4555-8555-555555555555", "name": "Alex", "profile_picture": "https://example.com/caller.jpg"}, "call_type": "audio", "call_status": "missed", "started_at": "2026-11-12T10:30:00Z", "ended_at": None, "duration_seconds": 0}], "pagination": {"page": 1, "limit": 20, "total": 1}},
    ]})
    success: bool = True
    data: list[DirectionalHistoryItem]
    pagination: DirectionalHistoryPagination


class ActiveCallsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Active calls retrieved successfully",
        "data": [],
    }]})
    success: bool = True
    message: str
    data: list[CallHistoryItem]


class CallFinancialTransaction(BaseModel):
    transaction_type: str
    amount_coins: int
    status: str | None = None
    created_at: datetime


class CallDetailsData(CallHistoryItem):
    financial_transactions: list[CallFinancialTransaction] = Field(default_factory=list, description="Only the authenticated participant's call-related ledger entries.")


class CallDetailsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Call details retrieved successfully",
        "data": {
            "id": "22222222-2222-4222-8222-222222222222",
            "participant": {"id": "11111111-1111-4111-8111-111111111111", "name": "Rahul", "profile_image": None, "role": "host"},
            "call_type": "audio", "status": "ended", "display_status": "completed",
            "coins_per_minute": 10, "duration_seconds": 325, "coins_charged": 60,
            "started_at": "2026-11-18T10:00:00Z", "connected_at": "2026-11-18T10:00:05Z",
            "ended_at": "2026-11-18T10:05:30Z", "created_at": "2026-11-18T10:00:00Z",
            "end_reason": "user_ended",
            "financial_transactions": [{"transaction_type": "debit", "amount_coins": 10, "created_at": "2026-11-18T10:00:05Z"}],
        },
    }]})
    success: bool = True
    message: str
    data: CallDetailsData
