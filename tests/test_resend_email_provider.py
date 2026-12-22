"""Unit tests for Resend email delivery."""

from unittest.mock import patch

import pytest
import resend

from app.core.config import Settings
from app.services.email_service import (
    EmailService,
    EmailDisabledError,
    EmailConfigurationError,
    EmailValidationError,
    EmailDeliveryError,
)
from app.services.resend_email_provider import (
    ResendEmailProvider,
    SecureResendHTTPClient,
)


def make_config(**overrides):
    values = {
        "database_url": "postgresql://localhost/unit_test",
        "EMAIL_PROVIDER": "resend",
        "RESEND_ENABLED": True,
        "RESEND_API_KEY": "fake-resend-test-key",
        "RESEND_FROM_EMAIL": "notifications@example.test",
        "RESEND_FROM_NAME": "Emotalker",
        "RESEND_TIMEOUT_SECONDS": 10,
        "SMTP_ENABLED": False,
        "ACCOUNT_DELETION_EMAIL_ENABLED": False,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED": False,
    }

    values.update(overrides)

    return Settings(_env_file=None, **values)


@pytest.fixture(autouse=True)
def prevent_real_delivery():
    with (
        patch("resend.Emails.send") as send,
        patch("requests.sessions.Session.request") as http,
        patch("app.services.email_service.smtplib.SMTP") as smtp,
        patch("app.services.email_service.smtplib.SMTP_SSL") as smtp_ssl,
    ):
        send.return_value = {
            "id": "mock-resend-email-id"
        }

        http.side_effect = AssertionError(
            "Real HTTP requests are prohibited."
        )

        smtp.side_effect = AssertionError(
            "Real SMTP delivery is prohibited."
        )

        smtp_ssl.side_effect = AssertionError(
            "Real SMTP SSL delivery is prohibited."
        )

        yield send

        http.assert_not_called()
        smtp.assert_not_called()
        smtp_ssl.assert_not_called()


def send_email(service, **overrides):
    values = {
        "recipient": "recipient@example.test",
        "subject": "Account deletion",
        "body": "Your deletion request was received.",
    }

    values.update(overrides)

    service.send_email(**values)


def test_plain_text_delivery(prevent_real_delivery):
    service = EmailService(make_config())

    send_email(service)

    prevent_real_delivery.assert_called_once_with(
        {
            "from": "Emotalker <notifications@example.test>",
            "to": ["recipient@example.test"],
            "subject": "Account deletion",
            "text": "Your deletion request was received.",
        },
        options=None,
    )


def test_html_delivery(prevent_real_delivery):
    service = EmailService(make_config())

    send_email(
        service,
        html_body="<p>Account deletion</p>",
    )

    params = prevent_real_delivery.call_args.args[0]

    assert params["html"] == "<p>Account deletion</p>"
    assert params["text"] == (
        "Your deletion request was received."
    )


def test_idempotency_key_forwarding(prevent_real_delivery):
    service = EmailService(make_config())

    send_email(
        service,
        idempotency_key="account-deletion-event-123",
    )

    assert prevent_real_delivery.call_args.kwargs[
        "options"
    ] == {
        "idempotency_key": "account-deletion-event-123"
    }


@pytest.mark.parametrize(
    "key",
    [
        "",
        " ",
        "invalid key",
        "invalid\nkey",
        "invalid\rkey",
        "a" * 257,
        123,
    ],
)
def test_invalid_idempotency_key(
    prevent_real_delivery,
    key,
):
    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        send_email(service, idempotency_key=key)

    prevent_real_delivery.assert_not_called()


def test_disabled_resend(prevent_real_delivery):
    service = EmailService(
        make_config(RESEND_ENABLED=False)
    )

    with pytest.raises(EmailDisabledError):
        send_email(service)

    prevent_real_delivery.assert_not_called()


def test_no_smtp_fallback(prevent_real_delivery):
    service = EmailService(
        make_config(
            RESEND_ENABLED=False,
            SMTP_ENABLED=True,
        )
    )

    with pytest.raises(EmailDisabledError):
        send_email(service)

    prevent_real_delivery.assert_not_called()


def test_provider_not_selected(prevent_real_delivery):
    provider = ResendEmailProvider(
        make_config(EMAIL_PROVIDER="smtp")
    )

    with pytest.raises(EmailDisabledError):
        provider.validate_configuration()

    prevent_real_delivery.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"RESEND_API_KEY": ""},
        {"RESEND_API_KEY": "   "},
        {"RESEND_FROM_EMAIL": ""},
        {"RESEND_FROM_EMAIL": "   "},
        {"RESEND_FROM_EMAIL": "invalid-address"},
        {"RESEND_FROM_EMAIL": "user@"},
        {"RESEND_FROM_EMAIL": "@example.test"},
        {"RESEND_FROM_NAME": "Invalid\nSender"},
    ],
)
def test_invalid_configuration(
    prevent_real_delivery,
    overrides,
):
    service = EmailService(make_config(**overrides))

    with pytest.raises(EmailConfigurationError):
        send_email(service)

    prevent_real_delivery.assert_not_called()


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
    prevent_real_delivery,
    recipient,
):
    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        send_email(service, recipient=recipient)

    prevent_real_delivery.assert_not_called()


@pytest.mark.parametrize(
    "subject",
    [
        "",
        "   ",
        None,
        "Invalid\nSubject",
        "Invalid\rSubject",
    ],
)
def test_invalid_subject(
    prevent_real_delivery,
    subject,
):
    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        send_email(service, subject=subject)

    prevent_real_delivery.assert_not_called()


@pytest.mark.parametrize("body", ["", "   ", None])
def test_invalid_body(prevent_real_delivery, body):
    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        send_email(service, body=body)

    prevent_real_delivery.assert_not_called()


@pytest.mark.parametrize("html_body", ["", "   ", 123])
def test_invalid_html(
    prevent_real_delivery,
    html_body,
):
    service = EmailService(make_config())

    with pytest.raises(EmailValidationError):
        send_email(service, html_body=html_body)

    prevent_real_delivery.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        "Account deletion",
        "\u0d05\u0d15\u0d4d\u0d15\u0d57\u0d23\u0d4d\u0d1f\u0d4d",
        "\u0c96\u0cbe\u0ca4\u0cc6",
        "\u0916\u093e\u0924\u093e",
        "\u0b95\u0ba3\u0b95\u0bcd\u0b95\u0bc1",
        "\u0c16\u0c3e\u0c24\u0c3e",
    ],
)
def test_unicode_delivery(
    prevent_real_delivery,
    body,
):
    service = EmailService(make_config())

    send_email(
        service,
        subject=body,
        body=body,
    )

    params = prevent_real_delivery.call_args.args[0]

    assert params["subject"] == body
    assert params["text"] == body


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {},
        {"id": None},
        {"id": ""},
        {"id": "   "},
        {"id": 123},
    ],
)
def test_invalid_provider_response(
    prevent_real_delivery,
    response,
):
    prevent_real_delivery.return_value = response

    service = EmailService(make_config())

    with pytest.raises(EmailDeliveryError):
        send_email(service)


def test_provider_returns_email_id(
    prevent_real_delivery,
):
    provider = ResendEmailProvider(make_config())

    email_id = provider.send(
        sender="Emotalker <notifications@example.test>",
        recipient="recipient@example.test",
        subject="Test",
        body="Test body",
    )

    assert email_id == "mock-resend-email-id"


def test_provider_maps_cid_logo_to_supported_inline_attachment(
    prevent_real_delivery,
):
    provider = ResendEmailProvider(make_config())
    logo = b"synthetic-logo"

    provider.send(
        sender="Emotalker <notifications@example.test>",
        recipient="recipient@example.test",
        subject="Invoice",
        body="Invoice body",
        html_body='<img src="cid:wallet-logo-v1@emotalker">',
        inline_logo=logo,
        inline_logo_cid="wallet-logo-v1@emotalker",
    )

    params = prevent_real_delivery.call_args.args[0]
    inline = params["attachments"][0]
    assert inline["content_id"] == "wallet-logo-v1@emotalker"
    assert inline["content_type"] == "image/png"
    assert inline["content"]


def test_sdk_configuration_restored(
    prevent_real_delivery,
):
    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    def inspect_send(params, options=None):
        assert resend.api_key == "fake-resend-test-key"
        assert resend.api_url == "https://api.resend.com"

        assert (
            resend.default_http_client
            is not original_client
        )

        return {"id": "mock-email-id"}

    prevent_real_delivery.side_effect = inspect_send

    with patch(
        "app.services.resend_email_provider.SecureResendHTTPClient",
        wraps=SecureResendHTTPClient,
    ) as client_factory:
        send_email(EmailService(make_config()))

        client_factory.assert_called_once_with(
            timeout=10
        )

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client


def test_sdk_configuration_restored_on_failure(
    prevent_real_delivery,
):
    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    prevent_real_delivery.side_effect = RuntimeError(
        "Synthetic SDK failure"
    )

    with pytest.raises(EmailDeliveryError) as exc:
        send_email(EmailService(make_config()))

    assert "Synthetic SDK failure" not in str(exc.value)
    assert exc.value.__suppress_context__ is True

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client


def test_api_key_masked():
    config = make_config()

    assert "fake-resend-test-key" not in repr(config)
    assert (
        "fake-resend-test-key"
        not in config.model_dump_json()
    )


# Isolate provider cooldown from configured Redis.

@pytest.fixture(autouse=True)
def isolated_provider_cooldown(monkeypatch):
    from unittest.mock import Mock
    from app.services import resend_email_provider as provider

    blocked_redis = Mock(
        side_effect=AssertionError(
            "Real Redis connections are forbidden."
        )
    )

    monkeypatch.setattr(
        "app.services.email_provider_cooldown.Redis.from_url",
        blocked_redis,
    )

    cooldown = Mock(
        spec=provider.EmailProviderCooldown
    )

    cooldown.remaining_seconds.return_value = 0
    cooldown.extend.side_effect = lambda seconds: (
        None
        if seconds > provider.MAX_COOLDOWN_SECONDS
        else seconds
    )

    factory = Mock(return_value=cooldown)

    monkeypatch.setattr(
        provider,
        "EmailProviderCooldown",
        factory,
    )

    yield cooldown

    blocked_redis.assert_not_called()
