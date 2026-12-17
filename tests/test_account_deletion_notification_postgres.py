"""PostgreSQL integration tests for account deletion notifications."""

from unittest.mock import Mock
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from sqlalchemy import create_engine, select, func, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.recovery_security import create_recovery_token
from app.models.user import User
from app.models.outbox_event import OutboxEvent
from app.schemas.account_deletion import AccountDeletionRequest
from app.services import account_deletion_service as service


PREFIX = "account_deletion.email."


@pytest.fixture
def db(monkeypatch):
    url = make_url(settings.database_url)

    assert url.host in ("localhost", "127.0.0.1")
    assert url.port == 5432
    assert url.database in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}

    assert not settings.SMTP_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED

    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        True,
    )

    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        True,
    )

    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_REMINDER_DAYS",
        7,
    )

    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS",
        24,
    )

    engine = create_engine(settings.database_url)

    try:
        with engine.connect() as connection:
            transaction = connection.begin()

            session = Session(
                bind=connection,
                join_transaction_mode="create_savepoint",
            )

            try:
                assert session.scalar(
                    text("SELECT current_database()")
                ) in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}

                pending = session.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(
                        User.is_deletion_requested.is_(True)
                    )
                )

                assert pending == 0

                existing_events = session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(
                        OutboxEvent.event_type.startswith(
                            PREFIX
                        )
                    )
                )

                assert existing_events == 0

                yield session

            finally:
                session.close()

                if transaction.is_active:
                    transaction.rollback()

    finally:
        engine.dispose()


@pytest.fixture
def user(db):
    account = User(
        email=f"deletion-email-{uuid4().hex}@example.test",
        name="Notification Integration Test",
        is_active=True,
    )

    db.add(account)
    db.flush()
    db.commit()

    return account


@pytest.fixture
def deletion_request():
    return AccountDeletionRequest(
        reason="privacy_concern",
        feedback="Private synthetic test feedback.",
        deletion_authorization_token="a" * 43,
    )


def events_for(db, user_id):
    return db.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.aggregate_id == user_id,
            OutboxEvent.event_type.startswith(PREFIX),
        )
        .order_by(
            OutboxEvent.available_at,
            OutboxEvent.id,
        )
    ).all()


def request_deletion(db, user, deletion_request):
    return service.request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )


def recover_account(db, user):
    token = create_recovery_token(
        user.id,
        user.deletion_requested_at,
    )

    return service.cancel_account_deletion_with_token(
        db,
        token,
    )


def make_expired(db, user, deletion_request, monkeypatch):
    requested_at = (
        datetime.now(timezone.utc) - timedelta(days=31)
    )

    with monkeypatch.context() as clock:
        clock.setattr(
            service,
            "_utc_now",
            lambda: requested_at,
        )

        request_deletion(
            db, user, deletion_request
        )

    db.commit()

    assert user.scheduled_deletion_at < datetime.now(
        timezone.utc
    )


def test_request_creates_three_events(
    db, user, deletion_request
):
    result = request_deletion(
        db, user, deletion_request
    )

    db.commit()
    db.expire_all()

    events = events_for(db, user.id)

    assert len(events) == 3

    expected = [
        (
            "request",
            result.deletion_requested_at,
        ),
        (
            "reminder",
            result.scheduled_deletion_at
            - timedelta(days=7),
        ),
        (
            "final_reminder",
            result.scheduled_deletion_at
            - timedelta(hours=24),
        ),
    ]

    for event, (kind, available_at) in zip(
        events, expected
    ):
        assert event.event_type == PREFIX + kind
        assert event.available_at == available_at
        assert event.aggregate_id == user.id
        assert event.attempts == 0
        assert event.published_at is None
        assert event.last_error is None

    assert user.is_deletion_requested is True


def test_duplicate_request_does_not_queue_again(
    db, user, deletion_request
):
    first = request_deletion(
        db, user, deletion_request
    )

    db.commit()

    original_ids = {
        event.id
        for event in events_for(db, user.id)
    }

    second = request_deletion(
        db, user, deletion_request
    )

    db.commit()

    assert first.scheduled_deletion_at == (
        second.scheduled_deletion_at
    )

    assert len(original_ids) == 3

    assert {
        event.id
        for event in events_for(db, user.id)
    } == original_ids


def test_reminders_disabled(
    db, user, deletion_request, monkeypatch
):
    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        False,
    )

    request_deletion(db, user, deletion_request)

    db.commit()

    events = events_for(db, user.id)

    assert len(events) == 1
    assert events[0].event_type == PREFIX + "request"


def test_notifications_disabled(
    db, user, deletion_request, monkeypatch
):
    monkeypatch.setattr(
        settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        False,
    )

    request_deletion(db, user, deletion_request)

    db.commit()

    assert user.is_deletion_requested is True
    assert events_for(db, user.id) == []


def test_recovery_creates_confirmation(
    db, user, deletion_request
):
    request_deletion(db, user, deletion_request)

    requested_at = user.deletion_requested_at
    deadline = user.scheduled_deletion_at

    db.commit()

    result = recover_account(db, user)

    db.commit()
    db.expire_all()

    events = events_for(db, user.id)

    assert len(events) == 4

    recovered = [
        event for event in events
        if event.event_type == PREFIX + "recovered"
    ]

    assert len(recovered) == 1

    event = recovered[0]

    assert event.available_at == result.recovered_at

    assert datetime.fromisoformat(
        event.payload["deletion_requested_at"]
    ) == requested_at

    assert datetime.fromisoformat(
        event.payload["recovery_deadline"]
    ) == deadline

    assert user.is_deletion_requested is False
    assert user.deletion_requested_at is None
    assert user.scheduled_deletion_at is None
    assert user.is_active is True


def test_new_request_after_recovery(
    db, user, deletion_request, monkeypatch
):
    first = request_deletion(
        db, user, deletion_request
    )

    db.commit()

    recover_account(db, user)

    db.commit()

    new_time = (
        datetime.now(timezone.utc)
        + timedelta(seconds=1)
    )

    with monkeypatch.context() as clock:
        clock.setattr(
            service,
            "_utc_now",
            lambda: new_time,
        )

        second = request_deletion(
            db, user, deletion_request
        )

    db.commit()

    assert first.deletion_requested_at != (
        second.deletion_requested_at
    )

    events = events_for(db, user.id)

    assert len(events) == 7

    new_events = [
        event for event in events
        if datetime.fromisoformat(
            event.payload["deletion_requested_at"]
        ) == second.deletion_requested_at
    ]

    assert len(new_events) == 3

    assert {
        event.event_type for event in new_events
    } == {
        PREFIX + "request",
        PREFIX + "reminder",
        PREFIX + "final_reminder",
    }


def test_finalization_creates_completion(
    db, user, deletion_request, monkeypatch
):
    make_expired(
        db, user, deletion_request, monkeypatch
    )

    assert service.finalize_expired_accounts(db) == 1

    db.commit()
    db.expire_all()

    assert user.is_active is False
    assert user.is_deletion_requested is False
    assert user.deleted_at is not None

    events = events_for(db, user.id)

    assert len(events) == 4

    completed = [
        event for event in events
        if event.event_type == PREFIX + "completed"
    ]

    assert len(completed) == 1
    assert completed[0].available_at == user.deleted_at


def test_finalization_does_not_duplicate_events(
    db, user, deletion_request, monkeypatch
):
    make_expired(
        db, user, deletion_request, monkeypatch
    )

    assert service.finalize_expired_accounts(db) == 1

    db.commit()

    original_ids = {
        event.id
        for event in events_for(db, user.id)
    }

    assert service.finalize_expired_accounts(db) == 0

    db.commit()

    assert len(original_ids) == 4

    assert {
        event.id
        for event in events_for(db, user.id)
    } == original_ids


def test_request_rollback(
    db, user, deletion_request
):
    user_id = user.id

    request_deletion(db, user, deletion_request)

    assert len(events_for(db, user_id)) == 3

    db.rollback()
    db.expire_all()

    stored = db.get(User, user_id)

    assert stored.is_deletion_requested is False
    assert stored.deletion_requested_at is None
    assert stored.scheduled_deletion_at is None
    assert stored.tokens_invalidated_at is None

    assert events_for(db, user_id) == []


def test_recovery_rollback(
    db, user, deletion_request
):
    user_id = user.id

    request_deletion(db, user, deletion_request)

    db.commit()

    requested_at = user.deletion_requested_at
    deadline = user.scheduled_deletion_at

    recover_account(db, user)

    assert len(events_for(db, user_id)) == 4

    db.rollback()
    db.expire_all()

    stored = db.get(User, user_id)

    assert stored.is_deletion_requested is True
    assert stored.deletion_requested_at == requested_at
    assert stored.scheduled_deletion_at == deadline

    events = events_for(db, user_id)

    assert len(events) == 3

    assert all(
        event.event_type != PREFIX + "recovered"
        for event in events
    )


def test_finalization_rollback(
    db, user, deletion_request, monkeypatch
):
    user_id = user.id

    make_expired(
        db, user, deletion_request, monkeypatch
    )

    assert service.finalize_expired_accounts(db) == 1

    assert len(events_for(db, user_id)) == 4

    db.rollback()
    db.expire_all()

    stored = db.get(User, user_id)

    assert stored.is_active is True
    assert stored.is_deletion_requested is True
    assert stored.deleted_at is None

    events = events_for(db, user_id)

    assert len(events) == 3

    assert all(
        event.event_type != PREFIX + "completed"
        for event in events
    )


def test_event_payload_privacy(
    db, user, deletion_request
):
    request_deletion(db, user, deletion_request)

    db.commit()

    events = events_for(db, user.id)

    assert len(events) == 3

    for event in events:
        assert set(event.payload) == {
            "user_id",
            "deletion_requested_at",
            "recovery_deadline",
        }

        assert event.payload["user_id"] == str(user.id)

        assert user.email not in str(event.payload)

        assert deletion_request.feedback not in str(
            event.payload
        )
