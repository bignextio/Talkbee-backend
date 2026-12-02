from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from app.schemas.host_presence import HostPresenceData
from app.schemas.host_rating import HostRatingMetrics


class HostCreate(BaseModel):
    """Data required to create a Host profile."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"display_name": "Alex", "profile_picture": "https://example.com/alex.png", "audio_enabled": True, "video_enabled": True, "audio_coins_per_minute": 10, "video_coins_per_minute": 20}]})

    display_name: str | None = Field(default=None, max_length=255, description="Public name shown on the host profile.")
    profile_picture: str | None = Field(default=None, max_length=1000, description="Public profile image URL.")
    audio_enabled: bool = Field(default=True, description="Whether the host profile supports audio calls.")
    video_enabled: bool = Field(default=False, description="Whether the host profile supports video calls.")
    audio_coins_per_minute: int | None = Field(default=None, gt=0, description="Optional audio call price in coins per minute; required before an audio call can start.")
    video_coins_per_minute: int | None = Field(default=None, gt=0, description="Optional video call price in coins per minute; required before a video call can start.")


class HostUpdate(BaseModel):
    """Optional fields for updating a Host profile."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"display_name": "Alex", "audio_coins_per_minute": 10}]})

    display_name: str | None = Field(default=None, max_length=255, description="Replacement public display name.")
    profile_picture: str | None = Field(default=None, max_length=1000, description="Replacement profile image URL.")
    audio_enabled: bool | None = Field(default=None, description="Enable or disable audio support; cannot be null.")
    video_enabled: bool | None = Field(default=None, description="Enable or disable video support; cannot be null.")
    audio_coins_per_minute: int | None = Field(default=None, gt=0, description="Set the audio rate in coins per minute; a positive integer when provided.")
    video_coins_per_minute: int | None = Field(default=None, gt=0, description="Set the video rate in coins per minute; a positive integer when provided.")


class HostAvailabilityUpdate(BaseModel):
    """Change Host availability."""

    model_config = ConfigDict(extra="forbid")

    model_config = ConfigDict(json_schema_extra={"examples": [{"is_active": True}]})
    is_active: bool = Field(description="Whether the host profile is active in host listings. This does not set Redis accepting-calls preference.")


class HostResponse(HostRatingMetrics):
    """Full Host profile response for its owner."""

    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{"id": "11111111-1111-4111-8111-111111111111", "user_id": "33333333-3333-4333-8333-333333333333", "display_name": "Alex", "profile_picture": None, "audio_enabled": True, "video_enabled": True, "audio_coins_per_minute": 10, "video_coins_per_minute": 20, "is_active": True, "created_at": "2026-11-18T10:30:00Z", "updated_at": "2026-11-18T10:30:00Z"}]})

    id: UUID
    user_id: UUID
    display_name: str | None
    profile_picture: str | None
    audio_enabled: bool
    video_enabled: bool
    audio_coins_per_minute: int | None
    video_coins_per_minute: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class HostPublicResponse(HostRatingMetrics):
    """Public Host information without the account's user ID."""

    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{"id": "11111111-1111-4111-8111-111111111111", "display_name": "Alex", "profile_picture": None, "audio_enabled": True, "video_enabled": True, "audio_coins_per_minute": 10, "video_coins_per_minute": 20, "is_active": True}]})

    id: UUID
    display_name: str | None
    profile_picture: str | None
    audio_enabled: bool
    video_enabled: bool
    audio_coins_per_minute: int | None
    video_coins_per_minute: int | None
    is_active: bool


class AvailableHostItem(HostPublicResponse):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "id": "11111111-1111-4111-8111-111111111111",
        "display_name": "Rahul", "profile_picture": "https://example.com/rahul.jpg",
        "audio_enabled": True, "video_enabled": True,
        "audio_coins_per_minute": 10, "video_coins_per_minute": 20,
        "is_active": True,
        "presence": {"status": "available", "accepting_calls": True, "current_call_id": None},
    }]})
    presence: HostPresenceData = Field(description="Current verified Redis-backed host presence.")
