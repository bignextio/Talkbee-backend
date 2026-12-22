"""Resend API email delivery provider."""

from collections.abc import Mapping
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from threading import Lock

import requests
import resend
from resend.exceptions import (
    InvalidApiKeyError,
    MissingApiKeyError,
    ResendError,
    ValidationError,
    MissingRequiredFieldsError,
)

from app.core.config import Settings
from app.services.email_provider_cooldown import (
    EmailProviderCooldown,
    EmailCooldownUnavailableError,
    MAX_COOLDOWN_SECONDS,
)
from app.services.email_service import (
    EmailDisabledError,
    EmailConfigurationError,
    EmailValidationError,
    EmailDeliveryError,
    EmailPermanentDeliveryError,
    EmailProviderCooldownError,
    EmailRateLimitError,
    EmailQuotaExceededError,
    EmailAttachment,
)


_RESEND_LOCK = Lock()

# Accessed only while holding _RESEND_LOCK.
_PENDING_COOLDOWN_SECONDS = 0
_RESEND_API_URL = "https://api.resend.com"


def _parse_retry_after(
    headers: Mapping | None,
    *,
    now: datetime | None = None,
) -> int | None:
    """Parse a bounded Retry-After delay in seconds."""

    if not isinstance(headers, Mapping):
        return None

    value = None

    for key, candidate in headers.items():
        if (
            isinstance(key, str)
            and key.lower() == "retry-after"
        ):
            value = candidate
            break

    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    if len(value) > 128:
        if value.isascii() and value.isdigit():
            # Represent excessive valid delays as an operator hold.
            significant = value.lstrip("0")

            if len(significant) > 10:
                return MAX_COOLDOWN_SECONDS + 1

            return int(significant or "0")

        return None

    if value.isascii() and value.isdigit():
        delay = int(value)

    else:
        try:
            retry_at = parsedate_to_datetime(value)

            if retry_at.tzinfo is None:
                return None

            current = (
                now if now is not None
                else datetime.now(timezone.utc)
            )

            if current.tzinfo is None:
                return None

            delay = max(
                0,
                ceil(
                    (retry_at - current).total_seconds()
                ),
            )

        except (
            ValueError,
            TypeError,
            OverflowError,
        ):
            return None

    # Preserve valid provider delays instead of retrying early.
    return delay


def _check_provider_cooldown(
    cooldown: EmailProviderCooldown,
) -> None:
    """Prevent sending while the shared provider restriction is active."""

    global _PENDING_COOLDOWN_SECONDS

    try:
        if _PENDING_COOLDOWN_SECONDS:
            cooldown.extend(_PENDING_COOLDOWN_SECONDS)
            _PENDING_COOLDOWN_SECONDS = 0

        remaining = cooldown.remaining_seconds()
    except EmailCooldownUnavailableError:
        raise EmailProviderCooldownError(
            "Email cooldown storage unavailable.",
            retry_after_seconds=300,
        ) from None

    if remaining is None:
        raise EmailProviderCooldownError(
            "Email provider is on operator hold.",
            retry_after_seconds=300,
        )

    if remaining > 0:
        raise EmailProviderCooldownError(
            "Email provider cooldown active.",
            retry_after_seconds=remaining,
        )


def _record_provider_cooldown(
    cooldown: EmailProviderCooldown,
    seconds: int,
) -> None:
    """Persist a provider restriction before further sending."""

    global _PENDING_COOLDOWN_SECONDS

    _PENDING_COOLDOWN_SECONDS = max(
        _PENDING_COOLDOWN_SECONDS,
        seconds,
    )

    try:
        remaining = cooldown.extend(
            _PENDING_COOLDOWN_SECONDS
        )

        _PENDING_COOLDOWN_SECONDS = 0

    except EmailCooldownUnavailableError:
        raise EmailProviderCooldownError(
            "Unable to persist email provider cooldown.",
            retry_after_seconds=300,
        ) from None

    if remaining is None:
        raise EmailProviderCooldownError(
            "Email provider is on operator hold.",
            retry_after_seconds=300,
        )


class ResendTransportError(RuntimeError):
    """The request did not complete. ``cause`` is the requests exception name."""

    def __init__(self, message: str, cause: str, text: str = ""):
        super().__init__(message)
        self.cause = cause
        # For operators running scripts.invoice_email_test; never stored.
        self.text = text[:300]


class SecureResendHTTPClient(resend.RequestsClient):
    """Restricted HTTP transport for Resend email delivery."""

    def __init__(self, timeout: float):
        super().__init__(timeout=timeout)
        self.timeout = timeout

    def request(
        self,
        method,
        url,
        headers,
        json=None,
        files=None,
        data=None,
    ):
        if (
            method.upper() != "POST"
            or url != f"{_RESEND_API_URL}/emails"
        ):
            raise RuntimeError(
                "Unexpected Resend API endpoint."
            )

        try:
            with requests.Session() as session:
                session.trust_env = False

                response = session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json if data is None else None,
                    files=files,
                    data=data,
                    timeout=self.timeout,
                    allow_redirects=False,
                    verify=True,
                )

                if 300 <= response.status_code < 400:
                    raise RuntimeError(
                        "Resend API redirects are prohibited."
                    )

                return (
                    response.content,
                    response.status_code,
                    response.headers,
                )

        except requests.RequestException as exc:
            raise ResendTransportError(
                "Resend HTTP request failed.", type(exc).__name__, str(exc),
            ) from None


class ResendEmailProvider:
    """Deliver validated email messages through Resend."""

    def __init__(self, config: Settings):
        self.config = config

    def validate_configuration(self) -> None:
        """Validate provider configuration before delivery."""

        config = self.config

        if config.EMAIL_PROVIDER != "resend":
            raise EmailDisabledError(
                "Resend is not the selected email provider."
            )

        if not config.RESEND_ENABLED:
            raise EmailDisabledError(
                "Resend email delivery is disabled."
            )

        if not config.RESEND_API_KEY.get_secret_value().strip():
            raise EmailConfigurationError(
                "Resend API key is required."
            )

        if not config.RESEND_FROM_EMAIL.strip():
            raise EmailConfigurationError(
                "Resend sender email is required."
            )

    def send(
        self,
        *,
        sender: str,
        recipient: str,
        subject: str,
        body: str,
        html_body: str | None = None,
        idempotency_key: str | None = None,
        inline_logo: bytes | None = None,
        inline_logo_cid: str | None = None,
        attachments: tuple[EmailAttachment, ...] = (),
    ) -> str:
        """Submit a validated email and return its provider ID."""

        self.validate_configuration()

        if idempotency_key is not None:
            if (
                not isinstance(idempotency_key, str)
                or not idempotency_key.strip()
                or len(idempotency_key) > 256
                or any(
                    not 33 <= ord(char) <= 126
                    for char in idempotency_key
                )
            ):
                raise EmailValidationError(
                    "Invalid email idempotency key."
                )

        params: resend.Emails.SendParams = {
            "from": sender,
            "to": [recipient],
            "subject": subject,
            "text": body,
        }

        if html_body is not None:
            params["html"] = html_body

        if inline_logo is not None and inline_logo_cid:
            params.setdefault("attachments", []).append({
                "filename": "emotalker-logo.png",
                "content": base64.b64encode(inline_logo).decode("ascii"),
                "content_type": "image/png",
                "content_id": inline_logo_cid,
            })

        if attachments:
            params.setdefault("attachments", []).extend([{
                "filename": item.filename,
                "content": base64.b64encode(item.content).decode("ascii"),
                "content_type": item.mime_type,
            } for item in attachments])

        options: resend.Emails.SendOptions | None = None

        if idempotency_key is not None:
            options = {
                "idempotency_key": idempotency_key
            }

        config = self.config

        cooldown = EmailProviderCooldown(config)

        with _RESEND_LOCK:
            _check_provider_cooldown(cooldown)

            previous_api_key = resend.api_key
            previous_api_url = resend.api_url
            previous_http_client = resend.default_http_client

            try:
                resend.api_key = (
                    config.RESEND_API_KEY.get_secret_value()
                )

                resend.api_url = _RESEND_API_URL

                resend.default_http_client = (
                    SecureResendHTTPClient(
                        timeout=config.RESEND_TIMEOUT_SECONDS
                    )
                )

                response = resend.Emails.send(
                    params,
                    options=options,
                )

            except (
                InvalidApiKeyError,
                MissingApiKeyError,
            ):
                raise EmailConfigurationError(
                    "Resend authentication failed."
                ) from None

            except ResendError as exc:
                status_code = str(exc.code)
                error_type = exc.error_type

                if error_type == "HttpClientError":
                    # The SDK reports any transport failure as a 500 and keeps
                    # the original exception as the context.
                    transport = exc.__context__
                    cause = (transport.cause if isinstance(transport, ResendTransportError)
                             else type(transport).__name__ if transport else "unknown")
                    raise EmailDeliveryError(
                        "Resend HTTP request failed.", detail=f"resend_network_{cause}",
                    ) from None

                if status_code in ("401", "403"):
                    raise EmailConfigurationError(
                        "Resend authentication or permission failed."
                    ) from None

                if status_code == "429":
                    retry_after = _parse_retry_after(
                        exc.headers
                    )

                    fallback = (
                        3600
                        if error_type == "daily_quota_exceeded"
                        else 86400
                        if error_type == "monthly_quota_exceeded"
                        else 60
                    )

                    _record_provider_cooldown(
                        cooldown,
                        max(fallback, retry_after or 0),
                    )

                    if error_type == "daily_quota_exceeded":
                        raise EmailQuotaExceededError(
                            "Resend daily sending quota exceeded.",
                            quota_period="daily",
                            retry_after_seconds=retry_after,
                        ) from None

                    if error_type == "monthly_quota_exceeded":
                        raise EmailQuotaExceededError(
                            "Resend monthly sending quota exceeded.",
                            quota_period="monthly",
                            retry_after_seconds=retry_after,
                        ) from None

                    raise EmailRateLimitError(
                        "Resend rate limit exceeded.",
                        retry_after_seconds=retry_after,
                    ) from None

                if status_code in ("400", "422"):
                    if (
                        isinstance(
                            exc,
                            (
                                ValidationError,
                                MissingRequiredFieldsError,
                            ),
                        )
                        or error_type in (
                            "validation_error",
                            "missing_required_field",
                            "missing_required_fields",
                        )
                    ):
                        raise EmailPermanentDeliveryError(
                            "Resend rejected the email request."
                        ) from None

                if (
                    status_code == "409"
                    and error_type == "invalid_idempotent_request"
                ):
                    raise EmailPermanentDeliveryError(
                        "Resend idempotency conflict."
                    ) from None

                raise EmailDeliveryError(
                    "Resend email delivery failed.",
                    detail=f"resend_{status_code}_{error_type or 'error'}",
                ) from None

            except ResendTransportError as exc:
                raise EmailDeliveryError(
                    "Resend HTTP request failed.", detail=f"resend_network_{exc.cause}",
                ) from None

            except Exception as exc:
                raise EmailDeliveryError(
                    "Unexpected Resend delivery failure.",
                    detail=f"resend_unexpected_{type(exc).__name__}",
                ) from None

            finally:
                resend.api_key = previous_api_key
                resend.api_url = previous_api_url
                resend.default_http_client = previous_http_client

        if not isinstance(response, dict):
            raise EmailDeliveryError(
                "Invalid Resend response."
            )

        email_id = response.get("id")

        if not isinstance(email_id, str) or not email_id.strip():
            raise EmailDeliveryError(
                "Resend response is missing an email ID."
            )

        return email_id
