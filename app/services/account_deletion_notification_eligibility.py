"""Validate account deletion notifications before delivery."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.models.user import User

from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
    DEADLINE_EMAIL_TYPES,
)

from app.services.account_deletion_notification_service import (
    EMAIL_EVENT_PREFIX,
    EMAIL_EVENT_TYPES,
)


class InvalidNotificationEventError(ValueError):
    """Malformed or unsupported notification event."""


@dataclass(frozen=True)
class NotificationEvent:
    user_id: UUID
    email_type: AccountDeletionEmailType
    requested_at: datetime
    recovery_deadline: datetime


@dataclass(frozen=True)
class NotificationEligibility:
    eligible: bool
    reason: str


def _parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise InvalidNotificationEventError(
            "Invalid notification timestamp."
        )

    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidNotificationEventError(
            "Invalid notification timestamp."
        ) from None

    if (
        timestamp.tzinfo is None
        or timestamp.utcoffset() is None
    ):
        raise InvalidNotificationEventError(
            "Notification timestamp requires a timezone."
        )

    return timestamp


def parse_notification_event(
    event_type: str,
    aggregate_id: UUID,
    payload: dict,
) -> NotificationEvent:
    """Validate event type, identity and lifecycle timestamps."""

    if (
        not isinstance(event_type, str)
        or event_type not in EMAIL_EVENT_TYPES
    ):
        raise InvalidNotificationEventError(
            "Unsupported notification event type."
        )

    if not isinstance(payload, dict):
        raise InvalidNotificationEventError(
            "Invalid notification payload."
        )

    if set(payload) != {
        "user_id",
        "deletion_requested_at",
        "recovery_deadline",
    }:
        raise InvalidNotificationEventError(
            "Invalid notification payload fields."
        )

    if not isinstance(payload["user_id"], str):
        raise InvalidNotificationEventError(
            "Invalid notification user ID."
        )

    try:
        user_id = UUID(payload["user_id"])
    except (ValueError, TypeError, AttributeError):
        raise InvalidNotificationEventError(
            "Invalid notification user ID."
        ) from None

    if user_id != aggregate_id:
        raise InvalidNotificationEventError(
            "Notification user ID does not match aggregate."
        )

    requested_at = _parse_timestamp(
        payload["deletion_requested_at"]
    )

    recovery_deadline = _parse_timestamp(
        payload["recovery_deadline"]
    )

    if recovery_deadline <= requested_at:
        raise InvalidNotificationEventError(
            "Invalid notification recovery period."
        )

    email_type = AccountDeletionEmailType(
        event_type.removeprefix(EMAIL_EVENT_PREFIX)
    )

    return NotificationEvent(
        user_id=user_id,
        email_type=email_type,
        requested_at=requested_at,
        recovery_deadline=recovery_deadline,
    )


def evaluate_notification_eligibility(
    event: NotificationEvent,
    user: User | None,
    *,
    now: datetime,
) -> NotificationEligibility:
    """Check current account state without sending an email."""

    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise ValueError(
            "Current time must include a timezone."
        )

    if user is None:
        return NotificationEligibility(
            False, "user_not_found"
        )

    if user.id != event.user_id:
        return NotificationEligibility(
            False, "user_mismatch"
        )

    if now < event.requested_at:
        return NotificationEligibility(
            False, "request_in_future"
        )

    matching_request = (
        user.deletion_requested_at == event.requested_at
        and user.scheduled_deletion_at
        == event.recovery_deadline
    )

    if event.email_type in DEADLINE_EMAIL_TYPES:

        if user.deleted_at is not None:
            return NotificationEligibility(
                False, "account_deleted"
            )

        if not user.is_deletion_requested:
            return NotificationEligibility(
                False, "request_not_pending"
            )

        if not matching_request:
            return NotificationEligibility(
                False, "request_superseded"
            )

        if now >= event.recovery_deadline:
            return NotificationEligibility(
                False, "recovery_period_expired"
            )

        if not user.is_active:
            return NotificationEligibility(
                False, "account_inactive"
            )

        return NotificationEligibility(
            True, "eligible"
        )

    if event.email_type == AccountDeletionEmailType.RECOVERED:

        if (
            not user.is_active
            or user.is_deletion_requested
            or user.deleted_at is not None
            or user.deletion_requested_at is not None
            or user.scheduled_deletion_at is not None
        ):
            return NotificationEligibility(
                False, "account_not_recovered"
            )

        if user.tokens_invalidated_at != event.requested_at:
            return NotificationEligibility(
                False, "recovery_superseded"
            )

        return NotificationEligibility(
            True, "eligible"
        )

    if event.email_type == AccountDeletionEmailType.COMPLETED:

        if (
            user.is_active
            or user.is_deletion_requested
            or user.deleted_at is None
        ):
            return NotificationEligibility(
                False, "account_not_deleted"
            )

        if not matching_request:
            return NotificationEligibility(
                False, "request_superseded"
            )

        if not (
            event.recovery_deadline <= user.deleted_at <= now
        ):
            return NotificationEligibility(
                False, "invalid_completion_timestamp"
            )

        return NotificationEligibility(
            True, "eligible"
        )

    raise InvalidNotificationEventError(
        "Unsupported notification email type."
    )
