
"""Internal business logic for administrator report retrieval.

These functions must only be called by authorized administrator
endpoints. They do not perform authentication themselves.
"""

from math import ceil
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased
from datetime import datetime, timezone

from app.core.exceptions import LocalizedHTTPException
from app.models.user import User
from app.models.user_report import ReportStatus, UserReport
from app.schemas.admin_report import (
    AdminReportAccountData,
    AdminReportDetail,
    AdminReportFilters,
    AdminReportListItem,
    AdminReportUpdate,
)
from app.schemas.user_report import ReportPagination
from app.models.report_moderation_action import (
    ReportAuditAction,
    ReportModerationAction,
)

def _build_report_query(
    *,
    include_details: bool = False,
):
    """Build a query joining reporter and reported accounts."""

    reporter = aliased(User, name="reporter")
    reported = aliased(User, name="reported")

    columns = [
        UserReport.id,
        UserReport.call_id,
        UserReport.reason,
        UserReport.status,
        UserReport.reviewed_by,
        UserReport.reviewed_at,
        UserReport.created_at,
        UserReport.updated_at,

        reporter.id.label("reporter_id"),
        reporter.name.label("reporter_name"),
        reporter.profile_picture.label(
            "reporter_profile_picture"
        ),
        reporter.is_active.label(
            "reporter_is_active"
        ),

        reported.id.label("reported_user_id"),
        reported.name.label("reported_name"),
        reported.profile_picture.label(
            "reported_profile_picture"
        ),
        reported.is_active.label(
            "reported_is_active"
        ),
    ]

    if include_details:
        columns.extend(
            [
                UserReport.description,
                UserReport.admin_notes,
            ]
        )

    return (
        select(*columns)
        .select_from(UserReport)
        .join(
            reporter,
            reporter.id == UserReport.reporter_id,
        )
        .join(
            reported,
            reported.id == UserReport.reported_user_id,
        )
    )


def _build_report_filters(
    filters: AdminReportFilters,
) -> list:
    """Build SQL conditions from validated report filters."""

    conditions = []

    if filters.status is not None:
        conditions.append(
            UserReport.status == filters.status.value
        )

    if filters.reason is not None:
        conditions.append(
            UserReport.reason == filters.reason.value
        )

    if filters.reported_user_id is not None:
        conditions.append(
            UserReport.reported_user_id
            == filters.reported_user_id
        )

    return conditions


def _serialize_report(row) -> AdminReportListItem:
    """Convert a database result into an admin list item."""

    return AdminReportListItem(
        id=row["id"],

        reporter=AdminReportAccountData(
            id=row["reporter_id"],
            name=row["reporter_name"],
            profile_picture=row[
                "reporter_profile_picture"
            ],
            is_active=row["reporter_is_active"],
        ),

        reported_user=AdminReportAccountData(
            id=row["reported_user_id"],
            name=row["reported_name"],
            profile_picture=row[
                "reported_profile_picture"
            ],
            is_active=row["reported_is_active"],
        ),

        call_id=row["call_id"],
        reason=row["reason"],
        status=row["status"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def get_admin_reports(
    db: Session,
    filters: AdminReportFilters,
) -> tuple[
    list[AdminReportListItem],
    ReportPagination,
]:
    """Retrieve a filtered and paginated list of reports."""

    conditions = _build_report_filters(filters)

    count_query = (
        select(func.count(UserReport.id))
        .select_from(UserReport)
        .where(*conditions)
    )

    total_count = db.scalar(count_query) or 0

    query = (
        _build_report_query()
        .where(*conditions)
        .order_by(
            UserReport.created_at.desc(),
            UserReport.id.desc(),
        )
        .offset(
            (filters.page - 1) * filters.limit
        )
        .limit(filters.limit)
    )

    rows = db.execute(query).mappings().all()

    items = [
        _serialize_report(row)
        for row in rows
    ]

    pagination = ReportPagination(
        page=filters.page,
        limit=filters.limit,
        total_count=total_count,
        total_pages=ceil(
            total_count / filters.limit
        ),
    )

    return items, pagination


def get_admin_report_detail(
    db: Session,
    report_id: UUID,
) -> AdminReportDetail:
    """Retrieve the complete details of a single report."""

    query = (
        _build_report_query(include_details=True)
        .where(UserReport.id == report_id)
    )

    row = (
        db.execute(query)
        .mappings()
        .one_or_none()
    )

    if row is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.report_not_found",
        )

    summary = _serialize_report(row)

    return AdminReportDetail(
        **summary.model_dump(),
        description=row["description"],
        admin_notes=row["admin_notes"],
    )

# ---------------------------------------------------------
# Administrator report review
# ---------------------------------------------------------

ALLOWED_STATUS_TRANSITIONS = {
    ReportStatus.PENDING: {
        ReportStatus.UNDER_REVIEW,
    },
    ReportStatus.UNDER_REVIEW: {
        ReportStatus.RESOLVED,
        ReportStatus.DISMISSED,
    },
    ReportStatus.RESOLVED: set(),
    ReportStatus.DISMISSED: set(),
}


def validate_report_status_transition(
    current_status: ReportStatus,
    new_status: ReportStatus,
) -> None:
    """Validate a requested report status transition."""

    if current_status == new_status:
        return

    allowed_statuses = ALLOWED_STATUS_TRANSITIONS[
        current_status
    ]

    if new_status not in allowed_statuses:
        raise LocalizedHTTPException(
            status_code=409,
            message_key="reports.invalid_status_transition",
        )


def update_admin_report(
    db: Session,
    report_id: UUID,
    reviewer_id: UUID,
    payload: AdminReportUpdate,
) -> AdminReportDetail:
    """Update a report and record its review audit history.

    The calling route must verify administrator permissions
    and manage the database transaction.
    """

    query = (
        select(UserReport)
        .where(UserReport.id == report_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    report = db.execute(query).scalar_one_or_none()

    if report is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.report_not_found",
        )

    previous_status = report.status
    previous_admin_notes = report.admin_notes

    changed = False

    if "status" in payload.model_fields_set:
        current_status = ReportStatus(report.status)
        new_status = payload.status

        if new_status is None:
            raise LocalizedHTTPException(
                status_code=422,
                message_key="reports.invalid_status_transition",
            )

        validate_report_status_transition(
            current_status=current_status,
            new_status=new_status,
        )

        if current_status != new_status:
            report.status = new_status.value
            changed = True

    if "admin_notes" in payload.model_fields_set:
        if report.admin_notes != payload.admin_notes:
            report.admin_notes = payload.admin_notes
            changed = True

    if changed:
        now = datetime.now(timezone.utc)

        report.reviewed_by = reviewer_id
        report.reviewed_at = now
        report.updated_at = now

        audit_record = ReportModerationAction(
            report_id=report.id,
            admin_id=reviewer_id,
            reported_user_id=report.reported_user_id,
            action=ReportAuditAction.REVIEW_UPDATE.value,
            reason="Administrator report review updated",
            previous_status=previous_status,
            new_status=report.status,
            previous_admin_notes=previous_admin_notes,
            new_admin_notes=report.admin_notes,
            previous_is_active=None,
            new_is_active=None,
            previous_suspended_until=None,
            new_suspended_until=None,
            created_at=now,
        )

        db.add(audit_record)
        db.flush()

    return get_admin_report_detail(
        db=db,
        report_id=report_id,
    )
