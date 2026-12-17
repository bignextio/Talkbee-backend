"""Tests for localized account deletion email rendering."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from app.core.localization import load_translations
from app.services.email_service import (
    EmailService,
    EmailDisabledError,
    EmailDeliveryError,
)
from app.services.account_deletion_email_service import (
    AccountDeletionEmailType,
    AccountDeletionEmailError,
    DEADLINE_EMAIL_TYPES,
    format_recovery_deadline,
    render_account_deletion_email,
    send_account_deletion_email,
)


LANGUAGES = ("en", "ml", "kn", "hi", "ta", "te")

DEADLINE = datetime(
    2027, 1, 14, 10, 30,
    tzinfo=timezone.utc,
)

FORMATTED_DEADLINE = (
    "14 January 2027, 10:30 AM UTC"
)


@pytest.fixture(autouse=True)
def prevent_real_smtp():
    with (
        patch(
            "app.services.email_service.smtplib.SMTP"
        ) as smtp,
        patch(
            "app.services.email_service.smtplib.SMTP_SSL"
        ) as smtp_ssl,
    ):
        smtp.side_effect = AssertionError(
            "Real SMTP is prohibited in unit tests"
        )

        smtp_ssl.side_effect = AssertionError(
            "Real SMTP SSL is prohibited in unit tests"
        )

        yield

        smtp.assert_not_called()
        smtp_ssl.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "email_type",
    list(AccountDeletionEmailType),
)
def test_localized_email_templates(
    language,
    email_type,
):
    message = render_account_deletion_email(
        email_type=email_type,
        language=language,
        recovery_deadline=DEADLINE,
    )

    translations = load_translations(language)

    prefix = (
        f"email.account_deletion.{email_type.value}"
    )

    expected_subject = translations[
        f"{prefix}.subject"
    ]

    expected_body = translations[
        f"{prefix}.body"
    ]

    if email_type in DEADLINE_EMAIL_TYPES:
        expected_body = expected_body.format(
            deadline=FORMATTED_DEADLINE
        )

        assert FORMATTED_DEADLINE in message.body

    else:
        assert FORMATTED_DEADLINE not in message.body

    assert message.language == language
    assert message.subject == expected_subject
    assert message.body == expected_body
    assert message.subject.strip()
    assert message.body.strip()
    assert "Emotalker" in message.body
    assert "\r" not in message.subject
    assert "\n" not in message.subject
    assert "{" not in message.body
    assert "}" not in message.body


@pytest.mark.parametrize(
    "language",
    [None, "", "fr", "unsupported"],
)
def test_english_fallback(language):
    message = render_account_deletion_email(
        email_type="request",
        language=language,
        recovery_deadline=DEADLINE,
    )

    expected = render_account_deletion_email(
        email_type="request",
        language="en",
        recovery_deadline=DEADLINE,
    )

    assert message == expected
    assert message.language == "en"


@pytest.mark.parametrize(
    "language,expected",
    [
        ("en-US", "en"),
        ("hi-IN", "hi"),
        ("ta-IN", "ta"),
    ],
)
def test_regional_language_codes(
    language,
    expected,
):
    message = render_account_deletion_email(
        email_type="recovered",
        language=language,
    )

    assert message.language == expected


@pytest.mark.parametrize(
    "email_type",
    ["unknown", "", None, 123],
)
def test_invalid_notification_type(email_type):
    with pytest.raises(AccountDeletionEmailError):
        render_account_deletion_email(
            email_type=email_type,
        )


@pytest.mark.parametrize(
    "email_type",
    [
        "request",
        "reminder",
        "final_reminder",
    ],
)
@pytest.mark.parametrize(
    "deadline",
    [
        None,
        "2027-01-14",
        datetime(2027, 1, 14),
    ],
)
def test_invalid_required_deadline(
    email_type,
    deadline,
):
    with pytest.raises(AccountDeletionEmailError):
        render_account_deletion_email(
            email_type=email_type,
            recovery_deadline=deadline,
        )


@pytest.mark.parametrize(
    "email_type",
    ["completed", "recovered"],
)
def test_deadline_not_required(email_type):
    message = render_account_deletion_email(
        email_type=email_type,
    )

    assert message.subject
    assert message.body


def test_utc_deadline_format():
    assert format_recovery_deadline(
        DEADLINE
    ) == FORMATTED_DEADLINE


def test_ist_deadline_conversion():
    ist = timezone(
        timedelta(hours=5, minutes=30)
    )

    deadline = datetime(
        2027, 1, 14, 16, 0,
        tzinfo=ist,
    )

    assert format_recovery_deadline(
        deadline
    ) == FORMATTED_DEADLINE


def test_negative_timezone_conversion():
    offset = timezone(
        timedelta(hours=-5)
    )

    deadline = datetime(
        2027, 1, 14, 5, 30,
        tzinfo=offset,
    )

    assert format_recovery_deadline(
        deadline
    ) == FORMATTED_DEADLINE


def test_deadline_drops_seconds_and_uses_12_hour_clock():
    assert format_recovery_deadline(
        datetime(2027, 1, 15, 12, 27, 54, 425550, tzinfo=timezone.utc)
    ) == "15 January 2027, 12:27 PM UTC"
    assert format_recovery_deadline(
        datetime(2027, 3, 1, 0, 5, tzinfo=timezone.utc)
    ) == "1 March 2027, 12:05 AM UTC"


def test_deadline_conversion_crosses_date():
    ist = timezone(
        timedelta(hours=5, minutes=30)
    )

    deadline = datetime(
        2027, 1, 14, 1, 0,
        tzinfo=ist,
    )

    assert format_recovery_deadline(
        deadline
    ) == "13 January 2027, 7:30 PM UTC"


@pytest.mark.parametrize(
    "email_type",
    list(AccountDeletionEmailType),
)
def test_mock_email_delivery(email_type):
    service = Mock(spec=EmailService)

    expected = render_account_deletion_email(
        email_type=email_type,
        language="ml",
        recovery_deadline=DEADLINE,
    )

    send_account_deletion_email(
        recipient="test@example.test",
        email_type=email_type,
        language="ml",
        recovery_deadline=DEADLINE,
        email_service=service,
    )

    service.send_email.assert_called_once_with(
        recipient="test@example.test",
        subject=expected.subject,
        body=expected.body,
        html_body=expected.html_body,
    )


def test_default_email_service():
    with patch(
        "app.services.account_deletion_email_service.EmailService"
    ) as factory:

        send_account_deletion_email(
            recipient="test@example.test",
            email_type="recovered",
            language="en",
        )

        factory.assert_called_once_with()

        factory.return_value.send_email.assert_called_once()


@pytest.mark.parametrize(
    "error_type",
    [EmailDisabledError, EmailDeliveryError],
)
def test_delivery_errors_propagate(error_type):
    service = Mock(spec=EmailService)

    service.send_email.side_effect = error_type(
        "Email delivery unavailable"
    )

    with pytest.raises(error_type):
        send_account_deletion_email(
            recipient="test@example.test",
            email_type="recovered",
            email_service=service,
        )


def test_invalid_template_prevents_delivery():
    service = Mock(spec=EmailService)

    with pytest.raises(AccountDeletionEmailError):
        send_account_deletion_email(
            recipient="test@example.test",
            email_type="request",
            recovery_deadline=None,
            email_service=service,
        )

    service.send_email.assert_not_called()


def test_missing_deadline_placeholder():
    with patch(
        "app.services.account_deletion_email_service.translate",
        side_effect=[
            "Account deletion request",
            "Recovery deadline missing",
        ],
    ):
        with pytest.raises(AccountDeletionEmailError):
            render_account_deletion_email(
                email_type="request",
                recovery_deadline=DEADLINE,
            )


@pytest.mark.parametrize(
    "subject,body",
    [
        ("", "Valid body"),
        ("Valid subject", ""),
        (
            "email.account_deletion.recovered.subject",
            "Valid body",
        ),
        (
            "Valid subject",
            "email.account_deletion.recovered.body",
        ),
        (
            "Valid subject",
            "Unresolved {placeholder}",
        ),
    ],
)
def test_invalid_translation_template(
    subject,
    body,
):
    with patch(
        "app.services.account_deletion_email_service.translate",
        side_effect=[subject, body],
    ):
        with pytest.raises(AccountDeletionEmailError):
            render_account_deletion_email(
                email_type="recovered",
            )


@pytest.mark.parametrize(
    "email_type",
    list(AccountDeletionEmailType),
)
def test_email_idempotency_forwarding(email_type):
    service = Mock(spec=EmailService)

    key = "account-deletion-email/test-event-123"

    expected = render_account_deletion_email(
        email_type=email_type,
        language="ml",
        recovery_deadline=DEADLINE,
    )

    send_account_deletion_email(
        recipient="test@example.test",
        email_type=email_type,
        language="ml",
        recovery_deadline=DEADLINE,
        email_service=service,
        idempotency_key=key,
    )

    service.send_email.assert_called_once_with(
        recipient="test@example.test",
        subject=expected.subject,
        body=expected.body,
        html_body=expected.html_body,
        idempotency_key=key,
    )


def test_invalid_template_with_idempotency_key():
    service = Mock(spec=EmailService)

    with pytest.raises(AccountDeletionEmailError):
        send_account_deletion_email(
            recipient="test@example.test",
            email_type="request",
            recovery_deadline=None,
            email_service=service,
            idempotency_key="test-event-123",
        )

    service.send_email.assert_not_called()


def test_explicit_none_idempotency_key():
    service = Mock(spec=EmailService)

    expected = render_account_deletion_email(
        email_type="recovered",
        language="en",
    )

    send_account_deletion_email(
        recipient="test@example.test",
        email_type="recovered",
        language="en",
        email_service=service,
        idempotency_key=None,
    )

    service.send_email.assert_called_once_with(
        recipient="test@example.test",
        subject=expected.subject,
        body=expected.body,
        html_body=expected.html_body,
    )
