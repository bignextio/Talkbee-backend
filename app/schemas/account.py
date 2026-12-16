"""Explicit dashboard response fields; authentication secrets are never serialized."""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.schemas.host_rating import HostRatingMetrics


class AccountWallet(BaseModel):
    id: UUID
    coin_balance: int
    is_active: bool


class AccountHost(HostRatingMetrics):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str | None
    profile_picture: str | None
    audio_enabled: bool
    video_enabled: bool
    is_active: bool


class AccountData(BaseModel):
    id: UUID
    google_id: str | None
    email: str
    name: str | None
    profile_picture: str | None
    is_active: bool
    created_at: datetime
    preferred_language: str
    languages: list[str]
    wallet: AccountWallet | None
    host: AccountHost | None


class AccountResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "User profile retrieved successfully",
        "data": {
            "id": "33333333-3333-4333-8333-333333333333",
            "google_id": "google-subject", "email": "user@example.com",
            "name": "Jordan", "profile_picture": None, "is_active": True,
            "created_at": "2026-12-01T10:30:00Z", "preferred_language": "en",
            "languages": ["en", "ml"],
            "wallet": {"id": "44444444-4444-4444-8444-444444444444",
                       "coin_balance": 1000, "is_active": True},
            "host": None,
        },
    }]})

    success: bool = True
    message: str
    data: AccountData
