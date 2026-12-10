"""Business logic for user and host reporting."""

from math import ceil
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.models.call import Call
from app.models.host import Host
from app.models.user import User
from app.models.user_report import ReportStatus, UserReport
from app.schemas.user_report import (
    ReportCreate,
    ReportedAccountData,
    ReportListItem,
    ReportPagination,
)


def validate_reported_user(
    db: Session,
    reported_user_id: UUID,
) -> User:
    """Verify that the reported account exists."""

    reported_user = db.get(User, reported_user_id)

    if reported_user is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.reported_user_not_found",
        )

    return reported_user


def validate_call_participants(
    db: Session,
    call_id: UUID,
    reporter_id: UUID,
    reported_user_id: UUID,
) -> None:
    """Verify that both accounts participated in the call."""

    participants = db.execute(
        select(Call.caller_id, Host.user_id)
        .join(Host, Host.id == Call.host_id)
        .where(Call.id == call_id)
    ).one_or_none()

    if participants is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.call_not_found",
        )

    caller_id, host_user_id = participants

    if reporter_id not in {caller_id, host_user_id}:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.call_not_found",
        )

    if (
        reporter_id == reported_user_id
        or {reporter_id, reported_user_id}
        != {caller_id, host_user_id}
    ):
        raise LocalizedHTTPException(
            status_code=403,
            message_key="reports.invalid_call_participants",
        )


def create_report(
    db: Session,
    reporter_id: UUID,
    payload: ReportCreate,
) -> UserReport:
    """Create a report; the calling route owns the transaction."""

    if reporter_id == payload.reported_user_id:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="reports.self_report_not_allowed",
        )

    validate_reported_user(
        db,
        payload.reported_user_id,
    )

    if payload.call_id is not None:
        validate_call_participants(
            db=db,
            call_id=payload.call_id,
            reporter_id=reporter_id,
            reported_user_id=payload.reported_user_id,
        )

    report = UserReport(
        reporter_id=reporter_id,
        reported_user_id=payload.reported_user_id,
        call_id=payload.call_id,
        reason=payload.reason.value,
        description=payload.description,
        status=ReportStatus.PENDING.value,
    )

    db.add(report)
    db.flush()
    db.refresh(report)

    return report


def get_my_reports(
    db: Session,
    reporter_id: UUID,
    *,
    page: int = 1,
    limit: int = 20,
) -> tuple[list[ReportListItem], ReportPagination]:
    """Retrieve only reports submitted by the given account."""

    if page < 1 or not 1 <= limit <= 100:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_pagination",
        )

    owner_filter = UserReport.reporter_id == reporter_id

    total_count = db.scalar(
        select(func.count(UserReport.id))
        .where(owner_filter)
    ) or 0

    rows = db.execute(
        select(
            UserReport.id,
            UserReport.reported_user_id,
            UserReport.call_id,
            UserReport.reason,
            UserReport.description,
            UserReport.status,
            UserReport.created_at,
            UserReport.updated_at,
            User.name.label("reported_name"),
            User.profile_picture.label(
                "reported_profile_picture"
            ),
        )
        .join(
            User,
            User.id == UserReport.reported_user_id,
        )
        .where(owner_filter)
        .order_by(
            UserReport.created_at.desc(),
            UserReport.id.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    ).mappings().all()

    items = [
        ReportListItem(
            id=row["id"],
            reported_user=ReportedAccountData(
                id=row["reported_user_id"],
                name=row["reported_name"],
                profile_picture=row[
                    "reported_profile_picture"
                ],
            ),
            call_id=row["call_id"],
            reason=row["reason"],
            description=row["description"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in rows
    ]

    pagination = ReportPagination(
        page=page,
        limit=limit,
        total_count=total_count,
        total_pages=ceil(total_count / limit),
    )

    return items, pagination