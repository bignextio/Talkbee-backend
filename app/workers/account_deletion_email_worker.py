"""Process durable account deletion email notifications."""

import asyncio
import logging

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.outbox_event import OutboxEvent

from app.services.account_deletion_notification_service import (
    EMAIL_EVENT_PREFIX,
)

from app.services.account_deletion_notification_delivery import (
    NotificationDeliveryResult,
    NotificationDeliveryStatus,
    deliver_account_deletion_notification,
)

from app.services.email_service import (
    EmailConfigurationError,
    EmailDeliveryError,
    EmailPermanentDeliveryError,
    EmailProviderCooldownError,
    EmailRateLimitError,
    EmailQuotaExceededError,
    EmailDisabledError,
    EmailValidationError,
    is_email_provider_enabled,
)


log = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 5
LEASE_SECONDS = 300
MAX_RETRY_DELAY_SECONDS = 300
DEFER_DELAY_SECONDS = 300


@dataclass(frozen=True)
class ClaimedEmailEvent:
    event_id: UUID
    event_type: str
    aggregate_id: UUID
    payload: object
    attempts: int
    lease_until: datetime


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _retry_delay(attempts: int) -> int:
    return min(
        MAX_RETRY_DELAY_SECONDS,
        2 ** min(max(attempts, 1), 9),
    )


def _claim() -> ClaimedEmailEvent | None:
    """Claim one due email event using a database lease."""

    with SessionLocal() as db:
        now = _utc_now()

        event = db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                OutboxEvent.available_at <= now,
                OutboxEvent.event_type.startswith(
                    EMAIL_EVENT_PREFIX,
                    autoescape=True,
                ),
            )
            .order_by(
                OutboxEvent.available_at,
                OutboxEvent.id,
            )
            .with_for_update(skip_locked=True)
            .limit(1)
        )

        if event is None:
            return None

        event.attempts += 1

        lease_until = now + timedelta(
            seconds=LEASE_SECONDS
        )

        event.available_at = lease_until

        claimed = ClaimedEmailEvent(
            event_id=event.id,
            event_type=event.event_type,
            aggregate_id=event.aggregate_id,
            payload=event.payload,
            attempts=event.attempts,
            lease_until=lease_until,
        )

        db.commit()

        return claimed


def _owns_claim(
    event: OutboxEvent | None,
    claimed: ClaimedEmailEvent,
    *,
    now: datetime,
) -> bool:
    """Reject expired or superseded processing leases."""

    return (
        event is not None
        and event.published_at is None
        and event.event_type == claimed.event_type
        and event.aggregate_id == claimed.aggregate_id
        and event.attempts == claimed.attempts
        and event.available_at == claimed.lease_until
        and now < claimed.lease_until
    )


def _deliver(
    claimed: ClaimedEmailEvent,
) -> NotificationDeliveryResult | None:
    """Check lease ownership before attempting delivery."""

    with SessionLocal() as db:
        event = db.get(
            OutboxEvent,
            claimed.event_id,
            populate_existing=True,
        )

        if not _owns_claim(
            event,
            claimed,
            now=_utc_now(),
        ):
            return None

        return deliver_account_deletion_notification(
            db,
            event_type=claimed.event_type,
            aggregate_id=claimed.aggregate_id,
            payload=claimed.payload,
            idempotency_key=(
                f"account-deletion-email/{claimed.event_id}"
            ),
        )


def _mark(
    claimed: ClaimedEmailEvent,
    *,
    result: NotificationDeliveryResult | None = None,
    error: str | None = None,
) -> bool:
    """Persist delivery outcome only for the current lease."""

    if (result is None) == (error is None):
        raise ValueError(
            "Exactly one result or error is required."
        )

    with SessionLocal() as db:
        event = db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == claimed.event_id
            )
            .with_for_update()
        )

        now = _utc_now()

        if not _owns_claim(
            event,
            claimed,
            now=now,
        ):
            return False

        if error is not None:
            event.delivery_failures += 1

            if (
                event.delivery_failures
                >= settings.ACCOUNT_DELETION_EMAIL_MAX_FAILURES
            ):
                event.published_at = now

                event.last_error = (
                    f"failed:retry_limit_exceeded:{error}"
                )[:2000]

            else:
                event.last_error = (
                    f"retry:{error}"[:2000]
                )

                event.available_at = now + timedelta(
                    seconds=_retry_delay(
                        event.delivery_failures
                    )
                )

        elif result.status == (
            NotificationDeliveryStatus.SENT
        ):
            event.published_at = now
            event.last_error = None

        elif result.status in {
            NotificationDeliveryStatus.SUPPRESSED,
            NotificationDeliveryStatus.REJECTED,
        }:
            event.published_at = now

            event.last_error = (
                f"{result.status.value}:"
                f"{result.reason}"
            )[:2000]

        elif result.status == (
            NotificationDeliveryStatus.DEFERRED
        ):
            event.last_error = (
                f"deferred:{result.reason}"
            )[:2000]

            delay = (
                result.retry_after_seconds
                if result.retry_after_seconds is not None
                else DEFER_DELAY_SECONDS
            )

            if type(delay) is not int or delay < 0:
                raise ValueError("Invalid email deferral delay.")

            event.available_at = now + timedelta(
                seconds=delay
            )

        else:
            raise ValueError(
                "Unsupported notification delivery result."
            )

        db.commit()

        return True


def _process_one() -> bool:
    """Process one email event without exposing private data."""

    claimed = _claim()

    if claimed is None:
        return False

    try:
        result = _deliver(claimed)

    except EmailValidationError:
        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "invalid_email_message",
        )

    except EmailDisabledError:
        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            f"{settings.EMAIL_PROVIDER}_disabled",
        )

    except EmailConfigurationError:
        log.warning(
            "Account deletion email configuration invalid"
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            f"{settings.EMAIL_PROVIDER}_configuration_error",
        )

    except EmailPermanentDeliveryError:
        log.warning(
            "Email provider permanently rejected delivery"
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "permanent_delivery_failure",
        )

    except EmailProviderCooldownError as exc:
        log.warning(
            "Email provider delivery temporarily restricted"
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "provider_cooldown",
            retry_after_seconds=exc.retry_after_seconds,
        )

    except EmailRateLimitError as exc:
        log.warning(
            "Email provider rate limit exceeded"
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "provider_rate_limited",
            retry_after_seconds=max(
                60,
                exc.retry_after_seconds or 0,
            ),
        )

    except EmailQuotaExceededError as exc:
        log.warning(
            "Email provider sending quota exceeded"
        )

        fallback = (
            3600
            if exc.quota_period == "daily"
            else 86400
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            f"provider_{exc.quota_period}_quota_exceeded",
            retry_after_seconds=max(
                fallback,
                exc.retry_after_seconds or 0,
            ),
        )

    except EmailDeliveryError as exc:
        error_type = type(exc).__name__

        log.warning(
            "Account deletion email delivery failed "
            "(%s)",
            error_type,
        )

        marked = _mark(
            claimed,
            error=error_type,
        )

        if not marked:
            log.warning(
                "Email retry result ignored: "
                "processing lease lost"
            )

        return True

    except SQLAlchemyError as exc:
        log.warning(
            "Account deletion email database error (%s)",
            type(exc).__name__,
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "database_error",
        )

    except Exception as exc:
        log.warning(
            "Unexpected account deletion email error (%s)",
            type(exc).__name__,
        )

        result = NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "unexpected_delivery_error",
        )

    if result is None:
        log.warning(
            "Email delivery skipped: "
            "processing lease lost"
        )

        return True

    marked = _mark(
        claimed,
        result=result,
    )

    if not marked:
        log.warning(
            "Email delivery result ignored: "
            "processing lease lost"
        )

    return True


async def run():
    """Continuously process scheduled account deletion emails."""

    log.info(
        "Account deletion email worker started"
    )

    try:
        while True:
            try:
                if (
                    not settings.ACCOUNT_DELETION_EMAIL_ENABLED
                    or not is_email_provider_enabled(settings)
                ):
                    await asyncio.sleep(
                        POLL_INTERVAL_SECONDS
                    )
                    continue

                processed = await asyncio.to_thread(
                    _process_one
                )

                if not processed:
                    await asyncio.sleep(
                        POLL_INTERVAL_SECONDS
                    )

            except Exception as exc:
                log.warning(
                    "Account deletion email worker "
                    "cycle failed (%s)",
                    type(exc).__name__,
                )

                await asyncio.sleep(
                    POLL_INTERVAL_SECONDS
                )

    finally:
        log.info(
            "Account deletion email worker stopped"
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
