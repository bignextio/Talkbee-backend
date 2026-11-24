from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ProfileData(BaseModel):
    """Public profile fields returned for the authenticated user."""

    id: UUID
    email: str
    name: str | None
    profile_picture: str | None
    is_active: bool
    created_at: datetime


class ProfileResponse(BaseModel):
    """Standard success envelope for profile retrieval."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Profile retrieved successfully", "data": {"id": "33333333-3333-4333-8333-333333333333", "email": "user@example.com", "name": "Jordan", "profile_picture": None, "is_active": True, "created_at": "2026-11-18T10:30:00Z"}}]})

    success: bool = True
    message: str = "Profile retrieved successfully"
    data: ProfileData
