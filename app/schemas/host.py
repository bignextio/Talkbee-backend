from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class HostCreate(BaseModel):
    """Data required to create a Host profile."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=255)
    profile_picture: str | None = Field(default=None, max_length=1000)
    audio_enabled: bool = True
    video_enabled: bool = False
    audio_coins_per_minute: int | None = Field(default=None, gt=0)
    video_coins_per_minute: int | None = Field(default=None, gt=0)


class HostUpdate(BaseModel):
    """Optional fields for updating a Host profile."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=255)
    profile_picture: str | None = Field(default=None, max_length=1000)
    audio_enabled: bool | None = None
    video_enabled: bool | None = None
    audio_coins_per_minute: int | None = Field(default=None, gt=0)
    video_coins_per_minute: int | None = Field(default=None, gt=0)


class HostAvailabilityUpdate(BaseModel):
    """Change Host availability."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool


class HostResponse(BaseModel):
    """Full Host profile response for its owner."""

    model_config = ConfigDict(from_attributes=True)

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


class HostPublicResponse(BaseModel):
    """Public Host information without the account's user ID."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str | None
    profile_picture: str | None
    audio_enabled: bool
    video_enabled: bool
    audio_coins_per_minute: int | None
    video_coins_per_minute: int | None
    is_active: bool
