"""Tests for account deletion notification delivery."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.models.user import User

from app.services import (
    account_deletion_notification_delivery as delivery,
)

from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
)

from app.services.email_service import (
    EmailDeliveryError,
    EmailConfigurationError,
    EmailValidationError,
)


PREFIX = "account_deletion.email."

NOW = datetime(
    2026, 12, 30, 10, 0,
    tzinfo=timezone.utc,
)

REQUESTED_AT = NOW - timedelta(days=29)
DEADLINE = REQUESTED_AT + timedelta(days=30)


@pytest.fixture(autouse=True)
def block_real_smtp(monkeypatch):
    smtp = Mock(
        side_effect=AssertionError(
            "Real SMTP connection is forbidden"
        )
    )

    smtp_ssl = Mock(
        side_effect=AssertionError(
            "Real SMTP SSL connection is forbidden"
        )
    )

    monkeypatch.setattr("smtplib.SMTP", smtp)
    monkeypatch.setattr("smtplib.SMTP_SSL", smtp_ssl)

    yield

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


@pytest.fixture(autouse=True)
def configure_delivery(monkeypatch):
    monkeypatch.setattr(
        delivery.settings,
        "EMAIL_PROVIDER",
        "smtp",
    )

    monkeypatch.setattr(
        delivery.settings,
        "RESEND_ENABLED",
        False,
    )

    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        True,
    )

    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        True,
    )

    monkeypatch.setattr(
        delivery.settings,
        "SMTP_ENABLED",
        True,
    )

    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW

    monkeypatch.setattr(
        delivery,
        "datetime",
        clock,
    )


@pytest.fixture
def user():
    return User(
        id=uuid4(),
        email="delivery-test@example.test",
        preferred_language="en",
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
        "deletion_requested_at": (
            REQUESTED_AT.isoformat()
        ),
        "recovery_deadline": DEADLINE.isoformat(),
    }


@pytest.fixture
def db(user):
    session = Mock(spec=Session)
    session.get.return_value = user

    yield session

    session.commit.assert_not_called()
    session.rollback.assert_not_called()
    session.flush.assert_not_called()
    session.close.assert_not_called()


@pytest.fixture(autouse=True)
def send(monkeypatch):
    sender = Mock()

    monkeypatch.setattr(
        delivery,
        "send_account_deletion_email",
        sender,
    )

    return sender


def deliver(
    db,
    user,
    payload,
    kind="request",
):
    return delivery.deliver_account_deletion_notification(
        db,
        event_type=PREFIX + kind,
        aggregate_id=user.id,
        payload=payload,
    )


@pytest.mark.parametrize(
    "language",
    ("en", "ml", "kn", "hi", "ta", "te"),
)
def test_localized_delivery(
    language, db, user, payload, send
):
    user.preferred_language = language

    result = deliver(db, user, payload)

    assert result.status == "sent"
    assert result.reason == "email_sent"

    db.get.assert_called_once_with(
        User,
        user.id,
        populate_existing=True,
    )

    send.assert_called_once_with(
        recipient=user.email,
        email_type=AccountDeletionEmailType.REQUEST,
        language=language,
        recovery_deadline=DEADLINE,
    )


@pytest.mark.parametrize(
    "kind",
    ("request", "reminder", "final_reminder"),
)
def test_pending_notification_delivery(
    kind, db, user, payload, send
):
    result = deliver(
        db, user, payload, kind
    )

    assert result.status == "sent"

    send.assert_called_once_with(
        recipient=user.email,
        email_type=AccountDeletionEmailType(kind),
        language=user.preferred_language,
        recovery_deadline=DEADLINE,
    )


def test_current_recipient_and_language(
    db, user, payload, send
):
    user.email = "updated@example.test"
    user.preferred_language = "ta"

    result = deliver(db, user, payload)

    assert result.status == "sent"

    send.assert_called_once_with(
        recipient="updated@example.test",
        email_type=AccountDeletionEmailType.REQUEST,
        language="ta",
        recovery_deadline=DEADLINE,
    )


@pytest.mark.parametrize(
    "flag,reason",
    (
        (
            "ACCOUNT_DELETION_EMAIL_ENABLED",
            "notifications_disabled",
        ),
        (
            "SMTP_ENABLED",
            "smtp_disabled",
        ),
    ),
)
def test_disabled_delivery(
    flag, reason, db, user,
    payload, send, monkeypatch
):
    monkeypatch.setattr(
        delivery.settings,
        flag,
        False,
    )

    result = deliver(db, user, payload)

    assert result.status == "deferred"
    assert result.reason == reason

    send.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    ("reminder", "final_reminder"),
)
def test_disabled_reminders(
    kind, db, user, payload,
    send, monkeypatch
):
    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        False,
    )

    result = deliver(
        db, user, payload, kind
    )

    assert result.status == "deferred"
    assert result.reason == "reminders_disabled"

    send.assert_not_called()


def test_request_allowed_without_reminders(
    db, user, payload, send, monkeypatch
):
    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        False,
    )

    result = deliver(db, user, payload)

    assert result.status == "sent"

    send.assert_called_once()


@pytest.mark.parametrize(
    "invalid",
    (None, {}, [], "invalid", 123),
)
def test_invalid_payload(
    invalid, db, user, send
):
    result = deliver(
        db, user, invalid
    )

    assert result.status == "rejected"
    assert result.reason == "invalid_notification_event"

    db.get.assert_not_called()
    send.assert_not_called()


def test_invalid_event_type(
    db, user, payload, send
):
    result = deliver(
        db, user, payload, "unknown"
    )

    assert result.status == "rejected"

    db.get.assert_not_called()
    send.assert_not_called()


def test_mismatched_aggregate(
    db, user, payload, send
):
    payload["user_id"] = str(uuid4())

    result = deliver(db, user, payload)

    assert result.status == "rejected"

    db.get.assert_not_called()
    send.assert_not_called()


def test_missing_user(
    db, user, payload, send
):
    db.get.return_value = None

    result = deliver(db, user, payload)

    assert result.status == "suppressed"
    assert result.reason == "user_not_found"

    send.assert_not_called()


@pytest.mark.parametrize(
    "email",
    (None, "", "   "),
)
def test_missing_recipient(
    email, db, user, payload, send
):
    # Simulate invalid stored data without invoking
    # the User model's email assignment validator.
    set_committed_value(user, "email", email)

    result = deliver(db, user, payload)

    assert result.status == "rejected"
    assert result.reason == "missing_recipient_email"

    send.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    ("request", "reminder", "final_reminder"),
)
def test_recovered_account_suppression(
    kind, db, user, payload, send
):
    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None

    result = deliver(
        db, user, payload, kind
    )

    assert result.status == "suppressed"
    assert result.reason == "request_not_pending"

    send.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    ("request", "reminder", "final_reminder"),
)
def test_expired_notification(
    kind, db, user, payload, send
):
    delivery.datetime.now.return_value = DEADLINE

    result = deliver(
        db, user, payload, kind
    )

    assert result.status == "suppressed"
    assert result.reason == "recovery_period_expired"

    send.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    ("request", "reminder", "final_reminder"),
)
def test_superseded_notification(
    kind, db, user, payload, send
):
    user.deletion_requested_at += timedelta(days=1)
    user.scheduled_deletion_at += timedelta(days=1)

    result = deliver(
        db, user, payload, kind
    )

    assert result.status == "suppressed"
    assert result.reason == "request_superseded"

    send.assert_not_called()


def test_recovery_confirmation(
    db, user, payload, send
):
    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None

    result = deliver(
        db, user, payload, "recovered"
    )

    assert result.status == "sent"

    send.assert_called_once_with(
        recipient=user.email,
        email_type=AccountDeletionEmailType.RECOVERED,
        language=user.preferred_language,
        recovery_deadline=DEADLINE,
    )


def test_superseded_recovery(
    db, user, payload, send
):
    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None

    user.tokens_invalidated_at = (
        REQUESTED_AT + timedelta(days=1)
    )

    result = deliver(
        db, user, payload, "recovered"
    )

    assert result.status == "suppressed"
    assert result.reason == "recovery_superseded"

    send.assert_not_called()


def test_completion_confirmation(
    db, user, payload, send
):
    user.is_active = False
    user.is_deletion_requested = False
    user.deleted_at = DEADLINE

    delivery.datetime.now.return_value = DEADLINE

    result = deliver(
        db, user, payload, "completed"
    )

    assert result.status == "sent"

    send.assert_called_once_with(
        recipient=user.email,
        email_type=AccountDeletionEmailType.COMPLETED,
        language=user.preferred_language,
        recovery_deadline=DEADLINE,
    )


def test_premature_completion(
    db, user, payload, send
):
    result = deliver(
        db, user, payload, "completed"
    )

    assert result.status == "suppressed"
    assert result.reason == "account_not_deleted"

    send.assert_not_called()


@pytest.mark.parametrize(
    "error_type",
    (
        EmailDeliveryError,
        EmailConfigurationError,
        EmailValidationError,
    ),
)
def test_email_failure_propagation(
    error_type, db, user, payload, send
):
    send.side_effect = error_type(
        "Synthetic email failure"
    )

    with pytest.raises(error_type):
        deliver(db, user, payload)

    send.assert_called_once()


def test_database_failure(
    db, user, payload, send
):
    db.get.side_effect = SQLAlchemyError(
        "Synthetic database failure"
    )

    with pytest.raises(SQLAlchemyError):
        deliver(db, user, payload)

    send.assert_not_called()


def test_suppression_when_notifications_disabled(
    db, user, payload, send, monkeypatch
):
    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        False,
    )

    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None

    result = deliver(db, user, payload)

    assert result.status == "suppressed"
    assert result.reason == "request_not_pending"

    send.assert_not_called()

@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    request = Mock(
        side_effect=AssertionError(
            "Real HTTP delivery is forbidden"
        )
    )

    network = Mock(
        side_effect=AssertionError(
            "Real network access is forbidden"
        )
    )

    monkeypatch.setattr(
        "requests.sessions.Session.request",
        request,
    )

    monkeypatch.setattr(
        "requests.sessions.Session.send",
        network,
    )

    yield

    request.assert_not_called()
    network.assert_not_called()


@pytest.mark.parametrize(
    "provider,smtp_enabled,resend_enabled,expected_enabled",
    [
        ("smtp", False, False, False),
        ("smtp", False, True, False),
        ("smtp", True, False, True),
        ("smtp", True, True, True),
        ("resend", False, False, False),
        ("resend", False, True, True),
        ("resend", True, False, False),
        ("resend", True, True, True),
    ],
)
def test_selected_provider_delivery(
    provider,
    smtp_enabled,
    resend_enabled,
    expected_enabled,
    db,
    user,
    payload,
    send,
    monkeypatch,
):
    monkeypatch.setattr(
        delivery.settings,
        "EMAIL_PROVIDER",
        provider,
    )

    monkeypatch.setattr(
        delivery.settings,
        "SMTP_ENABLED",
        smtp_enabled,
    )

    monkeypatch.setattr(
        delivery.settings,
        "RESEND_ENABLED",
        resend_enabled,
    )

    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED",
        False,
    )

    result = deliver(db, user, payload)

    if expected_enabled:
        assert result.status == "sent"
        assert result.reason == "email_sent"

        send.assert_called_once_with(
            recipient=user.email,
            email_type=AccountDeletionEmailType.REQUEST,
            language=user.preferred_language,
            recovery_deadline=DEADLINE,
        )
    else:
        assert result.status == "deferred"
        assert result.reason == f"{provider}_disabled"

        send.assert_not_called()


@pytest.mark.parametrize(
    "provider",
    ("smtp", "resend"),
)
def test_notification_idempotency_forwarding(
    provider,
    db,
    user,
    payload,
    send,
    monkeypatch,
):
    monkeypatch.setattr(
        delivery.settings,
        "EMAIL_PROVIDER",
        provider,
    )

    monkeypatch.setattr(
        delivery.settings,
        "SMTP_ENABLED",
        provider == "smtp",
    )

    monkeypatch.setattr(
        delivery.settings,
        "RESEND_ENABLED",
        provider == "resend",
    )

    key = f"account-deletion-email/{uuid4()}"

    result = delivery.deliver_account_deletion_notification(
        db,
        event_type=PREFIX + "request",
        aggregate_id=user.id,
        payload=payload,
        idempotency_key=key,
    )

    assert result.status == "sent"

    send.assert_called_once_with(
        recipient=user.email,
        email_type=AccountDeletionEmailType.REQUEST,
        language=user.preferred_language,
        recovery_deadline=DEADLINE,
        idempotency_key=key,
    )


def test_disabled_notification_with_idempotency_key(
    db,
    user,
    payload,
    send,
    monkeypatch,
):
    monkeypatch.setattr(
        delivery.settings,
        "ACCOUNT_DELETION_EMAIL_ENABLED",
        False,
    )

    result = delivery.deliver_account_deletion_notification(
        db,
        event_type=PREFIX + "request",
        aggregate_id=user.id,
        payload=payload,
        idempotency_key=(
            f"account-deletion-email/{uuid4()}"
        ),
    )

    assert result.status == "deferred"
    assert result.reason == "notifications_disabled"

    send.assert_not_called()
