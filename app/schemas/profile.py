from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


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

    success: bool = True
    message: str = "Profile retrieved successfully"
    data: ProfileData
