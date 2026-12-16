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
