from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.config import settings
from app.schemas.host_presence import HostPresenceData
from app.schemas.host_rating import HostRatingMetrics

HostAvailabilityState = Literal["available", "in_call", "busy", "away", "not_accepting"]


class GlobalCallRates(BaseModel):
    """Show the global prices, whatever is stored on the host row."""

    @field_validator("audio_coins_per_minute", mode="before", check_fields=False)
    @classmethod
    def _global_audio_rate(cls, _value):
        return settings.CALL_AUDIO_COINS_PER_MINUTE

    @field_validator("video_coins_per_minute", mode="before", check_fields=False)
    @classmethod
    def _global_video_rate(cls, _value):
        return settings.CALL_VIDEO_COINS_PER_MINUTE


class HostCreate(BaseModel):
    """Data required to create a Host profile."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"display_name": "Alex", "profile_picture": "https://example.com/alex.png", "audio_enabled": True, "video_enabled": True}]})

    display_name: str | None = Field(default=None, max_length=255, description="Public name shown on the host profile.")
    profile_picture: str | None = Field(default=None, max_length=1000, description="Public profile image URL.")
    audio_enabled: bool = Field(default=True, description="Whether the host profile supports audio calls.")
    video_enabled: bool = Field(default=False, description="Whether the host profile supports video calls.")
    audio_coins_per_minute: int | None = Field(default=None, gt=0, deprecated=True, description="Deprecated and ignored: call prices are global (see GET /api/v1/pricing).")
    video_coins_per_minute: int | None = Field(default=None, gt=0, deprecated=True, description="Deprecated and ignored: call prices are global (see GET /api/v1/pricing).")


class HostUpdate(BaseModel):
    """Optional fields for updating a Host profile."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"display_name": "Alex", "video_enabled": True}]})

    display_name: str | None = Field(default=None, max_length=255, description="Replacement public display name.")
    profile_picture: str | None = Field(default=None, max_length=1000, description="Replacement profile image URL.")
    audio_enabled: bool | None = Field(default=None, description="Enable or disable audio support; cannot be null.")
    video_enabled: bool | None = Field(default=None, description="Enable or disable video support; cannot be null.")
    audio_coins_per_minute: int | None = Field(default=None, gt=0, deprecated=True, description="Deprecated and ignored: call prices are global (see GET /api/v1/pricing).")
    video_coins_per_minute: int | None = Field(default=None, gt=0, deprecated=True, description="Deprecated and ignored: call prices are global (see GET /api/v1/pricing).")


class HostAvailabilityUpdate(BaseModel):
    """Change Host availability."""

    model_config = ConfigDict(extra="forbid")

    model_config = ConfigDict(json_schema_extra={"examples": [{"is_active": True}]})
    is_active: bool = Field(description="Whether the host profile is active in host listings. This does not set Redis accepting-calls preference.")


class HostResponse(GlobalCallRates, HostRatingMetrics):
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


class HostPublicResponse(GlobalCallRates, HostRatingMetrics):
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
    languages: list[str] = Field(
        default_factory=list,
        description="Languages the host speaks, by English name (e.g. Malayalam), in their own order.",
    )


class AvailableHostItem(HostPublicResponse):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [{
        "id": "11111111-1111-4111-8111-111111111111",
        "display_name": "Rahul", "profile_picture": "https://example.com/rahul.jpg",
        "audio_enabled": True, "video_enabled": True,
        "audio_coins_per_minute": 10, "video_coins_per_minute": 20,
        "is_active": True,
        "availability": "available",
        "presence": {"status": "available", "accepting_calls": True, "current_call_id": None},
    }]})
    availability: HostAvailabilityState = Field(
        default="available",
        description=(
            "What a caller would face right now: `available` (can be called), "
            "`in_call` (on another call), `busy` (another caller is ringing them), "
            "`away` (connected but stepped away) or `not_accepting` (connected but "
            "calls turned off). Only `available` hosts can be called."
        ),
    )
    presence: HostPresenceData = Field(description="Current verified Redis-backed host presence. `current_call_id` is never shown here.")
