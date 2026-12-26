from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

class ProfileData(BaseModel):
    """Public profile fields returned for the authenticated user."""

    id: UUID
    email: str
    name: str | None
    profile_picture: str | None
    is_active: bool
    created_at: datetime
    languages: list[str]


class ProfileResponse(BaseModel):
    """Standard success envelope for profile retrieval."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Profile retrieved successfully", "data": {"id": "33333333-3333-4333-8333-333333333333", "email": "user@example.com", "name": "Jordan", "profile_picture": None, "is_active": True, "created_at": "2026-11-18T10:30:00Z", "languages": ["en", "ml"]}}]})

    success: bool = True
    message: str = "Profile retrieved successfully"
    data: ProfileData

class UserProfileUpdate(BaseModel):
    full_name: str = Field(min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=100)
    profile_photo: str | None = Field(default=None, max_length=1000)
    date_of_birth: date | None = None
    gender: str | None = Field(default=None, max_length=50)
    bio: str | None = None


class UserProfileData(UserProfileUpdate):
    user_id: UUID
    created_at: datetime
    updated_at: datetime


class UserProfileResponse(BaseModel):
    success: bool = True
    data: UserProfileData


class ProfileUpdate(BaseModel):
    """What the app's Edit Profile screen changes. Send only what changed."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"name": "Anjali Menon", "languages": ["ml", "en"]}]},
    )

    name: str | None = Field(
        default=None, min_length=1, max_length=40,
        description="Name shown to others, including on the host card. 1 to 40 characters.",
    )
    languages: list[str] | None = Field(
        default=None, min_length=1, max_length=10,
        description="Codes of the languages the user speaks, from GET /api/v1/languages, e.g. [\"ml\", \"en\"].",
    )

    @field_validator("name")
    @classmethod
    def _trim_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("Enter a name.")
        return value

    @model_validator(mode="after")
    def _something(self):
        if self.name is None and self.languages is None:
            raise ValueError("Send name, languages or both.")
        return self
