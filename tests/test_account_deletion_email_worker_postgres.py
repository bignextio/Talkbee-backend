"""PostgreSQL integration tests for email worker isolation."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from sqlalchemy import create_engine, select, func, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.outbox_event import OutboxEvent

from app.workers import (
    account_deletion_email_worker as email_worker,
    outbox_worker as general_worker,
)

from app.services.account_deletion_notification_delivery import (
    NotificationDeliveryResult,
    NotificationDeliveryStatus,
)


PREFIX = "account_deletion.email."


@pytest.fixture
def environment(monkeypatch):
    url = make_url(settings.database_url)

    assert url.host in {"localhost", "127.0.0.1"}
    assert url.port == 5432
    assert url.database == "talkbee_email_worker_test"

    assert not settings.SMTP_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED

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

    clock = {
        "now": datetime.now(timezone.utc)
    }

    monkeypatch.setattr(
        email_worker,
        "_utc_now",
        lambda: clock["now"],
    )

    engine = create_engine(settings.database_url)

    try:
        with engine.connect() as connection:
            transaction = connection.begin()

            def session_factory():
                return Session(
                    bind=connection,
                    join_transaction_mode="create_savepoint",
                )

            monkeypatch.setattr(
                email_worker,
                "SessionLocal",
                session_factory,
            )

            monkeypatch.setattr(
                general_worker,
                "SessionLocal",
                session_factory,
            )

            try:
                with session_factory() as db:
                    assert db.scalar(
                        text("SELECT current_database()")
                    ) == "talkbee_email_worker_test"

                    assert db.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                    ) == 0

                yield session_factory, clock

            finally:
                if transaction.is_active:
                    transaction.rollback()

        with engine.connect() as connection:
            assert connection.scalar(
                select(func.count())
                .select_from(OutboxEvent)
            ) == 0

    finally:
        engine.dispose()

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


def insert_event(
    environment,
    *,
    event_type=PREFIX + "request",
    available_at=None,
    published_at=None,
    attempts=0,
    delivery_failures=0,
    payload=None,
):
    factory, clock = environment

    now = clock["now"]
    event_id = uuid4()
    user_id = uuid4()

    if payload is None:
        payload = {
            "user_id": str(user_id),
            "deletion_requested_at": now.isoformat(),
            "recovery_deadline": (
                now + timedelta(days=30)
            ).isoformat(),
        }

    if available_at is None:
        available_at = now - timedelta(seconds=10)

    with factory() as db:
        db.add(
            OutboxEvent(
                id=event_id,
                event_type=event_type,
                aggregate_id=user_id,
                payload=payload,
                available_at=available_at,
                published_at=published_at,
                attempts=attempts,
                delivery_failures=delivery_failures,
            )
        )

        db.commit()

    return event_id


def read_event(environment, event_id):
    factory, _ = environment

    with factory() as db:
        event = db.get(OutboxEvent, event_id)

        assert event is not None

        db.expunge(event)

        return event


@pytest.mark.parametrize(
    "kind",
    (
        "request",
        "reminder",
        "final_reminder",
        "recovered",
        "completed",
        "unknown_type",
    ),
)
def test_email_event_routing(environment, kind):
    event_id = insert_event(
        environment,
        event_type=PREFIX + kind,
    )

    assert general_worker._claim() is None

    claimed = email_worker._claim()

    assert claimed is not None
    assert claimed.event_id == event_id
    assert claimed.event_type == PREFIX + kind
    assert claimed.attempts == 1

    stored = read_event(environment, event_id)

    assert stored.attempts == 1
    assert stored.available_at == claimed.lease_until
    assert stored.published_at is None


@pytest.mark.parametrize(
    "kind",
    (
        "call.incoming",
        "call_cleanup",
        "call.insufficient_balance",
        "moderation.warning",
        "accountXdeletion.email.request",
        "account_deletion.email_other",
    ),
)
def test_general_event_routing(environment, kind):
    event_id = insert_event(
        environment,
        event_type=kind,
        payload={"synthetic": True},
    )

    assert email_worker._claim() is None

    claimed = general_worker._claim()

    assert claimed is not None
    assert claimed[0] == event_id
    assert claimed[1] == kind

    stored = read_event(environment, event_id)

    assert stored.attempts == 1
    assert stored.published_at is None


def test_mixed_queue_isolation(environment):
    email_id = insert_event(environment)

    call_id = insert_event(
        environment,
        event_type="call_cleanup",
    )

    warning_id = insert_event(
        environment,
        event_type="moderation.warning",
    )

    email_claim = email_worker._claim()

    assert email_claim.event_id == email_id

    general_ids = {
        general_worker._claim()[0],
        general_worker._claim()[0],
    }

    assert general_ids == {call_id, warning_id}

    assert email_worker._claim() is None
    assert general_worker._claim() is None


@pytest.mark.parametrize(
    "kind",
    (
        PREFIX + "reminder",
        "call_cleanup",
    ),
)
def test_future_events_not_claimed(
    environment, kind
):
    _, clock = environment

    event_id = insert_event(
        environment,
        event_type=kind,
        available_at=(
            clock["now"] + timedelta(days=1)
        ),
    )

    assert email_worker._claim() is None
    assert general_worker._claim() is None

    stored = read_event(environment, event_id)

    assert stored.attempts == 0


@pytest.mark.parametrize(
    "kind",
    (
        PREFIX + "request",
        "moderation.warning",
    ),
)
def test_published_events_not_claimed(
    environment, kind
):
    _, clock = environment

    event_id = insert_event(
        environment,
        event_type=kind,
        published_at=clock["now"],
    )

    assert email_worker._claim() is None
    assert general_worker._claim() is None

    stored = read_event(environment, event_id)

    assert stored.attempts == 0


def test_email_lease_prevents_second_claim(
    environment
):
    event_id = insert_event(environment)

    first = email_worker._claim()

    assert first.event_id == event_id

    assert email_worker._claim() is None
    assert general_worker._claim() is None

    stored = read_event(environment, event_id)

    assert stored.attempts == 1


def test_expired_lease_can_be_reclaimed(
    environment
):
    _, clock = environment

    event_id = insert_event(environment)

    first = email_worker._claim()

    clock["now"] = first.lease_until

    second = email_worker._claim()

    assert second.event_id == event_id
    assert second.attempts == 2
    assert second.lease_until > first.lease_until

    stored = read_event(environment, event_id)

    assert stored.attempts == 2
    assert stored.available_at == second.lease_until


def test_expired_worker_cannot_mark(
    environment
):
    _, clock = environment

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    clock["now"] = claimed.lease_until

    assert not email_worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.published_at is None
    assert stored.last_error is None


def test_superseded_worker_cannot_mark(
    environment
):
    _, clock = environment

    event_id = insert_event(environment)

    first = email_worker._claim()

    clock["now"] = first.lease_until

    second = email_worker._claim()

    sent = NotificationDeliveryResult(
        NotificationDeliveryStatus.SENT,
        "email_sent",
    )

    assert not email_worker._mark(
        first,
        result=sent,
    )

    assert email_worker._mark(
        second,
        result=sent,
    )

    stored = read_event(environment, event_id)

    assert stored.attempts == 2
    assert stored.published_at == clock["now"]
    assert stored.last_error is None


@pytest.mark.parametrize(
    "status,reason,expected_error",
    (
        (
            NotificationDeliveryStatus.SENT,
            "email_sent",
            None,
        ),
        (
            NotificationDeliveryStatus.SUPPRESSED,
            "request_not_pending",
            "suppressed:request_not_pending",
        ),
        (
            NotificationDeliveryStatus.REJECTED,
            "invalid_notification_event",
            "rejected:invalid_notification_event",
        ),
    ),
)
def test_terminal_outcome_persistence(
    environment,
    status,
    reason,
    expected_error,
):
    _, clock = environment

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    assert email_worker._mark(
        claimed,
        result=NotificationDeliveryResult(
            status,
            reason,
        ),
    )

    stored = read_event(environment, event_id)

    assert stored.published_at == clock["now"]
    assert stored.last_error == expected_error

    assert email_worker._claim() is None
    assert general_worker._claim() is None


def test_retry_persistence(environment):
    _, clock = environment

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    assert email_worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.published_at is None
    assert stored.last_error == (
        "retry:EmailDeliveryError"
    )

    assert stored.available_at == (
        clock["now"] + timedelta(seconds=2)
    )

    assert email_worker._claim() is None

    clock["now"] = stored.available_at

    second = email_worker._claim()

    assert second.event_id == event_id
    assert second.attempts == 2


def test_deferred_outcome_persistence(
    environment
):
    _, clock = environment

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    assert email_worker._mark(
        claimed,
        result=NotificationDeliveryResult(
            NotificationDeliveryStatus.DEFERRED,
            "reminders_disabled",
        ),
    )

    stored = read_event(environment, event_id)

    assert stored.published_at is None

    assert stored.last_error == (
        "deferred:reminders_disabled"
    )

    assert stored.available_at == (
        clock["now"] + timedelta(
            seconds=email_worker.DEFER_DELAY_SECONDS
        )
    )

    assert email_worker._claim() is None


@pytest.mark.parametrize(
    "payload",
    ([], "invalid", 123, {}),
)
def test_malformed_payload_is_rejected(
    environment, payload
):
    event_id = insert_event(
        environment,
        payload=payload,
    )

    assert email_worker._process_one() is True

    stored = read_event(environment, event_id)

    assert stored.published_at is not None

    assert stored.last_error == (
        "rejected:invalid_notification_event"
    )

    assert email_worker._claim() is None


def test_unknown_event_is_rejected(
    environment
):
    event_id = insert_event(
        environment,
        event_type=PREFIX + "unknown_type",
    )

    assert general_worker._claim() is None

    assert email_worker._process_one() is True

    stored = read_event(environment, event_id)

    assert stored.published_at is not None

    assert stored.last_error == (
        "rejected:invalid_notification_event"
    )


def test_general_worker_mark_unchanged(
    environment
):
    event_id = insert_event(
        environment,
        event_type="moderation.warning",
    )

    claimed = general_worker._claim()

    assert claimed[0] == event_id

    general_worker._mark(event_id)

    stored = read_event(environment, event_id)

    assert stored.published_at is not None
    assert stored.last_error is None

    assert general_worker._claim() is None
    assert email_worker._claim() is None

def test_failure_counter_persistence(
    environment, monkeypatch
):
    _, clock = environment

    monkeypatch.setattr(
        email_worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        10,
    )

    event_id = insert_event(
        environment,
        attempts=20,
        delivery_failures=4,
    )

    claimed = email_worker._claim()

    assert claimed.event_id == event_id
    assert claimed.attempts == 21

    assert email_worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 5
    assert stored.attempts == 21
    assert stored.published_at is None

    assert stored.available_at == (
        clock["now"] + timedelta(seconds=32)
    )


@pytest.mark.parametrize(
    "limit",
    (1, 3, 10, 100),
)
def test_retry_limit_persistence(
    environment, monkeypatch, limit
):
    _, clock = environment

    monkeypatch.setattr(
        email_worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        limit,
    )

    event_id = insert_event(
        environment,
        delivery_failures=limit - 1,
    )

    claimed = email_worker._claim()

    assert email_worker._mark(
        claimed,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == limit
    assert stored.published_at == clock["now"]

    assert stored.last_error == (
        "failed:retry_limit_exceeded:"
        "EmailDeliveryError"
    )

    assert email_worker._claim() is None
    assert general_worker._claim() is None


@pytest.mark.parametrize(
    "status",
    tuple(NotificationDeliveryStatus),
)
def test_nonfailure_preserves_persisted_counter(
    environment, status
):
    event_id = insert_event(
        environment,
        delivery_failures=4,
    )

    claimed = email_worker._claim()

    assert email_worker._mark(
        claimed,
        result=NotificationDeliveryResult(
            status,
            "synthetic_reason",
        ),
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 4
    assert stored.attempts == 1


def test_reclaim_preserves_persisted_counter(
    environment
):
    _, clock = environment

    event_id = insert_event(
        environment,
        delivery_failures=3,
    )

    first = email_worker._claim()

    clock["now"] = (
        first.lease_until + timedelta(seconds=1)
    )

    second = email_worker._claim()

    assert second.event_id == event_id
    assert second.attempts == 2

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 3


def test_stale_failure_cannot_increment_counter(
    environment
):
    _, clock = environment

    event_id = insert_event(
        environment,
        delivery_failures=3,
    )

    first = email_worker._claim()

    clock["now"] = (
        first.lease_until + timedelta(seconds=1)
    )

    second = email_worker._claim()

    assert not email_worker._mark(
        first,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 3

    assert email_worker._mark(
        second,
        error="EmailDeliveryError",
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 4


def test_general_worker_preserves_failure_counter(
    environment
):
    event_id = insert_event(
        environment,
        event_type="call_cleanup",
    )

    claimed = general_worker._claim()

    assert claimed[0] == event_id

    general_worker._mark(
        event_id,
        error="Synthetic general worker failure",
    )

    stored = read_event(environment, event_id)

    assert stored.delivery_failures == 0
    assert stored.attempts == 1
    assert stored.published_at is None
