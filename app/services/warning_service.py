"""Retrieve account warnings for authenticated users."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.core.localization import translate
from app.models.report_moderation_action import (
    ModerationAction,
    ReportModerationAction,
)
from app.schemas.warning import WarningData


def get_my_warnings(
    db: Session,
    user_id: UUID,
    *,
    language: str = "en",
    page: int = 1,
    limit: int = 20,
) -> tuple[list[WarningData], int]:
    """Retrieve paginated warnings belonging to the account."""

    if page < 1 or limit < 1 or limit > 100:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_pagination",
        )

    filters = (
        ReportModerationAction.reported_user_id == user_id,
        ReportModerationAction.action
        == ModerationAction.WARNING.value,
    )

    # Count only warnings belonging to the authenticated user.
    total_count = db.scalar(
        select(func.count(ReportModerationAction.id))
        .where(*filters)
    ) or 0

    # Select only fields intended for the user.
    query = (
        select(
            ReportModerationAction.id,
            ReportModerationAction.created_at,
        )
        .where(*filters)
        .order_by(
            ReportModerationAction.created_at.desc(),
            ReportModerationAction.id.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    )

    records = db.execute(query).all()

    warning_message = translate(
        "notification.moderation_warning",
        language,
    )

    warnings = [
        WarningData(
            id=record.id,
            message=warning_message,
            created_at=record.created_at,
        )
        for record in records
    ]

    return warnings, total_count