"""Unit tests for the account deletion email worker."""

import asyncio

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, MagicMock, AsyncMock
from uuid import uuid4

import pytest

from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError

from app.models.outbox_event import OutboxEvent

from app.workers import (
    account_deletion_email_worker as worker,
)

from app.services.account_deletion_notification_delivery import (
    NotificationDeliveryResult,
    NotificationDeliveryStatus,
)

from app.services.email_service import (
    EmailDeliveryError,
    EmailValidationError,
    EmailConfigurationError,
)


NOW = datetime(
    2026, 12, 15, 10, 0,
    tzinfo=timezone.utc,
)

LEASE_UNTIL = NOW + timedelta(
    seconds=worker.LEASE_SECONDS
)


@pytest.fixture(autouse=True)
def safety(monkeypatch):
    smtp = Mock(
        side_effect=AssertionError(
            "Real SMTP is forbidden"
        )
    )

    smtp_ssl = Mock(
        side_effect=AssertionError(
            "Real SMTP SSL is forbidden"
        )
    )

    monkeypatch.setattr("smtplib.SMTP", smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", smtp_ssl)

    monkeypatch.setattr(
        worker,
        "_utc_now",
        lambda: NOW,
    )

    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        False,
    )

    monkeypatch.setattr(
        worker.settings,
        "SMTP_ENABLED",
        False,
    )

    # Isolate tests from real provider configuration.
    from pydantic import SecretStr

    monkeypatch.setattr(
        worker.settings,
        "EMAIL_PROVIDER",
        "smtp",
    )

    monkeypatch.setattr(
        worker.settings,
        "RESEND_ENABLED",
        False,
    )

    monkeypatch.setattr(
        worker.settings,
        "RESEND_API_KEY",
        SecretStr("fake-worker-test-key"),
    )

    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        False,
    )

    # Prevent real Resend HTTP requests.
    http_request = Mock(
        side_effect=AssertionError(
            "Real HTTP requests are forbidden"
        )
    )

    http_send = Mock(
        side_effect=AssertionError(
            "Real HTTP transport is forbidden"
        )
    )

    monkeypatch.setattr(
        "requests.sessions.Session.request",
        http_request,
    )

    monkeypatch.setattr(
        "requests.sessions.Session.send",
        http_send,
    )

    yield

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()
    http_request.assert_not_called()
    http_send.assert_not_called()


@pytest.fixture
def event():
    user_id = uuid4()

    return OutboxEvent(
        id=uuid4(),
        event_type="account_deletion.email.request",
        aggregate_id=user_id,
        payload={
            "user_id": str(user_id),
            "deletion_requested_at": NOW.isoformat(),
            "recovery_deadline": (
                NOW + timedelta(days=30)
            ).isoformat(),
        },
        attempts=1,
        available_at=LEASE_UNTIL,
        published_at=None,
        last_error=None,
        delivery_failures=0,
    )


@pytest.fixture
def claimed(event):
    return worker.ClaimedEmailEvent(
        event_id=event.id,
        event_type=event.event_type,
        aggregate_id=event.aggregate_id,
        payload=event.payload,
        attempts=event.attempts,
        lease_until=event.available_at,
    )


@pytest.fixture(autouse=True)
def db(monkeypatch, event):
    session = MagicMock()

    session.scalar.return_value = event
    session.get.return_value = event

    factory = MagicMock()

    factory.return_value.__enter__.return_value = (
        session
    )

    factory.return_value.__exit__.return_value = (
        False
    )

    monkeypatch.setattr(
        worker,
        "SessionLocal",
        factory,
    )

    return session


@pytest.fixture(autouse=True)
def deliver(monkeypatch):
    sender = Mock(
        return_value=NotificationDeliveryResult(
            NotificationDeliveryStatus.SENT,
            "email_sent",
        )
    )

    monkeypatch.setattr(
        worker,
        "deliver_account_deletion_notification",
        sender,
    )

    return sender


@pytest.mark.parametrize(
    "attempts,expected",
    (
        (0, 2),
        (1, 2),
        (2, 4),
        (3, 8),
        (4, 16),
        (5, 32),
        (6, 64),
        (7, 128),
        (8, 256),
        (9, 300),
        (10, 300),
        (100, 300),
    ),
)
def test_retry_delay(attempts, expected):
    assert worker._retry_delay(attempts) == expected


def test_claim_empty_queue(db):
    db.scalar.return_value = None

    assert worker._claim() is None

    db.commit.assert_not_called()


def test_claim_event(db, event):
    event.attempts = 0
    event.available_at = NOW

    result = worker._claim()

    assert result.event_id == event.id
    assert result.event_type == event.event_type
    assert result.aggregate_id == event.aggregate_id
    assert result.payload == event.payload
    assert result.attempts == 1
    assert result.lease_until == LEASE_UNTIL

    assert event.attempts == 1
    assert event.available_at == LEASE_UNTIL

    db.commit.assert_called_once()


def test_claim_query(db):
    worker._claim()

    statement = db.scalar.call_args.args[0]

    sql = str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={
                "literal_binds": True,
            },
        )
    )

    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "published_at IS NULL" in sql
    assert "available_at <=" in sql
    assert "account/_deletion.email." in sql
    assert "LIMIT 1" in sql
    assert "ORDER BY" in sql


@pytest.mark.parametrize(
    "payload",
    (None, [], "invalid", 123),
)
def test_claim_preserves_malformed_payload(
    payload, db, event
):
    event.payload = payload

    result = worker._claim()

    assert result.payload == payload

    db.commit.assert_called_once()


def test_claim_commit_failure(db):
    db.commit.side_effect = SQLAlchemyError(
        "Synthetic commit failure"
    )

    with pytest.raises(SQLAlchemyError):
        worker._claim()


def test_valid_lease(event, claimed):
    assert worker._owns_claim(
        event,
        claimed,
        now=NOW,
    )


def test_missing_event_lease(claimed):
    assert not worker._owns_claim(
        None,
        claimed,
        now=NOW,
    )


@pytest.mark.parametrize(
    "field,value",
    (
        ("published_at", NOW),
        ("event_type", "call_cleanup"),
        ("aggregate_id", uuid4()),
        ("attempts", 2),
        (
            "available_at",
            LEASE_UNTIL + timedelta(seconds=1),
        ),
    ),
)
def test_superseded_lease(
    field, value, event, claimed
):
    setattr(event, field, value)

    assert not worker._owns_claim(
        event,
        claimed,
        now=NOW,
    )


@pytest.mark.parametrize(
    "seconds",
    (0, 1),
)
def test_expired_lease(
    seconds, event, claimed
):
    assert not worker._owns_claim(
        event,
        claimed,
        now=LEASE_UNTIL + timedelta(
            seconds=seconds
        ),
    )


def test_lease_just_before_expiry(event, claimed):
    assert worker._owns_claim(
        event,
        claimed,
        now=LEASE_UNTIL - timedelta(
            microseconds=1
        ),
    )


def test_deliver_current_claim(
    db, claimed, deliver
):
    result = worker._deliver(claimed)

    assert result.status == "sent"

    db.get.assert_called_once_with(
        OutboxEvent,
        claimed.event_id,
        populate_existing=True,
    )

    deliver.assert_called_once_with(
        db,
        event_type=claimed.event_type,
        aggregate_id=claimed.aggregate_id,
        payload=claimed.payload,
        idempotency_key=(
            f"account-deletion-email/{claimed.event_id}"
        ),
    )

    db.commit.assert_not_called()


def test_deliver_missing_event(
    db, claimed, deliver
):
    db.get.return_value = None

    assert worker._deliver(claimed) is None

    deliver.assert_not_called()


def test_deliver_superseded_claim(
    event, claimed, deliver
):
    event.attempts += 1

    assert worker._deliver(claimed) is None

    deliver.assert_not_called()


def test_deliver_expired_claim(
    claimed, deliver, monkeypatch
):
    monkeypatch.setattr(
        worker,
        "_utc_now",
        lambda: LEASE_UNTIL,
    )

    assert worker._deliver(claimed) is None

    deliver.assert_not_called()


def test_mark_sent(db, event, claimed):
    event.last_error = "retry:EmailDeliveryError"

    result = NotificationDeliveryResult(
        NotificationDeliveryStatus.SENT,
        "email_sent",
    )

    assert worker._mark(
        claimed,
        result=result,
    )

    assert event.published_at == NOW
    assert event.last_error is None

    db.commit.assert_called_once()


@pytest.mark.parametrize(
    "status,reason",
    (
        (
            NotificationDeliveryStatus.SUPPRESSED,
            "request_not_pending",
        ),
        (
            NotificationDeliveryStatus.REJECTED,
            "invalid_notification_event",
        ),
    ),
)
def test_mark_terminal_outcome(
    status, reason, db, event, claimed
):
    result = NotificationDeliveryResult(
        status,
        reason,
    )

    assert worker._mark(
        claimed,
        result=result,
    )

    assert event.published_at == NOW
    assert event.last_error == (
        f"{status.value}:{reason}"
    )

    db.commit.assert_called_once()


def test_mark_deferred(db, event, claimed):
    result = NotificationDeliveryResult(
        NotificationDeliveryStatus.DEFERRED,
        "reminders_disabled",
    )

    assert worker._mark(
        claimed,
        result=result,
    )

    assert event.published_at is None

    assert event.last_error == (
        "deferred:reminders_disabled"
    )

    assert event.available_at == (
        NOW + timedelta(
            seconds=worker.DEFER_DELAY_SECONDS
        )
    )

    db.commit.assert_called_once()


@pytest.mark.parametrize(
    "attempts,failures,delay",
    (
        (1, 0, 2),
        (5, 0, 2),
        (10, 4, 32),
        (20, 8, 300),
    ),
)
def test_mark_retry(
    attempts, failures, delay, db, event, claimed,
    monkeypatch,
):
    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        10,
    )

    event.attempts = attempts
    event.delivery_failures = failures

    claimed = replace(
        claimed,
        attempts=attempts,
    )

    assert worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    assert event.published_at is None

    assert event.last_error == (
        "retry:EmailDeliveryError"
    )

    assert event.available_at == (
        NOW + timedelta(seconds=delay)
    )

    assert event.delivery_failures == failures + 1
    assert event.attempts == attempts

    db.commit.assert_called_once()


def test_mark_error_length(db, event, claimed):
    assert worker._mark(
        claimed,
        error="x" * 3000,
    )

    assert len(event.last_error) == 2000

    db.commit.assert_called_once()


def test_mark_missing_event(db, claimed):
    db.scalar.return_value = None

    assert not worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    db.commit.assert_not_called()


def test_mark_superseded_claim(
    db, event, claimed
):
    event.attempts += 1

    original_available_at = event.available_at

    assert not worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    assert event.last_error is None

    assert event.available_at == (
        original_available_at
    )

    db.commit.assert_not_called()


def test_mark_expired_claim(
    db, claimed, monkeypatch
):
    monkeypatch.setattr(
        worker,
        "_utc_now",
        lambda: LEASE_UNTIL,
    )

    assert not worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    db.commit.assert_not_called()


def test_mark_requires_outcome(db, claimed):
    with pytest.raises(ValueError):
        worker._mark(claimed)

    db.scalar.assert_not_called()


def test_mark_rejects_conflicting_outcomes(
    db, claimed
):
    result = NotificationDeliveryResult(
        NotificationDeliveryStatus.SENT,
        "email_sent",
    )

    with pytest.raises(ValueError):
        worker._mark(
            claimed,
            result=result,
            error="EmailDeliveryError",
        )

    db.scalar.assert_not_called()


def test_mark_locks_event(db, claimed):
    worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    statement = db.scalar.call_args.args[0]

    sql = str(
        statement.compile(
            dialect=postgresql.dialect()
        )
    )

    assert "FOR UPDATE" in sql


@pytest.fixture
def processing(monkeypatch, claimed):
    claim = Mock(return_value=claimed)

    delivery = Mock(
        return_value=NotificationDeliveryResult(
            NotificationDeliveryStatus.SENT,
            "email_sent",
        )
    )

    mark = Mock(return_value=True)

    monkeypatch.setattr(worker, "_claim", claim)
    monkeypatch.setattr(worker, "_deliver", delivery)
    monkeypatch.setattr(worker, "_mark", mark)

    return claim, delivery, mark


def test_process_empty_queue(processing):
    claim, delivery, mark = processing

    claim.return_value = None

    assert worker._process_one() is False

    delivery.assert_not_called()
    mark.assert_not_called()


@pytest.mark.parametrize(
    "status",
    tuple(NotificationDeliveryStatus),
)
def test_process_delivery_outcome(
    status, processing, claimed
):
    claim, delivery, mark = processing

    result = NotificationDeliveryResult(
        status,
        "synthetic_reason",
    )

    delivery.return_value = result

    assert worker._process_one() is True

    delivery.assert_called_once_with(claimed)

    mark.assert_called_once_with(
        claimed,
        result=result,
    )


def test_process_invalid_email(
    processing, claimed
):
    claim, delivery, mark = processing

    delivery.side_effect = EmailValidationError(
        "Synthetic invalid recipient"
    )

    assert worker._process_one() is True

    mark.assert_called_once_with(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "invalid_email_message",
        ),
    )


@pytest.mark.parametrize(
    "error_type,reason",
    (
        (EmailDeliveryError, None),
        (
            EmailConfigurationError,
            "smtp_configuration_error",
        ),
        (SQLAlchemyError, "database_error"),
        (RuntimeError, "unexpected_delivery_error"),
    ),
)
def test_process_retry_sanitizes_error(
    error_type, reason, processing, claimed, caplog
):
    claim, delivery, mark = processing

    private_message = (
        "private@example.test synthetic-secret"
    )

    delivery.side_effect = error_type(
        private_message
    )

    assert worker._process_one() is True

    if reason is None:
        mark.assert_called_once_with(
            claimed,
            error=error_type.__name__,
        )

    else:
        mark.assert_called_once_with(
            claimed,
            result=NotificationDeliveryResult(
                NotificationDeliveryStatus.DEFERRED,
                reason,
            ),
        )

    assert private_message not in caplog.text
    assert "synthetic-secret" not in caplog.text


def test_process_lost_delivery_lease(processing):
    claim, delivery, mark = processing

    delivery.return_value = None

    assert worker._process_one() is True

    mark.assert_not_called()


def test_process_lost_mark_lease(processing):
    claim, delivery, mark = processing

    mark.return_value = False

    assert worker._process_one() is True


def test_process_claim_failure(processing):
    claim, delivery, mark = processing

    claim.side_effect = SQLAlchemyError(
        "Synthetic claim failure"
    )

    with pytest.raises(SQLAlchemyError):
        worker._process_one()

    delivery.assert_not_called()
    mark.assert_not_called()


def test_process_mark_failure(processing):
    claim, delivery, mark = processing

    mark.side_effect = SQLAlchemyError(
        "Synthetic mark failure"
    )

    with pytest.raises(SQLAlchemyError):
        worker._process_one()


@pytest.mark.parametrize(
    "email_enabled,smtp_enabled",
    (
        (False, False),
        (False, True),
        (True, False),
    ),
)
def test_disabled_worker_does_not_claim(
    email_enabled, smtp_enabled, monkeypatch
):
    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        email_enabled,
    )

    monkeypatch.setattr(
        worker.settings,
        "SMTP_ENABLED",
        smtp_enabled,
    )

    process = AsyncMock()

    sleep = AsyncMock(
        side_effect=asyncio.CancelledError
    )

    monkeypatch.setattr(
        worker.asyncio,
        "to_thread",
        process,
    )

    monkeypatch.setattr(
        worker.asyncio,
        "sleep",
        sleep,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    process.assert_not_called()

    sleep.assert_awaited_once_with(
        worker.POLL_INTERVAL_SECONDS
    )


@pytest.mark.parametrize(
    "failure",
    (False, True),
)
def test_enabled_worker_polling(
    failure, monkeypatch
):
    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        True,
    )

    monkeypatch.setattr(
        worker.settings,
        "SMTP_ENABLED",
        True,
    )

    process = AsyncMock(return_value=False)

    if failure:
        process.side_effect = SQLAlchemyError(
            "Synthetic worker cycle failure"
        )

    sleep = AsyncMock(
        side_effect=asyncio.CancelledError
    )

    monkeypatch.setattr(
        worker.asyncio,
        "to_thread",
        process,
    )

    monkeypatch.setattr(
        worker.asyncio,
        "sleep",
        sleep,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    process.assert_awaited_once_with(
        worker._process_one
    )

    sleep.assert_awaited_once_with(
        worker.POLL_INTERVAL_SECONDS
    )

@pytest.mark.parametrize(
    "limit",
    (1, 3, 10, 100),
)
def test_delivery_failure_limit(
    limit, db, event, claimed, monkeypatch
):
    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        limit,
    )

    event.delivery_failures = limit - 1

    assert worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    assert event.delivery_failures == limit
    assert event.published_at == NOW

    assert event.last_error == (
        "failed:retry_limit_exceeded:"
        "EmailDeliveryError"
    )

    assert event.attempts == claimed.attempts

    db.commit.assert_called_once()


@pytest.mark.parametrize(
    "status",
    tuple(NotificationDeliveryStatus),
)
def test_nonfailure_outcomes_preserve_counter(
    status, db, event, claimed
):
    event.delivery_failures = 4

    assert worker._mark(
        claimed,
        result=NotificationDeliveryResult(
            status,
            "synthetic_reason",
        ),
    )

    assert event.delivery_failures == 4
    assert event.attempts == claimed.attempts

    db.commit.assert_called_once()


def test_claim_preserves_failure_counter(
    db, event
):
    event.delivery_failures = 3
    event.available_at = NOW

    original_attempts = event.attempts

    claimed = worker._claim()

    assert claimed is not None
    assert event.delivery_failures == 3
    assert event.attempts == original_attempts + 1


def test_stale_claim_preserves_failure_counter(
    db, event, claimed
):
    event.delivery_failures = 4
    event.attempts += 1

    assert not worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    assert event.delivery_failures == 4
    assert event.published_at is None

    db.commit.assert_not_called()


def test_expired_claim_preserves_failure_counter(
    db, event, claimed, monkeypatch
):
    event.delivery_failures = 4

    monkeypatch.setattr(
        worker,
        "_utc_now",
        lambda: LEASE_UNTIL,
    )

    assert not worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    assert event.delivery_failures == 4

    db.commit.assert_not_called()


def test_disabled_smtp_defers_delivery(
    processing, claimed
):
    from app.services.email_service import (
        EmailDisabledError,
    )

    claim, delivery, mark = processing

    delivery.side_effect = EmailDisabledError(
        "Synthetic disabled SMTP"
    )

    assert worker._process_one() is True

    mark.assert_called_once_with(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "smtp_disabled",
        ),
    )


@pytest.mark.parametrize("provider", ("smtp", "resend"))
@pytest.mark.parametrize("email_enabled", (False, True))
@pytest.mark.parametrize("smtp_enabled", (False, True))
@pytest.mark.parametrize("resend_enabled", (False, True))
def test_selected_provider_worker_polling(
    provider,
    email_enabled,
    smtp_enabled,
    resend_enabled,
    monkeypatch,
):
    monkeypatch.setattr(
        worker.settings,
        "EMAIL_PROVIDER",
        provider,
    )

    monkeypatch.setattr(
        worker.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        email_enabled,
    )

    monkeypatch.setattr(
        worker.settings,
        "SMTP_ENABLED",
        smtp_enabled,
    )

    monkeypatch.setattr(
        worker.settings,
        "RESEND_ENABLED",
        resend_enabled,
    )

    process = AsyncMock(return_value=False)

    sleep = AsyncMock(
        side_effect=asyncio.CancelledError
    )

    monkeypatch.setattr(
        worker.asyncio,
        "to_thread",
        process,
    )

    monkeypatch.setattr(
        worker.asyncio,
        "sleep",
        sleep,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    selected_provider_enabled = (
        smtp_enabled
        if provider == "smtp"
        else resend_enabled
    )

    expected = (
        email_enabled
        and selected_provider_enabled
    )

    if expected:
        process.assert_awaited_once_with(
            worker._process_one
        )
    else:
        process.assert_not_called()

    sleep.assert_awaited_once_with(
        worker.POLL_INTERVAL_SECONDS
    )


@pytest.mark.parametrize(
    "error_name,expected_reason",
    (
        (
            "disabled",
            "resend_disabled",
        ),
        (
            "configuration",
            "resend_configuration_error",
        ),
    ),
)
def test_resend_provider_defers_delivery(
    error_name,
    expected_reason,
    processing,
    claimed,
    monkeypatch,
    caplog,
):
    from app.services.email_service import (
        EmailDisabledError,
    )

    monkeypatch.setattr(
        worker.settings,
        "EMAIL_PROVIDER",
        "resend",
    )

    claim, delivery, mark = processing

    error_type = (
        EmailDisabledError
        if error_name == "disabled"
        else EmailConfigurationError
    )

    private_message = (
        "synthetic-private-provider-error"
    )

    delivery.side_effect = error_type(
        private_message
    )

    assert worker._process_one() is True

    mark.assert_called_once_with(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            expected_reason,
        ),
    )

    assert private_message not in caplog.text


def test_resend_delivery_failure_retries(
    processing,
    claimed,
    monkeypatch,
    caplog,
):
    monkeypatch.setattr(
        worker.settings,
        "EMAIL_PROVIDER",
        "resend",
    )

    monkeypatch.setattr(
        worker.settings,
        "RESEND_ENABLED",
        True,
    )

    claim, delivery, mark = processing

    private_message = (
        "synthetic-private-resend-failure"
    )

    delivery.side_effect = EmailDeliveryError(
        private_message
    )

    assert worker._process_one() is True

    mark.assert_called_once_with(
        claimed,
        error="EmailDeliveryError",
    )

    assert private_message not in caplog.text


def test_idempotency_key_stable_across_retries(
    event,
    claimed,
    deliver,
):
    first_result = worker._deliver(claimed)

    assert first_result.status == "sent"

    first_key = deliver.call_args.kwargs[
        "idempotency_key"
    ]

    event.attempts += 1

    retried_claim = replace(
        claimed,
        attempts=event.attempts,
    )

    second_result = worker._deliver(
        retried_claim
    )

    assert second_result.status == "sent"

    second_key = deliver.call_args.kwargs[
        "idempotency_key"
    ]

    assert first_key == second_key

    assert first_key == (
        f"account-deletion-email/{claimed.event_id}"
    )

    assert deliver.call_count == 2


def test_idempotency_keys_unique_per_event(
    event,
    claimed,
    deliver,
):
    first_result = worker._deliver(claimed)

    assert first_result.status == "sent"

    first_key = deliver.call_args.kwargs[
        "idempotency_key"
    ]

    second_event_id = uuid4()

    event.id = second_event_id

    second_claim = replace(
        claimed,
        event_id=second_event_id,
    )

    second_result = worker._deliver(
        second_claim
    )

    assert second_result.status == "sent"

    second_key = deliver.call_args.kwargs[
        "idempotency_key"
    ]

    assert first_key != second_key

    assert second_key == (
        f"account-deletion-email/{second_event_id}"
    )

    assert deliver.call_count == 2


# Specialized provider retry handling tests

from app.services.email_service import (
    EmailPermanentDeliveryError,
    EmailRateLimitError,
    EmailQuotaExceededError,
)


@pytest.mark.parametrize(
    "provider_error, expected_reason, expected_delay",
    [
        (
            EmailRateLimitError("private provider error"),
            "provider_rate_limited",
            60,
        ),
        (
            EmailRateLimitError(
                "private provider error",
                retry_after_seconds=120,
            ),
            "provider_rate_limited",
            120,
        ),
        (
            EmailRateLimitError(
                "private provider error",
                retry_after_seconds=0,
            ),
            "provider_rate_limited",
            60,
        ),
        (
            EmailQuotaExceededError(
                "private provider error",
                quota_period="daily",
            ),
            "provider_daily_quota_exceeded",
            3600,
        ),
        (
            EmailQuotaExceededError(
                "private provider error",
                quota_period="daily",
                retry_after_seconds=7200,
            ),
            "provider_daily_quota_exceeded",
            7200,
        ),
        (
            EmailQuotaExceededError(
                "private provider error",
                quota_period="monthly",
            ),
            "provider_monthly_quota_exceeded",
            86400,
        ),
        (
            EmailQuotaExceededError(
                "private provider error",
                quota_period="monthly",
                retry_after_seconds=172800,
            ),
            "provider_monthly_quota_exceeded",
            172800,
        ),
    ],
)
def test_specialized_provider_deferral(
    monkeypatch,
    claimed,
    caplog,
    provider_error,
    expected_reason,
    expected_delay,
):
    claim_mock = Mock(return_value=claimed)
    deliver_mock = Mock(side_effect=provider_error)
    mark_mock = Mock(return_value=True)

    monkeypatch.setattr(worker, "_claim", claim_mock)
    monkeypatch.setattr(worker, "_deliver", deliver_mock)
    monkeypatch.setattr(worker, "_mark", mark_mock)

    assert worker._process_one() is True

    mark_mock.assert_called_once_with(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            expected_reason,
            retry_after_seconds=expected_delay,
        ),
    )

    assert "private provider error" not in caplog.text


def test_specialized_permanent_rejection(
    monkeypatch,
    claimed,
    caplog,
):
    monkeypatch.setattr(
        worker,
        "_claim",
        Mock(return_value=claimed),
    )

    monkeypatch.setattr(
        worker,
        "_deliver",
        Mock(
            side_effect=EmailPermanentDeliveryError(
                "private provider error"
            )
        ),
    )

    mark_mock = Mock(return_value=True)
    monkeypatch.setattr(worker, "_mark", mark_mock)

    assert worker._process_one() is True

    mark_mock.assert_called_once_with(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.REJECTED,
            "permanent_delivery_failure",
        ),
    )

    assert "private provider error" not in caplog.text


@pytest.mark.parametrize("delay", [60, 120, 3600, 86400])
def test_specialized_deferral_preserves_failure_budget(
    event,
    claimed,
    delay,
):
    event.delivery_failures = 3

    result = NotificationDeliveryResult(
        NotificationDeliveryStatus.DEFERRED,
        "provider_rate_limited",
        retry_after_seconds=delay,
    )

    assert worker._mark(claimed, result=result) is True

    assert event.delivery_failures == 3
    assert event.published_at is None

    assert event.available_at == (
        NOW + timedelta(seconds=delay)
    )

    assert event.last_error == (
        "deferred:provider_rate_limited"
    )
