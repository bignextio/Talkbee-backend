"""Pydantic schemas for administrator reporting APIs."""

from datetime import datetime
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.models.user_report import ReportReason, ReportStatus
from app.schemas.user_report import ReportPagination


class AdminReportFilters(BaseModel):
    """Filters for administrator report listings."""

    model_config = ConfigDict(extra="forbid")

    status: ReportStatus | None = Field(
        default=None,
        description="Filter reports by their current status.",
    )

    reason: ReportReason | None = Field(
        default=None,
        description="Filter reports by violation category.",
    )

    reported_user_id: UUID | None = Field(
        default=None,
        description="Filter reports by the reported account UUID.",
    )

    page: int = Field(
        default=1,
        ge=1,
        description="One-based result page.",
    )

    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Number of reports per page.",
    )


class AdminReportAccountData(BaseModel):
    """Account information visible to authorized administrators."""

    id: UUID
    name: str | None = None
    profile_picture: str | None = None
    is_active: bool


class AdminReportListItem(BaseModel):
    """Summary of a report for administrator listings."""

    id: UUID
    reporter: AdminReportAccountData
    reported_user: AdminReportAccountData
    call_id: UUID | None = None
    reason: ReportReason
    status: ReportStatus
    reviewed_by: UUID | None = None
    reviewed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminReportDetail(AdminReportListItem):
    """Detailed report information for administrators."""

    description: str | None = None
    admin_notes: str | None = None


class AdminReportUpdate(BaseModel):
    """Request body for updating a report review."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "status": "under_review",
                    "admin_notes": "Investigation started.",
                }
            ]
        },
    )

    status: ReportStatus | None = Field(
        default=None,
        description=(
            "New report status, subject to valid status transitions."
        ),
    )

    admin_notes: str | None = Field(
        default=None,
        max_length=5000,
        description="Internal administrator notes about the report.",
    )

    @field_validator("admin_notes")
    @classmethod
    def normalize_admin_notes(
        cls,
        value: str | None,
    ) -> str | None:
        """Trim whitespace and normalize empty notes."""

        if value is None:
            return None

        return value.strip() or None

    @model_validator(mode="after")
    def validate_update(self):
        """Require at least one valid update field."""

        if not self.model_fields_set:
            raise ValueError(
                "At least one update field is required."
            )

        if (
            "status" in self.model_fields_set
            and self.status is None
        ):
            raise ValueError(
                "Report status cannot be null."
            )

        return self


# ---------------------------------------------------------
# OpenAPI documentation examples
# ---------------------------------------------------------


_ADMIN_REPORT_EXAMPLE = {
    "id": "223e4567-e89b-12d3-a456-426614174000",
    "reporter": {
        "id": "323e4567-e89b-12d3-a456-426614174000",
        "name": "Example Reporter",
        "profile_picture": None,
        "is_active": True,
    },
    "reported_user": {
        "id": "123e4567-e89b-12d3-a456-426614174000",
        "name": "Example Reported User",
        "profile_picture": None,
        "is_active": True,
    },
    "call_id": None,
    "reason": "harassment",
    "status": "pending",
    "reviewed_by": None,
    "reviewed_at": None,
    "created_at": "2026-12-09T10:00:00Z",
    "updated_at": "2026-12-09T10:00:00Z",
}


_ADMIN_REPORT_DETAIL_EXAMPLE = {
    **_ADMIN_REPORT_EXAMPLE,
    "description": "The reported user behaved inappropriately.",
    "admin_notes": None,
}


# ---------------------------------------------------------
# Administrator response schemas
# ---------------------------------------------------------


class AdminReportListResponse(BaseModel):
    """Paginated administrator report listing."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Reports retrieved successfully.",
                    "data": [_ADMIN_REPORT_EXAMPLE],
                    "pagination": {
                        "page": 1,
                        "limit": 20,
                        "total_count": 1,
                        "total_pages": 1,
                    },
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: list[AdminReportListItem]
    pagination: ReportPagination


class AdminReportDetailResponse(BaseModel):
    """Detailed administrator report response."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Report details retrieved successfully.",
                    "data": _ADMIN_REPORT_DETAIL_EXAMPLE,
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: AdminReportDetail


class AdminReportUpdateResponse(BaseModel):
    """Response after updating a report review."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Report updated successfully.",
                    "data": {
                        **_ADMIN_REPORT_DETAIL_EXAMPLE,
                        "status": "under_review",
                        "admin_notes": "Investigation started.",
                        "reviewed_by": (
                            "423e4567-e89b-12d3-a456-426614174000"
                        ),
                        "reviewed_at": "2026-12-09T10:15:00Z",
                        "updated_at": "2026-12-09T10:15:00Z",
                    },
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: AdminReportDetail