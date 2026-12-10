
"""Administrator report moderation and account restriction services."""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.models.host import Host
from app.models.outbox_event import OutboxEvent
from app.models.user import User
from app.models.user_report import ReportStatus, UserReport
from app.models.report_moderation_action import (
    ModerationAction,
    ReportModerationAction,
)
from app.schemas.report_moderation import (
    ReportModerationRequest,
    ReportModerationActionData,
)
from app.services.admin_report_service import (
    validate_report_status_transition,
)
from app.services.refresh_token_service import (
    revoke_all_refresh_tokens,
)
from app.services.moderation_call_service import (
    terminate_calls_for_account,
)


RESTRICTIVE_ACTIONS = {
    ModerationAction.TEMPORARY_SUSPENSION,
    ModerationAction.PERMANENT_DEACTIVATION,
}


def _get_locked_report(
    db: Session,
    report_id: UUID,
) -> UserReport:
    """Retrieve and lock the report for moderation."""

    query = (
        select(UserReport)
        .where(UserReport.id == report_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    report = db.scalar(query)

    if report is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.report_not_found",
        )

    return report


def _get_locked_user(
    db: Session,
    user_id: UUID,
) -> User:
    """Retrieve and lock the reported account."""

    query = (
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    user = db.scalar(query)

    if user is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.reported_user_not_found",
        )

    return user


def _validate_administrator(
    db: Session,
    admin_id: UUID,
) -> None:
    """Ensure the administrator is currently authorized."""

    admin = db.get(
        User,
        admin_id,
        populate_existing=True,
    )

    if admin is None or not admin.is_active:
        raise LocalizedHTTPException(
            status_code=403,
            message_key="auth.admin_required",
        )

    if admin.role != "admin":
        raise LocalizedHTTPException(
            status_code=403,
            message_key="auth.admin_required",
        )

    if (
        admin.suspended_until is not None
        and admin.suspended_until > datetime.now(timezone.utc)
    ):
        raise LocalizedHTTPException(
            status_code=403,
            message_key="auth.account_suspended",
        )


def _resolve_report_status(
    action: ModerationAction,
) -> ReportStatus:
    """Determine the terminal status for a moderation action."""

    if action == ModerationAction.DISMISS:
        return ReportStatus.DISMISSED

    return ReportStatus.RESOLVED


def _apply_temporary_suspension(
    user: User,
    suspended_until: datetime | None,
    now: datetime,
) -> None:
    """Temporarily restrict an active account."""

    if not user.is_active:
        raise LocalizedHTTPException(
            status_code=409,
            message_key="reports.moderation_account_inactive",
        )

    if (
        suspended_until is None
        or suspended_until.tzinfo is None
        or suspended_until.utcoffset() is None
        or suspended_until <= now
    ):
        raise LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_suspension_expiry",
        )

    suspended_until = suspended_until.astimezone(
        timezone.utc
    )

    # Do not shorten an existing suspension.
    if (
        user.suspended_until is not None
        and user.suspended_until > suspended_until
    ):
        raise LocalizedHTTPException(
            status_code=409,
            message_key="reports.suspension_cannot_be_shortened",
        )

    user.suspended_until = suspended_until
    user.updated_at = now


def _apply_permanent_deactivation(
    db: Session,
    user: User,
    now: datetime,
) -> None:
    """Deactivate the account and its associated host profile."""

    user.is_active = False
    user.suspended_until = None
    user.updated_at = now

    query = (
        select(Host)
        .where(Host.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    host = db.scalar(query)

    if host is not None:
        host.is_active = False


def moderate_report(
    db: Session,
    report_id: UUID,
    admin_id: UUID,
    payload: ReportModerationRequest,
) -> ReportModerationActionData:
    """Perform a moderation action and create its audit record.

    The calling endpoint must authenticate the administrator
    and manage the database transaction.

    Account restrictions, refresh token revocation, call
    termination requests, report updates and audit records
    are persisted within the same transaction.

    This service does not commit, roll back or perform
    external network operations.
    """

    _validate_administrator(db, admin_id)

    report = _get_locked_report(
        db,
        report_id,
    )

    previous_status = ReportStatus(report.status)

    # Moderation is only permitted after a report enters review.
    if previous_status != ReportStatus.UNDER_REVIEW:
        raise LocalizedHTTPException(
            status_code=409,
            message_key="reports.moderation_requires_review",
        )

    new_status = _resolve_report_status(
        payload.action
    )

    validate_report_status_transition(
        current_status=previous_status,
        new_status=new_status,
    )

    reported_user = _get_locked_user(
        db,
        report.reported_user_id,
    )

    now = datetime.now(timezone.utc)

    previous_is_active = reported_user.is_active
    previous_suspended_until = (
        reported_user.suspended_until
    )

    if payload.action in RESTRICTIVE_ACTIONS:

        # Prevent administrators from restricting themselves.
        if reported_user.id == admin_id:
            raise LocalizedHTTPException(
                status_code=403,
                message_key="reports.moderation_self_restriction",
            )

        # Administrator accounts require a separate trusted
        # administrative account-management workflow.
        if reported_user.role == "admin":
            raise LocalizedHTTPException(
                status_code=403,
                message_key="reports.moderation_admin_protected",
            )

    if payload.action == ModerationAction.TEMPORARY_SUSPENSION:
        _apply_temporary_suspension(
            user=reported_user,
            suspended_until=payload.suspended_until,
            now=now,
        )

    elif payload.action == ModerationAction.PERMANENT_DEACTIVATION:
        _apply_permanent_deactivation(
            db=db,
            user=reported_user,
            now=now,
        )

    # Dismiss, warning and close do not modify account access.

    if payload.action in RESTRICTIVE_ACTIONS:

        revoke_all_refresh_tokens(
            db=db,
            user_id=reported_user.id,
            now=now,
        )

        terminate_calls_for_account(
            db=db,
            user_id=reported_user.id,
            now=now,
        )

    # Update the report review information.
    report.status = new_status.value
    report.reviewed_by = admin_id
    report.reviewed_at = now
    report.updated_at = now

    # Preserve existing admin notes. The moderation reason
    # is stored separately in the historical audit record.

    audit = ReportModerationAction(
        report_id=report.id,
        admin_id=admin_id,
        reported_user_id=reported_user.id,
        action=payload.action.value,
        reason=payload.reason,
        previous_status=previous_status.value,
        new_status=new_status.value,
        previous_admin_notes=report.admin_notes,
        new_admin_notes=report.admin_notes,
        previous_is_active=previous_is_active,
        new_is_active=reported_user.is_active,
        previous_suspended_until=previous_suspended_until,
        new_suspended_until=reported_user.suspended_until,
        created_at=now,
    )


    db.add(audit)
    db.flush()
    db.refresh(audit)

    # Queue a warning notification for the reported account.
    # The event is persisted in the same moderation transaction.
    if payload.action == ModerationAction.WARNING:
        warning_event = OutboxEvent(
            event_type="moderation.warning",
            aggregate_id=audit.id,
            payload={
                "target_type": "user",
                "target_id": str(reported_user.id),
                "warning_id": str(audit.id),
                "message": (
                    "You have received a warning for violating "
                    "Emotalker community guidelines."
                ),
                "created_at": now.isoformat(),
            },
        )

        db.add(warning_event)
        db.flush()

    return ReportModerationActionData.model_validate(
        audit
    )

def get_report_moderation_history(
    db: Session,
    report_id: UUID,
    *,
    page: int = 1,
    limit: int = 20,
) -> tuple[list[ReportModerationActionData], int]:
    """Retrieve paginated moderation history for a report.

    The calling endpoint must verify administrator permissions.

    Returns the audit records and total record count.
    """

    from sqlalchemy import func

    if page < 1 or limit < 1 or limit > 100:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_pagination",
        )

    report_exists = db.scalar(
        select(UserReport.id).where(
            UserReport.id == report_id
        )
    )

    if report_exists is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="reports.report_not_found",
        )

    total_count = db.scalar(
        select(func.count(ReportModerationAction.id))
        .where(
            ReportModerationAction.report_id == report_id
        )
    ) or 0

    query = (
        select(ReportModerationAction)
        .where(
            ReportModerationAction.report_id == report_id
        )
        .order_by(
            ReportModerationAction.created_at.desc(),
            ReportModerationAction.id.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    )

    records = db.scalars(query).all()

    return (
        [
            ReportModerationActionData.model_validate(record)
            for record in records
        ],
        total_count,
    )
