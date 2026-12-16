"""Outgoing email over SMTP (standard library only).

Sending is best effort and never raises: callers run it in a background
task after the response. When SMTP_HOST is empty nothing is sent and a
warning is logged, so local development works without a mail server.
"""

import logging
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from app.core.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    text: str
    html: str | None = None


def mask_email(email: str) -> str:
    """'tara@example.com' -> 't***@example.com', for logs."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


def _build(message: OutgoingEmail) -> EmailMessage:
    email = EmailMessage()
    email["From"] = settings.EMAIL_FROM
    email["To"] = message.to
    email["Subject"] = message.subject
    email["Date"] = formatdate(localtime=False)
    sender_domain = re.search(r"@([^>\s]+)", settings.EMAIL_FROM)
    email["Message-ID"] = make_msgid(domain=sender_domain.group(1) if sender_domain else None)
    email.set_content(message.text)
    if message.html:
        email.add_alternative(message.html, subtype="html")
    return email


def send_email(message: OutgoingEmail) -> bool:
    """Send one email; returns whether the SMTP server accepted it."""
    if not settings.SMTP_HOST.strip():
        logger.warning("Email not sent to %s: SMTP_HOST is not configured", mask_email(message.to))
        return False
    try:
        email = _build(message)
        timeout = settings.SMTP_TIMEOUT_SECONDS
        if settings.SMTP_USE_SSL:
            server = smtplib.SMTP_SSL(
                settings.SMTP_HOST, settings.SMTP_PORT, timeout=timeout, context=ssl.create_default_context(),
            )
        else:
            server = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=timeout)
        with server:
            if settings.SMTP_STARTTLS and not settings.SMTP_USE_SSL:
                server.starttls(context=ssl.create_default_context())
            if settings.SMTP_USERNAME:
                server.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            server.send_message(email)
        return True
    except (OSError, smtplib.SMTPException) as exc:
        logger.error("Email to %s failed: %s", mask_email(message.to), type(exc).__name__)
        return False
"""Secure SMTP and Resend email delivery service."""

import smtplib
import ssl
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage

from app.core.config import Settings, settings


def is_email_provider_enabled(
    config: Settings | None = None,
) -> bool:
    """Return whether the selected email provider is enabled."""
    config = config if config is not None else settings

    if config.EMAIL_PROVIDER == "smtp":
        return config.SMTP_ENABLED

    if config.EMAIL_PROVIDER == "resend":
        return config.RESEND_ENABLED

    return False


class EmailServiceError(Exception):
    """Base exception for email service failures."""


class EmailDisabledError(EmailServiceError):
    """Selected email provider is disabled."""


class EmailConfigurationError(EmailServiceError):
    """Email provider configuration is missing or invalid."""


class EmailValidationError(EmailServiceError):
    """Email message details are invalid."""


class EmailDeliveryError(EmailServiceError):
    """Email provider could not accept the email."""


class EmailProviderCooldownError(EmailDeliveryError):
    """Email delivery temporarily blocked by provider cooldown."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: int = 300,
    ):
        super().__init__(message)

        if (
            type(retry_after_seconds) is not int
            or retry_after_seconds <= 0
        ):
            raise ValueError("Invalid cooldown delay.")

        self.retry_after_seconds = retry_after_seconds


class EmailPermanentDeliveryError(EmailDeliveryError):
    """Email provider permanently rejected the request."""


class EmailRateLimitError(EmailDeliveryError):
    """Email provider temporarily rate-limited delivery."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: int | None = None,
    ):
        super().__init__(message)

        if retry_after_seconds is not None:
            if (
                type(retry_after_seconds) is not int
                or retry_after_seconds < 0
            ):
                raise ValueError(
                    "Invalid retry delay."
                )

        self.retry_after_seconds = retry_after_seconds


class EmailQuotaExceededError(EmailDeliveryError):
    """Email provider sending quota is exhausted."""

    def __init__(
        self,
        message: str,
        *,
        quota_period: str,
        retry_after_seconds: int | None = None,
    ):
        super().__init__(message)

        if quota_period not in ("daily", "monthly"):
            raise ValueError(
                "Invalid quota period."
            )

        if retry_after_seconds is not None:
            if (
                type(retry_after_seconds) is not int
                or retry_after_seconds < 0
            ):
                raise ValueError(
                    "Invalid retry delay."
                )

        self.quota_period = quota_period
        self.retry_after_seconds = retry_after_seconds


class EmailService:
    """Send email through the selected email provider."""

    def __init__(self, config: Settings | None = None):
        self.config = config if config is not None else settings

    def _validate_configuration(self) -> None:
        config = self.config

        if not config.SMTP_ENABLED:
            raise EmailDisabledError(
                "SMTP email delivery is disabled."
            )

        if not config.SMTP_HOST.strip():
            raise EmailConfigurationError(
                "SMTP host is required."
            )

        if not config.SMTP_FROM_EMAIL.strip():
            raise EmailConfigurationError(
                "SMTP sender email is required."
            )

        if config.SMTP_USE_TLS == config.SMTP_USE_SSL:
            raise EmailConfigurationError(
                "Enable exactly one SMTP encryption mode."
            )

        username = config.SMTP_USERNAME
        password = config.SMTP_PASSWORD.get_secret_value()

        if bool(username.strip()) != bool(password):
            raise EmailConfigurationError(
                "SMTP username and password must be configured together."
            )

        try:
            Address(
                display_name=config.SMTP_FROM_NAME,
                addr_spec=config.SMTP_FROM_EMAIL,
            )
        except (ValueError, TypeError, HeaderParseError, IndexError):
            raise EmailConfigurationError(
                "SMTP sender address is invalid."
            ) from None

    @staticmethod
    def _validate_recipient(recipient: str) -> Address:
        if not isinstance(recipient, str) or not recipient.strip():
            raise EmailValidationError(
                "Recipient email is required."
            )

        try:
            address = Address(addr_spec=recipient.strip())
        except (ValueError, TypeError, HeaderParseError, IndexError):
            raise EmailValidationError(
                "Recipient email is invalid."
            ) from None

        if not address.username or not address.domain:
            raise EmailValidationError(
                "Recipient email is invalid."
            )

        return address

    def _build_message(
        self,
        recipient: str,
        subject: str,
        body: str,
        *,
        html_body: str | None = None,
    ) -> EmailMessage:
        address = self._validate_recipient(recipient)

        if not isinstance(subject, str) or not subject.strip():
            raise EmailValidationError(
                "Email subject is required."
            )

        if "\r" in subject or "\n" in subject:
            raise EmailValidationError(
                "Email subject contains invalid characters."
            )

        if not isinstance(body, str) or not body.strip():
            raise EmailValidationError(
                "Email body is required."
            )

        if html_body is not None and (
            not isinstance(html_body, str)
            or not html_body.strip()
        ):
            raise EmailValidationError(
                "HTML email body is invalid."
            )

        message = EmailMessage()

        if self.config.EMAIL_PROVIDER == "resend":
            sender_name = self.config.RESEND_FROM_NAME
            sender_email = self.config.RESEND_FROM_EMAIL
        else:
            sender_name = self.config.SMTP_FROM_NAME
            sender_email = self.config.SMTP_FROM_EMAIL

        try:
            sender = Address(
                display_name=sender_name,
                addr_spec=sender_email,
            )

            if not sender.username or not sender.domain:
                raise ValueError("Invalid sender address.")

        except (ValueError, TypeError, HeaderParseError, IndexError):
            raise EmailConfigurationError(
                "Email sender address is invalid."
            ) from None

        message["From"] = sender

        message["To"] = address
        message["Subject"] = subject.strip()

        message.set_content(body, charset="utf-8")

        if html_body is not None:
            message.add_alternative(
                html_body,
                subtype="html",
                charset="utf-8",
            )

        return message

    def send_email(
        self,
        recipient: str,
        subject: str,
        body: str,
        *,
        html_body: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Send one email or raise a sanitized service exception."""

        if self.config.EMAIL_PROVIDER == "resend":
            from app.services.resend_email_provider import (
                ResendEmailProvider,
            )

            provider = ResendEmailProvider(self.config)
            provider.validate_configuration()

            message = self._build_message(
                recipient,
                subject,
                body,
                html_body=html_body,
            )

            provider.send(
                sender=str(message["From"]),
                recipient=message["To"].addresses[0].addr_spec,
                subject=str(message["Subject"]),
                body=body,
                html_body=html_body,
                idempotency_key=idempotency_key,
            )

            return

        self._validate_configuration()

        message = self._build_message(
            recipient,
            subject,
            body,
            html_body=html_body,
        )

        config = self.config
        context = ssl.create_default_context()

        try:
            if config.SMTP_USE_SSL:
                connection = smtplib.SMTP_SSL(
                    host=config.SMTP_HOST,
                    port=config.SMTP_PORT,
                    timeout=config.SMTP_TIMEOUT_SECONDS,
                    context=context,
                )
            else:
                connection = smtplib.SMTP(
                    host=config.SMTP_HOST,
                    port=config.SMTP_PORT,
                    timeout=config.SMTP_TIMEOUT_SECONDS,
                )

            with connection as smtp:
                smtp.ehlo()

                if config.SMTP_USE_TLS:
                    smtp.starttls(context=context)
                    smtp.ehlo()

                if config.SMTP_USERNAME.strip():
                    smtp.login(
                        config.SMTP_USERNAME,
                        config.SMTP_PASSWORD.get_secret_value(),
                    )

                refused = smtp.send_message(message)

                if refused:
                    raise EmailDeliveryError(
                        "SMTP server refused the recipient."
                    )

        except (smtplib.SMTPException, OSError) as exc:
            raise EmailDeliveryError(
                f"SMTP delivery failed ({type(exc).__name__})."
            ) from None
