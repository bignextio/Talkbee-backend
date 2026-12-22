"""Secure SMTP and Resend email delivery service."""

import re
import smtplib
import ssl
import base64
from dataclasses import dataclass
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
    """Email provider could not accept the email.

    ``detail`` is a short safe code naming the provider's answer, for example
    ``resend_422_invalid_attachment``. It never contains message text.
    """

    def __init__(self, *args, detail: str | None = None):
        super().__init__(*args)
        self.detail = safe_detail(detail)


def safe_detail(text: str | None) -> str | None:
    """Lower-case [a-z0-9_-] only, at most 64 characters, or None."""
    if not text:
        return None
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", str(text).lower()).strip("_")[:64]
    return cleaned or None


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


@dataclass(frozen=True, slots=True)
class EmailAttachment:
    """Verified in-memory attachment; filesystem paths are never accepted."""
    filename: str
    content: bytes
    mime_type: str = "application/pdf"

    def __post_init__(self):
        if (not isinstance(self.filename, str) or not self.filename
                or len(self.filename) > 255 or any(c in self.filename for c in "\\/\r\n\x00")):
            raise EmailValidationError("Invalid attachment filename")
        if type(self.content) is not bytes or not self.content or len(self.content) > 5 * 1024 * 1024:
            raise EmailValidationError("Invalid attachment content")
        if not isinstance(self.mime_type, str) or self.mime_type != "application/pdf":
            raise EmailValidationError("Invalid attachment MIME type")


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

        if config.SMTP_USE_TLS == config.SMTP_USE_SSL and not (
            not config.SMTP_USE_TLS
            and getattr(config, "WALLET_INVOICE_LOCAL_SMTP_INSECURE_ENABLED", False)
            and config.SMTP_HOST in {"127.0.0.1", "localhost", "host.docker.internal"}
        ):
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
        inline_logo: bytes | None = None,
        inline_logo_cid: str | None = None,
        attachments: tuple[EmailAttachment, ...] = (),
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
            if inline_logo is not None and inline_logo_cid:
                message.get_payload()[-1].add_related(
                    inline_logo,
                    maintype="image",
                    subtype="png",
                    cid=f"<{inline_logo_cid}>",
                    disposition="inline",
                )

        for attachment in attachments:
            if not isinstance(attachment, EmailAttachment):
                raise EmailValidationError("Invalid email attachment")
            message.add_attachment(attachment.content, maintype="application",
                                   subtype="pdf", filename=attachment.filename)

        return message

    def send_email(
        self,
        recipient: str,
        subject: str,
        body: str,
        *,
        html_body: str | None = None,
        inline_logo: bytes | None = None,
        inline_logo_cid: str | None = None,
        idempotency_key: str | None = None,
        attachments: tuple[EmailAttachment, ...] = (),
    ) -> str | None:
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
                inline_logo=inline_logo,
                inline_logo_cid=inline_logo_cid,
                attachments=attachments,
            )

            return provider.send(
                sender=str(message["From"]),
                recipient=message["To"].addresses[0].addr_spec,
                subject=str(message["Subject"]),
                body=body,
                html_body=html_body,
                idempotency_key=idempotency_key,
                inline_logo=inline_logo,
                inline_logo_cid=inline_logo_cid,
                attachments=attachments,
            )

        self._validate_configuration()

        message = self._build_message(
            recipient,
            subject,
            body,
            html_body=html_body,
            inline_logo=inline_logo,
            inline_logo_cid=inline_logo_cid,
            attachments=attachments,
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
