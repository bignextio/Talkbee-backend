"""Unit tests for secure SMTP email delivery."""

import smtplib
import ssl
from unittest.mock import patch

import pytest

from app.core.config import Settings
from app.services.email_service import (
    EmailService,
    EmailDisabledError,
    EmailConfigurationError,
    EmailValidationError,
    EmailDeliveryError,
)


def make_config(**overrides):
    values = {
        "database_url": "postgresql://localhost/unit_test",
        "SMTP_ENABLED": True,
        "SMTP_HOST": "smtp.example.test",
        "SMTP_PORT": 587,
        "SMTP_USERNAME": "test-user",
        "SMTP_PASSWORD": "fake-test-password",
        "SMTP_FROM_EMAIL": "notifications@example.test",
        "SMTP_FROM_NAME": "Emotalker",
        "SMTP_USE_TLS": True,
        "SMTP_USE_SSL": False,
        "SMTP_TIMEOUT_SECONDS": 10,
    }

    values.update(overrides)

    return Settings(_env_file=None, **values)


@pytest.fixture(autouse=True)
def smtp_connections():
    with (
        patch(
            "app.services.email_service.smtplib.SMTP"
        ) as smtp,
        patch(
            "app.services.email_service.smtplib.SMTP_SSL"
        ) as smtp_ssl,
    ):
        client = smtp.return_value.__enter__.return_value
        client.send_message.return_value = {}

        ssl_client = (
            smtp_ssl.return_value.__enter__.return_value
        )
        ssl_client.send_message.return_value = {}

        yield smtp, smtp_ssl, client, ssl_client


def send_test_email(service):
    service.send_email(
        recipient="recipient@example.test",
        subject="Account deletion",
        body="Your account deletion request was received.",
    )


def test_disabled_smtp(smtp_connections):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(
        make_config(SMTP_ENABLED=False)
    )

    with pytest.raises(EmailDisabledError):
        send_test_email(service)

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"SMTP_HOST": ""},
        {"SMTP_HOST": "   "},
        {"SMTP_FROM_EMAIL": ""},
        {"SMTP_FROM_EMAIL": "invalid-address"},
        {"SMTP_FROM_EMAIL": "user@"},
        {"SMTP_FROM_EMAIL": "@example.test"},
        {
            "SMTP_USE_TLS": True,
            "SMTP_USE_SSL": True,
        },
        {
            "SMTP_USE_TLS": False,
            "SMTP_USE_SSL": False,
        },
        {"SMTP_USERNAME": ""},
        {"SMTP_PASSWORD": ""},
    ],
)
def test_invalid_configuration(
    smtp_connections,
    overrides,
):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(
        make_config(**overrides)
    )

    with pytest.raises(EmailConfigurationError):
        send_test_email(service)

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


def test_starttls_delivery(smtp_connections):
    smtp, smtp_ssl, client, _ = smtp_connections

    service = EmailService(make_config())

    send_test_email(service)

    smtp.assert_called_once_with(
        host="smtp.example.test",
        port=587,
        timeout=10,
    )

    smtp_ssl.assert_not_called()

    client.starttls.assert_called_once()

    context = client.starttls.call_args.kwargs["context"]

    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED

    assert client.ehlo.call_count == 2

    client.login.assert_called_once_with(
        "test-user",
        "fake-test-password",
    )

    client.send_message.assert_called_once()

    methods = [
        call[0] for call in client.method_calls
    ]

    assert methods == [
        "ehlo",
        "starttls",
        "ehlo",
        "login",
        "send_message",
    ]


def test_implicit_tls_delivery(smtp_connections):
    smtp, smtp_ssl, _, client = smtp_connections

    service = EmailService(
        make_config(
            SMTP_PORT=465,
            SMTP_USE_TLS=False,
            SMTP_USE_SSL=True,
        )
    )

    send_test_email(service)

    smtp.assert_not_called()
    smtp_ssl.assert_called_once()

    kwargs = smtp_ssl.call_args.kwargs

    assert kwargs["host"] == "smtp.example.test"
    assert kwargs["port"] == 465
    assert kwargs["timeout"] == 10
    assert kwargs["context"].check_hostname is True
    assert (
        kwargs["context"].verify_mode
        == ssl.CERT_REQUIRED
    )

    client.starttls.assert_not_called()
    client.login.assert_called_once()
    client.send_message.assert_called_once()


def test_unauthenticated_relay(smtp_connections):
    _, _, client, _ = smtp_connections

    service = EmailService(
        make_config(
            SMTP_USERNAME="",
            SMTP_PASSWORD="",
        )
    )

    send_test_email(service)

    client.starttls.assert_called_once()
    client.login.assert_not_called()
    client.send_message.assert_called_once()


@pytest.mark.parametrize(
    "recipient",
    [
        "",
        "   ",
        None,
        "invalid-address",
        "user@",
        "@example.test",
        "one@example.test,two@example.test",
        "user@example.test\nBcc: other@example.test",
    ],
)
def test_invalid_recipient(
    smtp_connections,
    recipient,
):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        service.send_email(
            recipient=recipient,
            subject="Test",
            body="Test body",
        )

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


@pytest.mark.parametrize(
    "subject",
    [
        "",
        "   ",
        None,
        "Subject\nBcc: other@example.test",
        "Subject\rBcc: other@example.test",
        "Subject\r\nBcc: other@example.test",
    ],
)
def test_invalid_subject(
    smtp_connections,
    subject,
):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        service.send_email(
            recipient="recipient@example.test",
            subject=subject,
            body="Test body",
        )

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


@pytest.mark.parametrize("body", ["", "   ", None])
def test_invalid_body(smtp_connections, body):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        service.send_email(
            recipient="recipient@example.test",
            subject="Test",
            body=body,
        )

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


@pytest.mark.parametrize("html_body", ["", "   ", 123])
def test_invalid_html(smtp_connections, html_body):
    smtp, smtp_ssl, _, _ = smtp_connections

    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        service.send_email(
            recipient="recipient@example.test",
            subject="Test",
            body="Test body",
            html_body=html_body,
        )

    smtp.assert_not_called()
    smtp_ssl.assert_not_called()


def test_plain_text_message(smtp_connections):
    _, _, client, _ = smtp_connections

    service = EmailService(make_config())

    send_test_email(service)

    message = client.send_message.call_args.args[0]

    assert message["From"].addresses[0].display_name == (
        "Emotalker"
    )

    assert message["From"].addresses[0].addr_spec == (
        "notifications@example.test"
    )

    assert message["To"].addresses[0].addr_spec == (
        "recipient@example.test"
    )

    assert message["Subject"] == "Account deletion"

    assert message.get_content_type() == "text/plain"

    assert message.get_content().strip() == (
        "Your account deletion request was received."
    )


def test_html_message(smtp_connections):
    _, _, client, _ = smtp_connections

    service = EmailService(make_config())

    service.send_email(
        recipient="recipient@example.test",
        subject="Test HTML",
        body="Plain text version",
        html_body="<p>HTML version</p>",
    )

    message = client.send_message.call_args.args[0]

    assert message.is_multipart()
    assert message.get_content_type() == (
        "multipart/alternative"
    )

    assert message.get_body(
        preferencelist=("plain",)
    ).get_content().strip() == "Plain text version"

    assert message.get_body(
        preferencelist=("html",)
    ).get_content().strip() == "<p>HTML version</p>"


@pytest.mark.parametrize(
    "body",
    [
        "Account deletion notification",
        "\u0d05\u0d15\u0d4d\u0d15\u0d57\u0d23\u0d4d\u0d1f\u0d4d",
        "\u0c96\u0cbe\u0ca4\u0cc6",
        "\u0916\u093e\u0924\u093e",
        "\u0b95\u0ba3\u0b95\u0bcd\u0b95\u0bc1",
        "\u0c16\u0c3e\u0c24\u0c3e",
    ],
)
def test_unicode_message(smtp_connections, body):
    _, _, client, _ = smtp_connections

    service = EmailService(make_config())

    service.send_email(
        recipient="recipient@example.test",
        subject=body,
        body=body,
    )

    message = client.send_message.call_args.args[0]

    assert str(message["Subject"]) == body
    assert message.get_content().strip() == body
    assert message.get_content_charset() == "utf-8"


def test_connection_failure(smtp_connections):
    smtp, _, _, _ = smtp_connections

    smtp.side_effect = OSError(
        "sensitive internal server details"
    )

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError) as exc:
        send_test_email(service)

    assert "sensitive" not in str(exc.value)


def test_tls_failure(smtp_connections):
    _, _, client, _ = smtp_connections

    client.starttls.side_effect = (
        smtplib.SMTPNotSupportedError(
            "STARTTLS unavailable"
        )
    )

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError):
        send_test_email(service)

    client.login.assert_not_called()
    client.send_message.assert_not_called()


def test_authentication_failure(smtp_connections):
    _, _, client, _ = smtp_connections

    client.login.side_effect = (
        smtplib.SMTPAuthenticationError(
            535,
            b"fake-test-password",
        )
    )

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError) as exc:
        send_test_email(service)

    assert "fake-test-password" not in str(exc.value)

    client.send_message.assert_not_called()


def test_send_failure(smtp_connections):
    _, _, client, _ = smtp_connections

    client.send_message.side_effect = (
        smtplib.SMTPDataError(
            451,
            b"Temporary server error",
        )
    )

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError):
        send_test_email(service)


def test_recipient_refused(smtp_connections):
    _, _, client, _ = smtp_connections

    client.send_message.return_value = {
        "recipient@example.test": (
            550,
            b"Recipient rejected",
        )
    }

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError):
        send_test_email(service)


def test_certificate_failure(smtp_connections):
    _, _, client, _ = smtp_connections

    client.starttls.side_effect = (
        ssl.SSLCertVerificationError(
            "Certificate verification failed"
        )
    )

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError):
        send_test_email(service)

    client.login.assert_not_called()
    client.send_message.assert_not_called()


def test_password_is_masked():
    config = make_config()

    assert "fake-test-password" not in repr(config)

    assert (
        config.SMTP_PASSWORD.get_secret_value()
        == "fake-test-password"
    )
