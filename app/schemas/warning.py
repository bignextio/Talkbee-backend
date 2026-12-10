"""Response schemas for account warnings."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.user_report import ReportPagination


class WarningData(BaseModel):
    """Public information about an account warning."""

    id: UUID

    message: str

    created_at: datetime


class WarningListResponse(BaseModel):
    """Paginated warnings for the authenticated account."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "message": "Warnings retrieved successfully",
                    "data": [
                        {
                            "id": (
                                "523e4567-e89b-12d3-a456-426614174000"
                            ),
                            "message": (
                                "You have received a warning for violating "
                                "Emotalker community guidelines."
                            ),
                            "created_at": "2026-12-09T10:30:00Z",
                        }
                    ],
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

    data: list[WarningData] = Field(default_factory=list)

    pagination: ReportPagination