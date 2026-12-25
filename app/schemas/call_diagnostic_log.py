"""Call diagnostic log upload (app) and review (admin) schemas."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_MESSAGE = 4000
MAX_LINES_PER_UPLOAD = 200


class DiagnosticLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0, le=1_000_000, description="Line number within the session, from 0.")
    level: Literal["debug", "info", "warning", "error"] = Field(default="info", description="Severity.")
    category: str = Field(
        default="call", min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9_]{0,31}$",
        description="Area, e.g. permission, media, livekit, status, lifecycle, device.",
    )
    message: str = Field(min_length=1, description="What happened; trimmed to 4000 characters.")
    logged_at: datetime = Field(description="When the phone recorded it, with timezone.")
    details: dict[str, Any] | None = Field(default=None, description="Optional structured data.")

    @field_validator("message")
    @classmethod
    def _trim(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("message must not be blank")
        return value[:MAX_MESSAGE]

    @field_validator("logged_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("logged_at must include a timezone")
        return value


class DiagnosticUploadRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{
            "session_id": "5b0c3a0e-8a1d-4c55-9a8e-0f2f8f3a9d10",
            "platform": "android",
            "os_version": "Android 14 (API 34)",
            "app_version": "1.0.0+80",
            "device_model": "samsung SM-A546E",
            "lines": [{
                "seq": 0, "level": "info", "category": "permission",
                "message": "Permissions: microphone=granted, camera=denied",
                "logged_at": "2026-12-25T09:30:00.120Z",
            }],
        }]},
    )

    session_id: UUID = Field(description="One call screen on this phone; stays the same across uploads.")
    platform: Literal["android", "ios", "other"] = Field(description="Phone platform.")
    os_version: str | None = Field(default=None, max_length=120, description="Operating system version.")
    app_version: str | None = Field(default=None, max_length=40, description="App version and build.")
    device_model: str | None = Field(default=None, max_length=120, description="Phone maker and model.")
    lines: list[DiagnosticLine] = Field(
        min_length=1, max_length=MAX_LINES_PER_UPLOAD, description="Up to 200 log lines.",
    )


class DiagnosticUploadData(BaseModel):
    accepted: int
    duplicates: int
    dropped: int


class DiagnosticUploadResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "data": {"accepted": 12, "duplicates": 0, "dropped": 0}},
    ]})

    success: bool = True
    data: DiagnosticUploadData


class AdminDiagnosticParty(BaseModel):
    user_id: UUID | None
    name: str | None
    email: str | None


class AdminDiagnosticSession(BaseModel):
    session_id: UUID
    role: str
    user_id: UUID
    platform: str
    os_version: str | None
    app_version: str | None
    device_model: str | None
    first_logged_at: datetime
    last_logged_at: datetime
    line_count: int
    error_count: int
    warning_count: int


class AdminDiagnosticLine(BaseModel):
    id: UUID
    session_id: UUID
    role: str
    seq: int
    level: str
    category: str
    message: str
    details: dict[str, Any] | None
    logged_at: datetime
    received_at: datetime


class AdminCallDiagnosticsData(BaseModel):
    call_id: UUID
    call_type: str
    status: str
    end_reason: str | None
    created_at: datetime
    connected_at: datetime | None
    ended_at: datetime | None
    caller: AdminDiagnosticParty
    host: AdminDiagnosticParty
    sessions: list[AdminDiagnosticSession]
    lines: list[AdminDiagnosticLine]
    truncated: bool


class AdminCallDiagnosticsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Call diagnostics retrieved successfully",
        "data": {
            "call_id": "22222222-2222-4222-8222-222222222222", "call_type": "video", "status": "ended",
            "end_reason": "user_ended", "created_at": "2026-12-25T09:29:50Z",
            "connected_at": "2026-12-25T09:30:05Z", "ended_at": "2026-12-25T09:31:10Z",
            "caller": {"user_id": "33333333-3333-4333-8333-333333333333", "name": "Asha", "email": "asha@example.com"},
            "host": {"user_id": "44444444-4444-4444-8444-444444444444", "name": "Nikhil", "email": "nikhil@example.com"},
            "sessions": [{
                "session_id": "5b0c3a0e-8a1d-4c55-9a8e-0f2f8f3a9d10", "role": "host",
                "user_id": "44444444-4444-4444-8444-444444444444", "platform": "android",
                "os_version": "Android 14 (API 34)", "app_version": "1.0.0+80", "device_model": "samsung SM-A546E",
                "first_logged_at": "2026-12-25T09:30:00Z", "last_logged_at": "2026-12-25T09:30:09Z",
                "line_count": 24, "error_count": 1, "warning_count": 0,
            }],
            "lines": [{
                "id": "66666666-6666-4666-8666-666666666666", "session_id": "5b0c3a0e-8a1d-4c55-9a8e-0f2f8f3a9d10",
                "role": "host", "seq": 7, "level": "error", "category": "media",
                "message": "Microphone publish failed: AudioSessionException", "details": None,
                "logged_at": "2026-12-25T09:30:06Z", "received_at": "2026-12-25T09:30:08Z",
            }],
            "truncated": False,
        },
    }]})

    success: bool = True
    message: str = "Call diagnostics retrieved successfully"
    data: AdminCallDiagnosticsData
