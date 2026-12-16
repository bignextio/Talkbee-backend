"""Tests for durable account deletion notification scheduling."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.user import User
from app.models.outbox_event import OutboxEvent

from app.services.account_deletion_notification_service import (
    EMAIL_EVENT_TYPES,
    queue_deletion_request_notifications,
    queue_recovery_notification,
    queue_deletion_completed_notification,
)


REQUESTED_AT = datetime(
    2026, 12, 15, 10, 30,
    tzinfo=timezone.utc,
)

DEADLINE = REQUESTED_AT + timedelta(days=30)


def make_config(**overrides):
    values = {
        "_env_file": None,
        "database_url": "postgresql://localhost/unit_test",
        "ACCOUNT_DELETION_EMAIL_ENABLED": True,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED": True,
        "ACCOUNT_DELETION_EMAIL_REMINDER_DAYS": 7,
        "ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS": 24,
    }

    values.update(overrides)

    return Settings(**values)


@pytest.fixture
def db():
    session = Mock(spec=Session)

    yield session

    session.commit.assert_not_called()
    session.rollback.assert_not_called()
    session.flush.assert_not_called()


@pytest.fixture
def user():
    return User(
        id=uuid4(),
        email="notification-test@example.test",
        is_active=True,
    )


def common_arguments(user, config):
    return {
        "user": user,
        "requested_at": REQUESTED_AT,
        "recovery_deadline": DEADLINE,
        "config": config,
    }


def queued_events(db):
    return [
        call.args[0]
        for call in db.add.call_args_list
    ]


def assert_event(
    event,
    user,
    kind,
    available_at,
):
    assert isinstance(event, OutboxEvent)

    assert event.event_type == (
        f"account_deletion.email.{kind}"
    )

    assert event.aggregate_id == user.id
    assert event.available_at == available_at

    assert event.payload == {
        "user_id": str(user.id),
        "deletion_requested_at": (
            REQUESTED_AT.isoformat()
        ),
        "recovery_deadline": DEADLINE.isoformat(),
    }


def test_supported_event_types():
    assert EMAIL_EVENT_TYPES == {
        "account_deletion.email.request",
        "account_deletion.email.reminder",
        "account_deletion.email.final_reminder",
        "account_deletion.email.completed",
        "account_deletion.email.recovered",
    }


def test_default_notification_schedule(db, user):
    count = queue_deletion_request_notifications(
        db,
        **common_arguments(user, make_config()),
    )

    assert count == 3

    events = queued_events(db)

    assert len(events) == 3

    expected = [
        ("request", REQUESTED_AT),
        ("reminder", DEADLINE - timedelta(days=7)),
        (
            "final_reminder",
            DEADLINE - timedelta(hours=24),
        ),
    ]

    for event, (kind, available_at) in zip(
        events, expected
    ):
        assert_event(
            event,
            user,
            kind,
            available_at,
        )


@pytest.mark.parametrize(
    "days,hours",
    [
        (10, 48),
        (5, 12),
        (29, 1),
        (1, 12),
    ],
)
def test_custom_reminder_schedule(
    db, user, days, hours
):
    config = make_config(
        ACCOUNT_DELETION_EMAIL_REMINDER_DAYS=days,
        ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS=hours,
    )

    count = queue_deletion_request_notifications(
        db,
        **common_arguments(user, config),
    )

    assert count == 3

    events = queued_events(db)

    assert_event(
        events[1],
        user,
        "reminder",
        DEADLINE - timedelta(days=days),
    )

    assert_event(
        events[2],
        user,
        "final_reminder",
        DEADLINE - timedelta(hours=hours),
    )


def test_reminders_disabled(db, user):
    config = make_config(
        ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED=False,
    )

    count = queue_deletion_request_notifications(
        db,
        **common_arguments(user, config),
    )

    assert count == 1

    db.add.assert_called_once()

    assert_event(
        queued_events(db)[0],
        user,
        "request",
        REQUESTED_AT,
    )


@pytest.mark.parametrize(
    "reminders_enabled",
    [True, False],
)
def test_notifications_disabled(
    db, user, reminders_enabled
):
    config = make_config(
        ACCOUNT_DELETION_EMAIL_ENABLED=False,
        ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED=(
            reminders_enabled
        ),
    )

    common = common_arguments(user, config)

    assert queue_deletion_request_notifications(
        db, **common
    ) == 0

    assert queue_recovery_notification(
        db,
        recovered_at=REQUESTED_AT + timedelta(days=5),
        **common,
    ) == 0

    assert queue_deletion_completed_notification(
        db,
        deleted_at=DEADLINE,
        **common,
    ) == 0

    db.add.assert_not_called()


def test_recovery_notification(db, user):
    recovered_at = REQUESTED_AT + timedelta(days=5)

    count = queue_recovery_notification(
        db,
        recovered_at=recovered_at,
        **common_arguments(user, make_config()),
    )

    assert count == 1

    db.add.assert_called_once()

    assert_event(
        queued_events(db)[0],
        user,
        "recovered",
        recovered_at,
    )


@pytest.mark.parametrize("delay", [0, 60, 3600])
def test_completion_notification(db, user, delay):
    deleted_at = DEADLINE + timedelta(seconds=delay)

    count = queue_deletion_completed_notification(
        db,
        deleted_at=deleted_at,
        **common_arguments(user, make_config()),
    )

    assert count == 1

    db.add.assert_called_once()

    assert_event(
        queued_events(db)[0],
        user,
        "completed",
        deleted_at,
    )


@pytest.mark.parametrize(
    "days,hours",
    [
        (1, 24),
        (1, 48),
        (7, 168),
        (7, 169),
    ],
)
def test_invalid_schedule_configuration(days, hours):
    with pytest.raises(ValidationError):
        make_config(
            ACCOUNT_DELETION_EMAIL_REMINDER_DAYS=days,
            ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS=hours,
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("ACCOUNT_DELETION_EMAIL_REMINDER_DAYS", 0),
        ("ACCOUNT_DELETION_EMAIL_REMINDER_DAYS", 30),
        ("ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS", 0),
        ("ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS", 553),
    ],
)
def test_configuration_bounds(field, value):
    with pytest.raises(ValidationError):
        make_config(**{field: value})


@pytest.mark.parametrize(
    "field",
    ["requested_at", "recovery_deadline"],
)
@pytest.mark.parametrize(
    "invalid",
    [None, "2027-01-14", datetime(2027, 1, 14)],
)
def test_invalid_timestamps(
    db, user, field, invalid
):
    common = common_arguments(user, make_config())

    common[field] = invalid

    with pytest.raises(ValueError):
        queue_deletion_request_notifications(
            db, **common
        )

    db.add.assert_not_called()


@pytest.mark.parametrize(
    "deadline",
    [
        REQUESTED_AT,
        REQUESTED_AT - timedelta(days=1),
    ],
)
def test_invalid_recovery_deadline(
    db, user, deadline
):
    common = common_arguments(user, make_config())

    common["recovery_deadline"] = deadline

    with pytest.raises(ValueError):
        queue_deletion_request_notifications(
            db, **common
        )

    db.add.assert_not_called()


def test_short_recovery_period_rejected(db, user):
    common = common_arguments(user, make_config())

    common["recovery_deadline"] = (
        REQUESTED_AT + timedelta(days=2)
    )

    with pytest.raises(ValueError):
        queue_deletion_request_notifications(
            db, **common
        )

    db.add.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [None, "invalid", datetime(2027, 1, 14)],
)
def test_invalid_recovery_timestamp(
    db, user, invalid
):
    with pytest.raises(ValueError):
        queue_recovery_notification(
            db,
            recovered_at=invalid,
            **common_arguments(user, make_config()),
        )

    db.add.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [None, "invalid", datetime(2027, 1, 14)],
)
def test_invalid_completion_timestamp(
    db, user, invalid
):
    with pytest.raises(ValueError):
        queue_deletion_completed_notification(
            db,
            deleted_at=invalid,
            **common_arguments(user, make_config()),
        )

    db.add.assert_not_called()


@pytest.mark.parametrize(
    "recovered_at",
    [
        REQUESTED_AT - timedelta(microseconds=1),
        DEADLINE,
        DEADLINE + timedelta(microseconds=1),
        DEADLINE + timedelta(days=1),
    ],
)
def test_recovery_outside_recovery_period(
    db, user, recovered_at
):
    with pytest.raises(ValueError):
        queue_recovery_notification(
            db,
            recovered_at=recovered_at,
            **common_arguments(user, make_config()),
        )

    db.add.assert_not_called()


@pytest.mark.parametrize(
    "recovered_at",
    [
        REQUESTED_AT,
        DEADLINE - timedelta(microseconds=1),
    ],
)
def test_valid_recovery_boundary(
    db, user, recovered_at
):
    count = queue_recovery_notification(
        db,
        recovered_at=recovered_at,
        **common_arguments(user, make_config()),
    )

    assert count == 1

    assert_event(
        queued_events(db)[0],
        user,
        "recovered",
        recovered_at,
    )


@pytest.mark.parametrize(
    "deleted_at",
    [
        REQUESTED_AT,
        DEADLINE - timedelta(days=1),
        DEADLINE - timedelta(microseconds=1),
    ],
)
def test_premature_completion_rejected(
    db, user, deleted_at
):
    with pytest.raises(ValueError):
        queue_deletion_completed_notification(
            db,
            deleted_at=deleted_at,
            **common_arguments(user, make_config()),
        )

    db.add.assert_not_called()


def test_completion_at_exact_deadline(db, user):
    count = queue_deletion_completed_notification(
        db,
        deleted_at=DEADLINE,
        **common_arguments(user, make_config()),
    )

    assert count == 1

    assert_event(
        queued_events(db)[0],
        user,
        "completed",
        DEADLINE,
    )
