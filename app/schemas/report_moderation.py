"""Request and response schemas for report moderation."""

from datetime import datetime, timezone
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.models.report_moderation_action import (
    ModerationAction,
    ReportAuditAction,
)
from app.models.user_report import ReportStatus
from app.schemas.user_report import ReportPagination


class ReportModerationRequest(BaseModel):
    """Request to perform an administrator moderation action."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "action": "warning",
                    "reason": (
                        "Confirmed violation of community guidelines."
                    ),
                    "suspended_until": None,
                }
            ]
        },
    )

    action: ModerationAction = Field(
        description="Moderation action to perform against the report.",
    )

    reason: str = Field(
        min_length=1,
        max_length=5000,
        description="Administrator's reason for the moderation action.",
    )

    suspended_until: datetime | None = Field(
        default=None,
        description=(
            "Timezone-aware future suspension expiry. "
            "Required only for temporary suspension."
        ),
    )

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        """Reject empty or whitespace-only reasons."""

        value = value.strip()

        if not value:
            raise ValueError(
                "Moderation reason cannot be empty."
            )

        return value

    @field_validator("suspended_until")
    @classmethod
    def validate_suspension_timestamp(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        """Require a timezone-aware future timestamp."""

        if value is None:
            return None

        if (
            value.tzinfo is None
            or value.utcoffset() is None
        ):
            raise ValueError(
                "Suspension expiry must include a timezone."
            )

        value = value.astimezone(timezone.utc)

        if value <= datetime.now(timezone.utc):
            raise ValueError(
                "Suspension expiry must be in the future."
            )

        return value

    @model_validator(mode="after")
    def validate_action_requirements(self):
        """Validate action-specific request fields."""

        if self.action == ModerationAction.TEMPORARY_SUSPENSION:
            if self.suspended_until is None:
                raise ValueError(
                    "Suspension expiry is required for "
                    "temporary suspension."
                )

        elif self.suspended_until is not None:
            raise ValueError(
                "Suspension expiry is only allowed for "
                "temporary suspension."
            )

        return self


class ReportModerationActionData(BaseModel):
    """Administrator-visible report audit record."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    report_id: UUID
    admin_id: UUID
    reported_user_id: UUID

    action: ReportAuditAction
    reason: str

    previous_status: ReportStatus
    new_status: ReportStatus

    previous_admin_notes: str | None = None
    new_admin_notes: str | None = None

    previous_is_active: bool | None = None
    new_is_active: bool | None = None

    previous_suspended_until: datetime | None = None
    new_suspended_until: datetime | None = None

    created_at: datetime


# ---------------------------------------------------------
# OpenAPI documentation example
# ---------------------------------------------------------


_MODERATION_ACTION_EXAMPLE = {
    "id": "523e4567-e89b-12d3-a456-426614174000",
    "report_id": "223e4567-e89b-12d3-a456-426614174000",
    "admin_id": "423e4567-e89b-12d3-a456-426614174000",
    "reported_user_id": "123e4567-e89b-12d3-a456-426614174000",
    "action": "warning",
    "reason": "Confirmed violation of community guidelines.",
    "previous_status": "under_review",
    "new_status": "resolved",
    "previous_admin_notes": "Investigation started.",
    "new_admin_notes": "Investigation started.",
    "previous_is_active": True,
    "new_is_active": True,
    "previous_suspended_until": None,
    "new_suspended_until": None,
    "created_at": "2026-12-09T10:30:00Z",
}


# ---------------------------------------------------------
# Moderation response schemas
# ---------------------------------------------------------


class ReportModerationResponse(BaseModel):
    """Response after a successful moderation action."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": (
                        "Moderation action completed successfully."
                    ),
                    "data": _MODERATION_ACTION_EXAMPLE,
                }
            ]
        }
    )

    success: bool = True
    message: str
    data: ReportModerationActionData


class ReportModerationHistoryResponse(BaseModel):
    """Paginated administrator report audit history."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": (
                        "Moderation history retrieved successfully."
                    ),
                    "data": [_MODERATION_ACTION_EXAMPLE],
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
    data: list[ReportModerationActionData]
    pagination: ReportPagination