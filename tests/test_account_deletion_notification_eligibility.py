"""Tests for account deletion notification eligibility."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.models.user import User

from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
)

from app.services.account_deletion_notification_eligibility import (
    InvalidNotificationEventError,
    parse_notification_event,
    evaluate_notification_eligibility,
)


PREFIX = "account_deletion.email."

REQUESTED_AT = datetime(
    2026, 12, 1, 10, 0, tzinfo=timezone.utc
)

DEADLINE = REQUESTED_AT + timedelta(days=30)

DEADLINE_TYPES = (
    "request",
    "reminder",
    "final_reminder",
)


@pytest.fixture
def user():
    return User(
        id=uuid4(),
        email="eligibility@example.test",
        is_active=True,
        is_deletion_requested=True,
        deletion_requested_at=REQUESTED_AT,
        scheduled_deletion_at=DEADLINE,
        tokens_invalidated_at=REQUESTED_AT,
        deleted_at=None,
    )


@pytest.fixture
def payload(user):
    return {
        "user_id": str(user.id),
        "deletion_requested_at": REQUESTED_AT.isoformat(),
        "recovery_deadline": DEADLINE.isoformat(),
    }


def make_event(kind, user, payload):
    return parse_notification_event(
        PREFIX + kind,
        user.id,
        payload,
    )


def evaluate(
    kind,
    user,
    payload,
    *,
    now=REQUESTED_AT,
):
    event = make_event(kind, user, payload)

    return evaluate_notification_eligibility(
        event,
        user,
        now=now,
    )


def recover(user):
    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None


def finalize(user):
    user.is_active = False
    user.is_deletion_requested = False
    user.deleted_at = DEADLINE
    user.tokens_invalidated_at = DEADLINE


@pytest.mark.parametrize(
    "kind",
    tuple(AccountDeletionEmailType),
)
def test_parse_valid_event(kind, user, payload):
    event = make_event(kind.value, user, payload)

    assert event.user_id == user.id
    assert event.email_type == kind
    assert event.requested_at == REQUESTED_AT
    assert event.recovery_deadline == DEADLINE


@pytest.mark.parametrize(
    "kind",
    (
        "",
        "call_cleanup",
        "account_deletion.email.unknown",
        None,
        123,
        [],
    ),
)
def test_invalid_event_type(kind, user, payload):
    with pytest.raises(InvalidNotificationEventError):
        parse_notification_event(
            kind,
            user.id,
            payload,
        )


@pytest.mark.parametrize(
    "invalid",
    (None, [], "", 123),
)
def test_invalid_payload_type(invalid, user):
    with pytest.raises(InvalidNotificationEventError):
        parse_notification_event(
            PREFIX + "request",
            user.id,
            invalid,
        )


@pytest.mark.parametrize(
    "field",
    (
        "user_id",
        "deletion_requested_at",
        "recovery_deadline",
    ),
)
def test_missing_payload_field(field, user, payload):
    payload.pop(field)

    with pytest.raises(InvalidNotificationEventError):
        make_event("request", user, payload)


def test_unexpected_payload_field(user, payload):
    payload["email"] = user.email

    with pytest.raises(InvalidNotificationEventError):
        make_event("request", user, payload)


@pytest.mark.parametrize(
    "value",
    ("invalid", None, 123, ""),
)
def test_invalid_user_id(value, user, payload):
    payload["user_id"] = value

    with pytest.raises(InvalidNotificationEventError):
        make_event("request", user, payload)


def test_aggregate_id_mismatch(user, payload):
    with pytest.raises(InvalidNotificationEventError):
        parse_notification_event(
            PREFIX + "request",
            uuid4(),
            payload,
        )


@pytest.mark.parametrize(
    "field",
    (
        "deletion_requested_at",
        "recovery_deadline",
    ),
)
@pytest.mark.parametrize(
    "value",
    (
        None,
        123,
        "invalid",
        "2026-12-01",
        "2026-12-01T10:00:00",
    ),
)
def test_invalid_timestamp(field, value, user, payload):
    payload[field] = value

    with pytest.raises(InvalidNotificationEventError):
        make_event("request", user, payload)


@pytest.mark.parametrize("days", (0, -1))
def test_invalid_recovery_period(days, user, payload):
    payload["recovery_deadline"] = (
        REQUESTED_AT + timedelta(days=days)
    ).isoformat()

    with pytest.raises(InvalidNotificationEventError):
        make_event("request", user, payload)


def test_equivalent_timezone_offsets(user, payload):
    offset = timezone(timedelta(hours=5, minutes=30))

    payload["deletion_requested_at"] = (
        REQUESTED_AT.astimezone(offset).isoformat()
    )

    payload["recovery_deadline"] = (
        DEADLINE.astimezone(offset).isoformat()
    )

    result = evaluate("request", user, payload)

    assert result.eligible is True


@pytest.mark.parametrize(
    "kind,days",
    (
        ("request", 0),
        ("reminder", 23),
        ("final_reminder", 29),
    ),
)
def test_pending_notification(kind, days, user, payload):
    result = evaluate(
        kind,
        user,
        payload,
        now=REQUESTED_AT + timedelta(days=days),
    )

    assert result.eligible is True
    assert result.reason == "eligible"


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
@pytest.mark.parametrize("seconds", (0, 1))
def test_expired_notification(
    kind, seconds, user, payload
):
    result = evaluate(
        kind,
        user,
        payload,
        now=DEADLINE + timedelta(seconds=seconds),
    )

    assert result.eligible is False
    assert result.reason == "recovery_period_expired"


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
def test_just_before_deadline(kind, user, payload):
    result = evaluate(
        kind,
        user,
        payload,
        now=DEADLINE - timedelta(microseconds=1),
    )

    assert result.eligible is True


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
def test_recovered_account_suppresses_reminders(
    kind, user, payload
):
    recover(user)

    result = evaluate(kind, user, payload)

    assert result.eligible is False
    assert result.reason == "request_not_pending"


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
def test_deleted_account_suppresses_reminders(
    kind, user, payload
):
    finalize(user)

    result = evaluate(
        kind,
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is False
    assert result.reason == "account_deleted"


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
def test_inactive_pending_account(kind, user, payload):
    user.is_active = False

    result = evaluate(kind, user, payload)

    assert result.eligible is False
    assert result.reason == "account_inactive"


@pytest.mark.parametrize("kind", DEADLINE_TYPES)
def test_superseded_request(kind, user, payload):
    user.deletion_requested_at += timedelta(days=1)
    user.scheduled_deletion_at += timedelta(days=1)

    result = evaluate(
        kind,
        user,
        payload,
        now=REQUESTED_AT + timedelta(days=1),
    )

    assert result.eligible is False
    assert result.reason == "request_superseded"


def test_mismatched_deadline(user, payload):
    user.scheduled_deletion_at += timedelta(seconds=1)

    result = evaluate("request", user, payload)

    assert result.eligible is False
    assert result.reason == "request_superseded"


def test_missing_user(user, payload):
    event = make_event("request", user, payload)

    result = evaluate_notification_eligibility(
        event,
        None,
        now=REQUESTED_AT,
    )

    assert result.eligible is False
    assert result.reason == "user_not_found"


def test_user_mismatch(user, payload):
    event = make_event("request", user, payload)

    user.id = uuid4()

    result = evaluate_notification_eligibility(
        event,
        user,
        now=REQUESTED_AT,
    )

    assert result.eligible is False
    assert result.reason == "user_mismatch"


def test_future_request(user, payload):
    result = evaluate(
        "request",
        user,
        payload,
        now=REQUESTED_AT - timedelta(seconds=1),
    )

    assert result.eligible is False
    assert result.reason == "request_in_future"


@pytest.mark.parametrize(
    "now",
    (None, "invalid", datetime(2026, 12, 1)),
)
def test_invalid_current_time(now, user, payload):
    event = make_event("request", user, payload)

    with pytest.raises(ValueError):
        evaluate_notification_eligibility(
            event,
            user,
            now=now,
        )


def test_valid_recovery_confirmation(user, payload):
    recover(user)

    result = evaluate("recovered", user, payload)

    assert result.eligible is True


def test_recovery_confirmation_after_deadline(user, payload):
    recover(user)

    result = evaluate(
        "recovered",
        user,
        payload,
        now=DEADLINE + timedelta(days=1),
    )

    assert result.eligible is True


def test_pending_account_recovery_confirmation(user, payload):
    result = evaluate("recovered", user, payload)

    assert result.eligible is False
    assert result.reason == "account_not_recovered"


def test_deleted_account_recovery_confirmation(user, payload):
    finalize(user)

    result = evaluate(
        "recovered",
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is False


def test_inactive_recovered_account(user, payload):
    recover(user)
    user.is_active = False

    result = evaluate("recovered", user, payload)

    assert result.eligible is False


@pytest.mark.parametrize(
    "field",
    ("deletion_requested_at", "scheduled_deletion_at"),
)
def test_incomplete_recovery_state(field, user, payload):
    recover(user)

    setattr(user, field, REQUESTED_AT)

    result = evaluate("recovered", user, payload)

    assert result.eligible is False


@pytest.mark.parametrize(
    "cutoff",
    (
        None,
        REQUESTED_AT + timedelta(days=1),
        REQUESTED_AT - timedelta(days=1),
    ),
)
def test_superseded_recovery(cutoff, user, payload):
    recover(user)

    user.tokens_invalidated_at = cutoff

    result = evaluate("recovered", user, payload)

    assert result.eligible is False
    assert result.reason == "recovery_superseded"


def test_valid_completion(user, payload):
    finalize(user)

    result = evaluate(
        "completed",
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is True


def test_delayed_completion_delivery(user, payload):
    finalize(user)

    result = evaluate(
        "completed",
        user,
        payload,
        now=DEADLINE + timedelta(days=2),
    )

    assert result.eligible is True


def test_pending_account_completion(user, payload):
    result = evaluate("completed", user, payload)

    assert result.eligible is False
    assert result.reason == "account_not_deleted"


def test_recovered_account_completion(user, payload):
    recover(user)

    result = evaluate("completed", user, payload)

    assert result.eligible is False


@pytest.mark.parametrize(
    "field",
    ("is_active", "is_deletion_requested"),
)
def test_inconsistent_deleted_state(field, user, payload):
    finalize(user)

    setattr(user, field, True)

    result = evaluate(
        "completed",
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is False


def test_completion_request_mismatch(user, payload):
    finalize(user)

    user.deletion_requested_at += timedelta(seconds=1)

    result = evaluate(
        "completed",
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is False
    assert result.reason == "request_superseded"


@pytest.mark.parametrize("seconds", (-1, 1))
def test_invalid_completion_timestamp(
    seconds, user, payload
):
    finalize(user)

    user.deleted_at = DEADLINE + timedelta(
        seconds=seconds
    )

    result = evaluate(
        "completed",
        user,
        payload,
        now=DEADLINE,
    )

    assert result.eligible is False
    assert result.reason == "invalid_completion_timestamp"
