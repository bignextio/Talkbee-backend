"""Security tests for Resend HTTP transport."""

import json
from unittest.mock import patch

import pytest
import requests
import resend

from app.core.config import Settings
from app.services.email_service import (
    EmailService,
    EmailConfigurationError,
    EmailDeliveryError,
    EmailPermanentDeliveryError,
    EmailRateLimitError,
    EmailQuotaExceededError,
)
from app.services.resend_email_provider import (
    SecureResendHTTPClient,
)


def make_config(**overrides):
    values = {
        "database_url": "postgresql://localhost/unit_test",
        "EMAIL_PROVIDER": "resend",
        "RESEND_ENABLED": True,
        "RESEND_API_KEY": "fake-transport-test-key",
        "RESEND_FROM_EMAIL": "notifications@example.test",
        "RESEND_FROM_NAME": "Emotalker",
        "RESEND_TIMEOUT_SECONDS": 10,
        "SMTP_ENABLED": False,
        "ACCOUNT_DELETION_EMAIL_ENABLED": False,
        "ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED": False,
    }

    values.update(overrides)

    return Settings(_env_file=None, **values)


def make_response(status, payload):
    response = requests.Response()

    response.status_code = status
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    response.url = "https://api.resend.com/emails"

    return response


@pytest.fixture(autouse=True)
def mock_http():
    with (
        patch(
            "requests.sessions.Session.request",
            autospec=True,
        ) as request,
        patch(
            "requests.sessions.Session.send"
        ) as network,
        patch(
            "app.services.email_service.smtplib.SMTP"
        ) as smtp,
        patch(
            "app.services.email_service.smtplib.SMTP_SSL"
        ) as smtp_ssl,
    ):
        request.return_value = make_response(
            200,
            {"id": "mock-email-id"},
        )

        network.side_effect = AssertionError(
            "Real network access is prohibited."
        )

        smtp.side_effect = AssertionError(
            "SMTP delivery is prohibited."
        )

        smtp_ssl.side_effect = AssertionError(
            "SMTP SSL delivery is prohibited."
        )

        yield request

        network.assert_not_called()
        smtp.assert_not_called()
        smtp_ssl.assert_not_called()


def send_email(config=None):
    service = EmailService(
        config if config is not None else make_config()
    )

    service.send_email(
        recipient="recipient@example.test",
        subject="Account deletion",
        body="Test notification",
        html_body="<p>Test notification</p>",
        idempotency_key="account-deletion-event-123",
    )


def test_actual_sdk_http_request(mock_http):
    send_email()

    mock_http.assert_called_once()

    args = mock_http.call_args.args
    kwargs = mock_http.call_args.kwargs

    session = args[0]

    assert session.trust_env is False
    assert kwargs["method"].upper() == "POST"
    assert kwargs["url"] == "https://api.resend.com/emails"
    assert kwargs["allow_redirects"] is False
    assert kwargs["verify"] is True
    assert kwargs["timeout"] == 10

    headers = {
        key.lower(): value
        for key, value in kwargs["headers"].items()
    }

    assert headers["authorization"] == (
        "Bearer fake-transport-test-key"
    )

    assert headers["idempotency-key"] == (
        "account-deletion-event-123"
    )

    assert kwargs["json"] == {
        "from": "Emotalker <notifications@example.test>",
        "to": ["recipient@example.test"],
        "subject": "Account deletion",
        "text": "Test notification",
        "html": "<p>Test notification</p>",
    }


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "https://api.resend.com/emails"),
        ("POST", "http://api.resend.com/emails"),
        ("POST", "https://example.test/emails"),
        ("POST", "https://api.resend.com/other"),
        ("POST", "https://api.resend.com/emails?test=1"),
        ("POST", "https://api.resend.com.example.test/emails"),
    ],
)
def test_unexpected_endpoint_rejected(
    mock_http,
    method,
    url,
):
    client = SecureResendHTTPClient(timeout=10)

    with pytest.raises(
        RuntimeError,
        match="Unexpected Resend API endpoint",
    ):
        client.request(
            method=method,
            url=url,
            headers={},
            json={},
        )

    mock_http.assert_not_called()


@pytest.mark.parametrize(
    "status",
    [301, 302, 303, 307, 308],
)
def test_redirect_rejected(mock_http, status):
    response = make_response(status, {})

    response.headers["Location"] = (
        "https://example.test/redirect"
    )

    mock_http.return_value = response

    with pytest.raises(EmailDeliveryError):
        send_email()

    mock_http.assert_called_once()


@pytest.mark.parametrize(
    "error_type",
    [
        requests.exceptions.Timeout,
        requests.exceptions.ConnectionError,
        requests.exceptions.SSLError,
        requests.exceptions.ProxyError,
    ],
)
def test_network_failure_sanitized(
    mock_http,
    error_type,
):
    mock_http.side_effect = error_type(
        "Sensitive internal network information"
    )

    with pytest.raises(EmailDeliveryError) as exc:
        send_email()

    assert "Sensitive" not in str(exc.value)
    assert "fake-transport-test-key" not in str(exc.value)
    assert exc.value.__suppress_context__ is True


@pytest.mark.parametrize(
    "exception_type,code,expected_error",
    [
        (
            resend.exceptions.InvalidApiKeyError,
            401,
            EmailConfigurationError,
        ),
        (
            resend.exceptions.MissingApiKeyError,
            401,
            EmailConfigurationError,
        ),
        (
            resend.exceptions.ValidationError,
            400,
            EmailPermanentDeliveryError,
        ),
        (
            resend.exceptions.MissingRequiredFieldsError,
            422,
            EmailPermanentDeliveryError,
        ),
        (
            resend.exceptions.RateLimitError,
            429,
            EmailRateLimitError,
        ),
    ],
)
def test_sdk_exception_mapping(
    mock_http,
    exception_type,
    code,
    expected_error,
):
    error = exception_type(
        message="Sensitive provider information",
        error_type="synthetic_error",
        code=code,
    )

    with patch(
        "resend.Emails.send",
        side_effect=error,
    ):
        with pytest.raises(expected_error) as exc:
            send_email()

    assert "Sensitive" not in str(exc.value)
    assert exc.value.__suppress_context__ is True

    mock_http.assert_not_called()


def test_sdk_globals_restored_after_http_failure(mock_http):
    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    mock_http.side_effect = requests.exceptions.Timeout(
        "Synthetic timeout"
    )

    with pytest.raises(EmailDeliveryError):
        send_email()

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client


def test_custom_timeout(mock_http):
    send_email(
        make_config(RESEND_TIMEOUT_SECONDS=15)
    )

    assert mock_http.call_args.kwargs["timeout"] == 15


def test_concurrent_credentials_are_isolated(mock_http):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from time import sleep

    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    request_count = 8
    barrier = Barrier(request_count)
    state_lock = Lock()

    active_requests = 0
    maximum_active_requests = 0
    captured_requests = []

    def inspect_request(session, **kwargs):
        nonlocal active_requests
        nonlocal maximum_active_requests

        with state_lock:
            active_requests += 1
            maximum_active_requests = max(
                maximum_active_requests,
                active_requests,
            )

        try:
            headers = {
                key.lower(): value
                for key, value in kwargs["headers"].items()
            }

            before_key = resend.api_key
            before_client = resend.default_http_client

            sleep(0.03)

            after_key = resend.api_key
            after_client = resend.default_http_client

            with state_lock:
                captured_requests.append({
                    "authorization": headers["authorization"],
                    "idempotency_key": headers["idempotency-key"],
                    "sender": kwargs["json"]["from"],
                    "recipient": kwargs["json"]["to"][0],
                    "timeout": kwargs["timeout"],
                    "before_key": before_key,
                    "after_key": after_key,
                    "same_client": before_client is after_client,
                })

            return make_response(
                200,
                {"id": "mock-concurrent-email-id"},
            )

        finally:
            with state_lock:
                active_requests -= 1

    mock_http.side_effect = inspect_request

    def deliver(index):
        config = make_config(
            RESEND_API_KEY=f"fake-concurrent-key-{index}",
            RESEND_FROM_EMAIL=(
                f"sender-{index}@example.test"
            ),
            RESEND_TIMEOUT_SECONDS=10 + index,
        )

        service = EmailService(config)

        barrier.wait(timeout=10)

        service.send_email(
            recipient=f"recipient-{index}@example.test",
            subject="Concurrent email test",
            body="Synthetic test notification",
            idempotency_key=f"concurrent-event-{index}",
        )

    with ThreadPoolExecutor(
        max_workers=request_count
    ) as executor:
        futures = [
            executor.submit(deliver, index)
            for index in range(request_count)
        ]

        for future in futures:
            future.result(timeout=20)

    assert mock_http.call_count == request_count
    assert len(captured_requests) == request_count
    assert maximum_active_requests == 1
    assert active_requests == 0

    records = {
        record["idempotency_key"]: record
        for record in captured_requests
    }

    for index in range(request_count):
        record = records[f"concurrent-event-{index}"]

        expected_key = f"fake-concurrent-key-{index}"

        assert record["authorization"] == (
            f"Bearer {expected_key}"
        )

        assert record["before_key"] == expected_key
        assert record["after_key"] == expected_key

        assert record["sender"] == (
            f"Emotalker <sender-{index}@example.test>"
        )

        assert record["recipient"] == (
            f"recipient-{index}@example.test"
        )

        assert record["timeout"] == 10 + index
        assert record["same_client"] is True

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client


def test_failed_request_does_not_contaminate_next_request(
    mock_http,
):
    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    mock_http.side_effect = [
        requests.exceptions.Timeout(
            "Synthetic first request failure"
        ),
        make_response(
            200,
            {"id": "mock-second-email-id"},
        ),
    ]

    first_config = make_config(
        RESEND_API_KEY="fake-first-key",
        RESEND_FROM_EMAIL="first@example.test",
    )

    second_config = make_config(
        RESEND_API_KEY="fake-second-key",
        RESEND_FROM_EMAIL="second@example.test",
    )

    with pytest.raises(EmailDeliveryError):
        send_email(first_config)

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client

    send_email(second_config)

    assert mock_http.call_count == 2

    first_call, second_call = mock_http.call_args_list

    first_headers = {
        key.lower(): value
        for key, value in first_call.kwargs["headers"].items()
    }

    second_headers = {
        key.lower(): value
        for key, value in second_call.kwargs["headers"].items()
    }

    assert first_headers["authorization"] == (
        "Bearer fake-first-key"
    )

    assert second_headers["authorization"] == (
        "Bearer fake-second-key"
    )

    assert second_call.kwargs["json"]["from"] == (
        "Emotalker <second@example.test>"
    )

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client

@pytest.mark.parametrize(
    "status,error_name,expected_error",
    [
        (400, "validation_error", EmailPermanentDeliveryError),
        (400, "unknown_error", EmailDeliveryError),
        (401, "missing_api_key", EmailConfigurationError),
        (401, "unknown_error", EmailConfigurationError),
        (401, "validation_error", EmailConfigurationError),
        (403, "invalid_api_key", EmailConfigurationError),
        (403, "validation_error", EmailConfigurationError),
        (403, "unknown_error", EmailConfigurationError),
        (422, "missing_required_field", EmailPermanentDeliveryError),
        (422, "missing_required_fields", EmailPermanentDeliveryError),
        (422, "validation_error", EmailPermanentDeliveryError),
        (429, "rate_limit_exceeded", EmailRateLimitError),
        (429, "daily_quota_exceeded", EmailQuotaExceededError),
        (429, "monthly_quota_exceeded", EmailQuotaExceededError),
        (500, "application_error", EmailDeliveryError),
        (503, "application_error", EmailDeliveryError),
    ],
)
def test_http_error_response_classification(
    mock_http,
    status,
    error_name,
    expected_error,
):
    original_key = resend.api_key
    original_url = resend.api_url
    original_client = resend.default_http_client

    mock_http.return_value = make_response(
        status,
        {
            "statusCode": status,
            "name": error_name,
            "message": "Sensitive provider information",
        },
    )

    with pytest.raises(expected_error) as exc:
        send_email()

    assert type(exc.value) is expected_error
    assert "Sensitive" not in str(exc.value)
    assert "fake-transport-test-key" not in str(exc.value)
    assert exc.value.__suppress_context__ is True

    mock_http.assert_called_once()

    assert resend.api_key == original_key
    assert resend.api_url == original_url
    assert resend.default_http_client is original_client


@pytest.mark.parametrize(
    "status,expected_error",
    [
        (401, EmailConfigurationError),
        (403, EmailConfigurationError),
        (429, EmailRateLimitError),
        (500, EmailDeliveryError),
        (503, EmailDeliveryError),
    ],
)
def test_non_json_error_response(
    mock_http,
    status,
    expected_error,
):
    response = requests.Response()
    response.status_code = status
    response._content = b"<html>Sensitive proxy response</html>"
    response.headers["Content-Type"] = "text/html"

    mock_http.return_value = response

    with pytest.raises(expected_error) as exc:
        send_email()

    assert type(exc.value) is expected_error
    assert "Sensitive" not in str(exc.value)
    assert exc.value.__suppress_context__ is True

    mock_http.assert_called_once()


@pytest.mark.parametrize(
    "status,expected_error",
    [
        (200, EmailDeliveryError),
        (401, EmailConfigurationError),
        (403, EmailConfigurationError),
        (500, EmailDeliveryError),
        (503, EmailDeliveryError),
    ],
)
def test_malformed_json_response(
    mock_http,
    status,
    expected_error,
):
    response = requests.Response()
    response.status_code = status
    response._content = b"invalid-json"
    response.headers["Content-Type"] = "application/json"

    mock_http.return_value = response

    with pytest.raises(expected_error) as exc:
        send_email()

    assert type(exc.value) is expected_error
    assert exc.value.__suppress_context__ is True

    mock_http.assert_called_once()


@pytest.mark.parametrize(
    "error_name,expected_error,expected_period",
    [
        (
            "rate_limit_exceeded",
            EmailRateLimitError,
            None,
        ),
        (
            "unknown_error",
            EmailRateLimitError,
            None,
        ),
        (
            "daily_quota_exceeded",
            EmailQuotaExceededError,
            "daily",
        ),
        (
            "monthly_quota_exceeded",
            EmailQuotaExceededError,
            "monthly",
        ),
    ],
)
@pytest.mark.parametrize(
    "retry_header,expected_delay",
    [
        ("60", 60),
        ("3600", 3600),
        ("0", 0),
        (None, None),
        ("invalid", None),
        ("-10", None),
        ("999999999", 999999999),
    ],
)
def test_resend_retry_metadata(
    mock_http,
    error_name,
    expected_error,
    expected_period,
    retry_header,
    expected_delay,
):
    response = make_response(
        429,
        {
            "statusCode": 429,
            "name": error_name,
            "message": "Sensitive provider information",
        },
    )

    if retry_header is not None:
        response.headers["Retry-After"] = retry_header

    mock_http.return_value = response

    with pytest.raises(expected_error) as caught:
        send_email()

    error = caught.value

    assert type(error) is expected_error

    assert (
        error.retry_after_seconds
        == expected_delay
    )

    if expected_period is not None:
        assert error.quota_period == expected_period

    assert "Sensitive provider information" not in str(error)
    assert "fake-transport-test-key" not in str(error)
    assert error.__suppress_context__ is True

    mock_http.assert_called_once()


@pytest.mark.parametrize(
    "error_name,expected_error",
    [
        (
            "invalid_idempotent_request",
            EmailPermanentDeliveryError,
        ),
        (
            "concurrent_idempotent_requests",
            EmailDeliveryError,
        ),
        (
            "unknown_error",
            EmailDeliveryError,
        ),
    ],
)
def test_resend_idempotency_conflict(
    mock_http,
    error_name,
    expected_error,
):
    mock_http.return_value = make_response(
        409,
        {
            "statusCode": 409,
            "name": error_name,
            "message": "Sensitive provider information",
        },
    )

    with pytest.raises(expected_error) as caught:
        send_email()

    error = caught.value

    assert type(error) is expected_error
    assert "Sensitive provider information" not in str(error)
    assert "fake-transport-test-key" not in str(error)
    assert error.__suppress_context__ is True

    mock_http.assert_called_once()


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


# Shared provider cooldown protection tests.

@pytest.fixture
def cooldown_provider(monkeypatch):
    from app.services import resend_email_provider as provider

    monkeypatch.setattr(
        provider,
        "_PENDING_COOLDOWN_SECONDS",
        0,
    )

    return provider


@pytest.mark.parametrize("remaining", [60, 3600, None])
def test_active_shared_cooldown(
    cooldown_provider,
    isolated_provider_cooldown,
    mock_http,
    remaining,
):
    provider = cooldown_provider
    cooldown = isolated_provider_cooldown

    cooldown.remaining_seconds.return_value = remaining

    with pytest.raises(provider.EmailProviderCooldownError):
        send_email()

    mock_http.assert_not_called()


def test_cooldown_read_failure(
    cooldown_provider,
    isolated_provider_cooldown,
    mock_http,
):
    provider = cooldown_provider
    cooldown = isolated_provider_cooldown

    cooldown.remaining_seconds.side_effect = (
        provider.EmailCooldownUnavailableError(
            "Redis unavailable"
        )
    )

    with pytest.raises(provider.EmailProviderCooldownError):
        send_email()

    mock_http.assert_not_called()


@pytest.mark.parametrize("seconds", [60, 3600, 86400])
def test_pending_cooldown_recovery(
    cooldown_provider,
    isolated_provider_cooldown,
    seconds,
):
    provider = cooldown_provider
    cooldown = isolated_provider_cooldown

    cooldown.extend.side_effect = (
        provider.EmailCooldownUnavailableError(
            "Redis unavailable"
        )
    )

    with provider._RESEND_LOCK:
        with pytest.raises(provider.EmailProviderCooldownError):
            provider._record_provider_cooldown(
                cooldown,
                seconds,
            )

        assert provider._PENDING_COOLDOWN_SECONDS == seconds

        # Redis remains unavailable.
        with pytest.raises(provider.EmailProviderCooldownError):
            provider._check_provider_cooldown(cooldown)

        assert provider._PENDING_COOLDOWN_SECONDS == seconds

        # Redis recovers and the restriction is restored.
        cooldown.extend.side_effect = None
        cooldown.extend.return_value = seconds
        cooldown.remaining_seconds.return_value = seconds

        with pytest.raises(provider.EmailProviderCooldownError):
            provider._check_provider_cooldown(cooldown)

        cooldown.extend.assert_called_with(seconds)

        assert provider._PENDING_COOLDOWN_SECONDS == 0


@pytest.mark.parametrize(
    "header,expected",
    [
        ("9" * 200, 3153600001),
        ("0" * 200 + "60", 60),
        ("999999999", 999999999),
        ("invalid", None),
    ],
)
def test_extended_retry_after_parser(
    cooldown_provider,
    header,
    expected,
):
    assert cooldown_provider._parse_retry_after(
        {"Retry-After": header}
    ) == expected
