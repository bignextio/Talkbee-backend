"""Concurrent PostgreSQL tests for account deletion email workers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from sqlalchemy import (
    create_engine,
    select,
    delete,
    func,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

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

    engine = create_engine(
        settings.database_url,
        pool_size=6,
        max_overflow=2,
        connect_args={
            "options": (
                "-c statement_timeout=5000 "
                "-c lock_timeout=3000"
            ),
        },
    )

    factory = sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

    clock = {
        "now": datetime.now(timezone.utc)
    }

    created_ids = set()
    verified = False

    try:
        with factory() as db:
            assert db.scalar(
                text("SELECT current_database()")
            ) == "talkbee_email_worker_test"

            assert db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
            ) == 0

        verified = True

        monkeypatch.setattr(
            email_worker,
            "SessionLocal",
            factory,
        )

        monkeypatch.setattr(
            general_worker,
            "SessionLocal",
            factory,
        )

        monkeypatch.setattr(
            email_worker,
            "_utc_now",
            lambda: clock["now"],
        )

        yield factory, clock, created_ids

    finally:
        try:
            if verified:
                with factory.begin() as db:
                    if created_ids:
                        db.execute(
                            delete(OutboxEvent).where(
                                OutboxEvent.id.in_(
                                    created_ids
                                )
                            )
                        )

                with factory() as db:
                    assert db.scalar(
                        select(func.count())
                        .select_from(OutboxEvent)
                    ) == 0

        finally:
            engine.dispose()

        smtp.assert_not_called()
        smtp_ssl.assert_not_called()


def insert_event(
    environment,
    event_type=PREFIX + "request",
    *,
    age_seconds=10,
):
    factory, clock, created_ids = environment

    now = clock["now"]
    event_id = uuid4()
    user_id = uuid4()

    created_ids.add(event_id)

    with factory.begin() as db:
        db.add(
            OutboxEvent(
                id=event_id,
                aggregate_id=user_id,
                event_type=event_type,
                payload={
                    "user_id": str(user_id),
                    "deletion_requested_at": (
                        now.isoformat()
                    ),
                    "recovery_deadline": (
                        now + timedelta(days=30)
                    ).isoformat(),
                },
                attempts=0,
                available_at=(
                    now - timedelta(
                        seconds=age_seconds
                    )
                ),
            )
        )

    return event_id


def read_event(environment, event_id):
    factory, _, _ = environment

    with factory() as db:
        event = db.get(
            OutboxEvent,
            event_id,
        )

        assert event is not None

        db.expunge(event)

        return event


def simultaneous(*operations):
    barrier = Barrier(
        len(operations),
        timeout=10,
    )

    def execute(operation):
        barrier.wait()
        return operation()

    with ThreadPoolExecutor(
        max_workers=len(operations)
    ) as executor:
        futures = [
            executor.submit(
                execute,
                operation,
            )
            for operation in operations
        ]

        return [
            future.result(timeout=15)
            for future in futures
        ]


def test_two_workers_one_event(environment):
    event_id = insert_event(environment)

    results = simultaneous(
        email_worker._claim,
        email_worker._claim,
    )

    claims = [
        result
        for result in results
        if result is not None
    ]

    assert len(claims) == 1
    assert claims[0].event_id == event_id
    assert claims[0].attempts == 1

    stored = read_event(
        environment,
        event_id,
    )

    assert stored.attempts == 1
    assert stored.published_at is None
    assert stored.available_at == (
        claims[0].lease_until
    )


def test_four_workers_four_events(environment):
    expected_ids = {
        insert_event(environment)
        for _ in range(4)
    }

    results = simultaneous(
        email_worker._claim,
        email_worker._claim,
        email_worker._claim,
        email_worker._claim,
    )

    assert all(
        result is not None
        for result in results
    )

    actual_ids = {
        result.event_id
        for result in results
    }

    assert actual_ids == expected_ids

    for event_id in expected_ids:
        stored = read_event(
            environment,
            event_id,
        )

        assert stored.attempts == 1

    assert email_worker._claim() is None


def test_locked_event_is_skipped(environment):
    factory, _, _ = environment

    locked_id = insert_event(
        environment,
        age_seconds=20,
    )

    available_id = insert_event(
        environment,
        age_seconds=10,
    )

    with factory() as locking_db:
        locked = locking_db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == locked_id
            )
            .with_for_update()
        )

        assert locked is not None

        with ThreadPoolExecutor(
            max_workers=1
        ) as executor:
            claimed = executor.submit(
                email_worker._claim
            ).result(timeout=10)

        assert claimed is not None
        assert claimed.event_id == available_id

        locking_db.rollback()

    stored = read_event(
        environment,
        locked_id,
    )

    assert stored.attempts == 0

    stored = read_event(
        environment,
        available_id,
    )

    assert stored.attempts == 1


def test_rollback_releases_locked_event(
    environment
):
    factory, _, _ = environment

    event_id = insert_event(environment)

    with factory() as locking_db:
        locked = locking_db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.id == event_id
            )
            .with_for_update()
        )

        assert locked is not None

        with ThreadPoolExecutor(
            max_workers=1
        ) as executor:
            result = executor.submit(
                email_worker._claim
            ).result(timeout=10)

        assert result is None

        locking_db.rollback()

    claimed = email_worker._claim()

    assert claimed is not None
    assert claimed.event_id == event_id
    assert claimed.attempts == 1


def test_concurrent_worker_isolation(
    environment
):
    email_id = insert_event(environment)

    general_id = insert_event(
        environment,
        event_type="moderation.warning",
    )

    email_claim, general_claim = simultaneous(
        email_worker._claim,
        general_worker._claim,
    )

    assert email_claim is not None
    assert general_claim is not None

    assert email_claim.event_id == email_id
    assert general_claim[0] == general_id

    assert read_event(
        environment,
        email_id,
    ).attempts == 1

    assert read_event(
        environment,
        general_id,
    ).attempts == 1


def test_concurrent_stale_worker_mark(
    environment
):
    _, clock, _ = environment

    event_id = insert_event(environment)

    first = email_worker._claim()

    assert first is not None

    clock["now"] = first.lease_until

    second = email_worker._claim()

    assert second is not None
    assert second.event_id == event_id
    assert second.attempts == 2

    sent = NotificationDeliveryResult(
        NotificationDeliveryStatus.SENT,
        "email_sent",
    )

    stale_result, current_result = simultaneous(
        lambda: email_worker._mark(
            first,
            error="EmailDeliveryError",
        ),
        lambda: email_worker._mark(
            second,
            result=sent,
        ),
    )

    assert stale_result is False
    assert current_result is True

    stored = read_event(
        environment,
        event_id,
    )

    assert stored.attempts == 2
    assert stored.published_at == clock["now"]
    assert stored.last_error is None

    assert email_worker._claim() is None

def test_concurrent_duplicate_failure_mark(
    environment, monkeypatch
):
    monkeypatch.setattr(
        email_worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        10,
    )

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    assert claimed is not None
    assert claimed.event_id == event_id

    first, second = simultaneous(
        lambda: email_worker._mark(
            claimed,
            error="EmailDeliveryError",
        ),
        lambda: email_worker._mark(
            claimed,
            error="EmailDeliveryError",
        ),
    )

    assert sorted([first, second]) == [
        False, True
    ]

    stored = read_event(
        environment,
        event_id,
    )

    assert stored.delivery_failures == 1
    assert stored.attempts == 1
    assert stored.published_at is None

    assert stored.last_error == (
        "retry:EmailDeliveryError"
    )


def test_concurrent_terminal_failure_mark(
    environment, monkeypatch
):
    monkeypatch.setattr(
        email_worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        1,
    )

    event_id = insert_event(environment)

    claimed = email_worker._claim()

    assert claimed is not None

    first, second = simultaneous(
        lambda: email_worker._mark(
            claimed,
            error="EmailDeliveryError",
        ),
        lambda: email_worker._mark(
            claimed,
            error="EmailDeliveryError",
        ),
    )

    assert sorted([first, second]) == [
        False, True
    ]

    stored = read_event(
        environment,
        event_id,
    )

    assert stored.delivery_failures == 1
    assert stored.attempts == 1
    assert stored.published_at is not None

    assert stored.last_error == (
        "failed:retry_limit_exceeded:"
        "EmailDeliveryError"
    )

    assert email_worker._claim() is None
    assert general_worker._claim() is None


def test_concurrent_stale_and_current_failure(
    environment, monkeypatch
):
    monkeypatch.setattr(
        email_worker.settings,
        "ACCOUNT_DELETION_EMAIL_MAX_FAILURES",
        10,
    )

    _, clock, _ = environment

    event_id = insert_event(environment)

    first = email_worker._claim()

    assert first is not None

    clock["now"] = (
        first.lease_until + timedelta(seconds=1)
    )

    second = email_worker._claim()

    assert second is not None
    assert second.event_id == event_id
    assert second.attempts == 2

    stale_result, current_result = simultaneous(
        lambda: email_worker._mark(
            first,
            error="EmailDeliveryError",
        ),
        lambda: email_worker._mark(
            second,
            error="EmailDeliveryError",
        ),
    )

    assert stale_result is False
    assert current_result is True

    stored = read_event(
        environment,
        event_id,
    )

    assert stored.delivery_failures == 1
    assert stored.attempts == 2
    assert stored.published_at is None

    assert stored.available_at == (
        clock["now"] + timedelta(seconds=2)
    )
