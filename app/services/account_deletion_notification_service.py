"""Schedule durable account deletion email notifications."""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.outbox_event import OutboxEvent
from app.models.user import User
from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
)


EMAIL_EVENT_PREFIX = "account_deletion.email."

EMAIL_EVENT_TYPES = frozenset(
    f"{EMAIL_EVENT_PREFIX}{kind.value}"
    for kind in AccountDeletionEmailType
)


def _validate_timestamp(value: datetime) -> None:
    """Require timezone-aware notification timestamps."""

    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(
            "Notification timestamps must include a timezone."
        )


def _queue_event(
    db: Session,
    *,
    user: User,
    email_type: AccountDeletionEmailType,
    requested_at: datetime,
    recovery_deadline: datetime,
    available_at: datetime,
) -> None:
    """Add an event to the caller's database transaction."""

    for timestamp in (
        requested_at,
        recovery_deadline,
        available_at,
    ):
        _validate_timestamp(timestamp)

    if recovery_deadline <= requested_at:
        raise ValueError(
            "Recovery deadline must follow the deletion request."
        )

    db.add(
        OutboxEvent(
            event_type=(
                f"{EMAIL_EVENT_PREFIX}{email_type.value}"
            ),
            aggregate_id=user.id,
            payload={
                "user_id": str(user.id),
                "deletion_requested_at": (
                    requested_at.isoformat()
                ),
                "recovery_deadline": (
                    recovery_deadline.isoformat()
                ),
            },
            available_at=available_at,
        )
    )


def queue_deletion_request_notifications(
    db: Session,
    *,
    user: User,
    requested_at: datetime,
    recovery_deadline: datetime,
    config: Settings | None = None,
) -> int:
    """Queue confirmation and optional recovery reminders.

    Call only when a new deletion request is created.
    The caller owns the database transaction.
    """

    config = config if config is not None else settings

    if not config.ACCOUNT_DELETION_EMAIL_ENABLED:
        return 0

    _validate_timestamp(requested_at)
    _validate_timestamp(recovery_deadline)

    if recovery_deadline <= requested_at:
        raise ValueError("Invalid recovery deadline.")

    schedule = [
        (
            AccountDeletionEmailType.REQUEST,
            requested_at,
        ),
    ]

    if config.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED:
        reminder_at = recovery_deadline - timedelta(
            days=config.ACCOUNT_DELETION_EMAIL_REMINDER_DAYS
        )

        final_reminder_at = recovery_deadline - timedelta(
            hours=(
                config.ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS
            )
        )

        if not (
            requested_at
            < reminder_at
            < final_reminder_at
            < recovery_deadline
        ):
            raise ValueError(
                "Invalid account deletion reminder schedule."
            )

        schedule.extend([
            (
                AccountDeletionEmailType.REMINDER,
                reminder_at,
            ),
            (
                AccountDeletionEmailType.FINAL_REMINDER,
                final_reminder_at,
            ),
        ])

    for email_type, available_at in schedule:
        _queue_event(
            db,
            user=user,
            email_type=email_type,
            requested_at=requested_at,
            recovery_deadline=recovery_deadline,
            available_at=available_at,
        )

    return len(schedule)


def queue_recovery_notification(
    db: Session,
    *,
    user: User,
    requested_at: datetime,
    recovery_deadline: datetime,
    recovered_at: datetime,
    config: Settings | None = None,
) -> int:
    """Queue confirmation after successful account recovery."""

    config = config if config is not None else settings

    if not config.ACCOUNT_DELETION_EMAIL_ENABLED:
        return 0

    for timestamp in (
        requested_at,
        recovery_deadline,
        recovered_at,
    ):
        _validate_timestamp(timestamp)

    if not (
        requested_at <= recovered_at < recovery_deadline
    ):
        raise ValueError(
            "Recovery must occur within the recovery period."
        )

    _queue_event(
        db,
        user=user,
        email_type=AccountDeletionEmailType.RECOVERED,
        requested_at=requested_at,
        recovery_deadline=recovery_deadline,
        available_at=recovered_at,
    )

    return 1


def queue_deletion_completed_notification(
    db: Session,
    *,
    user: User,
    requested_at: datetime,
    recovery_deadline: datetime,
    deleted_at: datetime,
    config: Settings | None = None,
) -> int:
    """Queue confirmation after successful soft deletion."""

    config = config if config is not None else settings

    if not config.ACCOUNT_DELETION_EMAIL_ENABLED:
        return 0

    for timestamp in (
        requested_at,
        recovery_deadline,
        deleted_at,
    ):
        _validate_timestamp(timestamp)

    if deleted_at < recovery_deadline:
        raise ValueError(
            "Account deletion cannot complete before the deadline."
        )

    _queue_event(
        db,
        user=user,
        email_type=AccountDeletionEmailType.COMPLETED,
        requested_at=requested_at,
        recovery_deadline=recovery_deadline,
        available_at=deleted_at,
    )

    return 1
