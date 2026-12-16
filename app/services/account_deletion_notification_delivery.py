"""Deliver eligible account deletion email notifications."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User

from app.services.email_service import (
    is_email_provider_enabled,
)

from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
    send_account_deletion_email,
)

from app.services.account_deletion_notification_eligibility import (
    InvalidNotificationEventError,
    parse_notification_event,
    evaluate_notification_eligibility,
)


class NotificationDeliveryStatus(StrEnum):
    SENT = "sent"
    SUPPRESSED = "suppressed"
    REJECTED = "rejected"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class NotificationDeliveryResult:
    status: NotificationDeliveryStatus
    reason: str
    retry_after_seconds: int | None = None


def deliver_account_deletion_notification(
    db: Session,
    *,
    event_type: str,
    aggregate_id: UUID,
    payload: dict,
    idempotency_key: str | None = None,
) -> NotificationDeliveryResult:
    """Validate current account state and attempt email delivery.

    The caller owns the database session.

    Delivery exceptions propagate to the worker for retry.
    This function does not commit or update outbox records.
    """

    try:
        event = parse_notification_event(
            event_type,
            aggregate_id,
            payload,
        )

    except InvalidNotificationEventError:
        return NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "invalid_notification_event",
        )

    user = db.get(
        User,
        event.user_id,
        populate_existing=True,
    )

    eligibility = evaluate_notification_eligibility(
        event,
        user,
        now=datetime.now(timezone.utc),
    )

    if not eligibility.eligible:
        return NotificationDeliveryResult(
            NotificationDeliveryStatus.SUPPRESSED,
            eligibility.reason,
        )

    if not settings.ACCOUNT_DELETION_EMAIL_ENABLED:
        return NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "notifications_disabled",
        )

    if event.email_type in {
        AccountDeletionEmailType.REMINDER,
        AccountDeletionEmailType.FINAL_REMINDER,
    }:
        if not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED:
            return NotificationDeliveryResult(
                NotificationDeliveryStatus.DEFERRED,
                "reminders_disabled",
            )

    if not is_email_provider_enabled(settings):
        return NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            f"{settings.EMAIL_PROVIDER}_disabled",
        )

    if (
        not isinstance(user.email, str)
        or not user.email.strip()
    ):
        return NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "missing_recipient_email",
        )

    email_options = {}

    if idempotency_key is not None:
        email_options["idempotency_key"] = idempotency_key

    send_account_deletion_email(
        recipient=user.email,
        email_type=event.email_type,
        language=user.preferred_language,
        recovery_deadline=event.recovery_deadline,
        **email_options,
    )

    return NotificationDeliveryResult(
        NotificationDeliveryStatus.SENT,
        "email_sent",
    )
