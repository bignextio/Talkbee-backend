"""Pydantic schemas for user and host reporting APIs."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.user_report import ReportReason, ReportStatus


class ReportCreate(BaseModel):
    """Request body for submitting a report."""

    model_config = ConfigDict(
    extra="forbid",
    json_schema_extra={
        "examples": [
            {
                "reported_user_id": "123e4567-e89b-12d3-a456-426614174000",
                "call_id": None,
                "reason": "harassment",
                "description": "The reported user used abusive language."
            }
        ]
    },
)

    reported_user_id: UUID = Field(
        description="User account UUID of the reported user or host."
    )

    call_id: UUID | None = Field(
        default=None,
        description="Optional UUID of the related call."
    )

    reason: ReportReason = Field(
        description="Category of the reported violation."
    )

    description: str | None = Field(
        default=None,
        max_length=5000,
        description="Optional additional details about the incident."
    )

    @field_validator("description")
    @classmethod
    def normalize_description(
        cls, value: str | None
    ) -> str | None:
        """Trim whitespace and normalize empty descriptions."""

        if value is None:
            return None

        return value.strip() or None


class ReportCreatedData(BaseModel):
    """Details returned after successful report submission."""

    id: UUID
    status: ReportStatus
    created_at: datetime


class ReportCreateResponse(BaseModel):
    """Success response for report submission."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Report submitted successfully.",
                    "data": {
                        "id": "223e4567-e89b-12d3-a456-426614174000",
                        "status": "pending",
                        "created_at": "2026-12-09T10:00:00Z"
                    }
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: ReportCreatedData

class ReportedAccountData(BaseModel):
    """Limited account details visible to the reporter."""

    id: UUID
    name: str | None = None
    profile_picture: str | None = None


class ReportListItem(BaseModel):
    """Public details of a report submitted by the current user."""

    id: UUID
    reported_user: ReportedAccountData
    call_id: UUID | None = None
    reason: ReportReason
    description: str | None = None
    status: ReportStatus
    created_at: datetime
    updated_at: datetime


class ReportPagination(BaseModel):
    """Pagination metadata for report listings."""

    page: int
    limit: int
    total_count: int
    total_pages: int


class ReportListResponse(BaseModel):
    """Paginated list of reports submitted by the current user."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Reports retrieved successfully.",
                    "data": [
                        {
                            "id": "223e4567-e89b-12d3-a456-426614174000",
                            "reported_user": {
                                "id": "123e4567-e89b-12d3-a456-426614174000",
                                "name": "Example User",
                                "profile_picture": None
                            },
                            "call_id": None,
                            "reason": "harassment",
                            "description": "The reported user used abusive language.",
                            "status": "pending",
                            "created_at": "2026-12-09T10:00:00Z",
                            "updated_at": "2026-12-09T10:00:00Z"
                        }
                    ],
                    "pagination": {
                        "page": 1,
                        "limit": 20,
                        "total_count": 1,
                        "total_pages": 1
                    }
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: list[ReportListItem]
    pagination: ReportPagination