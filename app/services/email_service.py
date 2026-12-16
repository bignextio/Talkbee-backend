"""Transactional email through Resend (https://resend.com).

Set RESEND_API_KEY in the environment. Without it, emails are logged and skipped.
The sender domain (emotalker.com) must be verified in Resend.
"""

import logging
import uuid

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"


def send_email(to: str, subject: str, text: str, html: str | None = None, *, category: str = "transactional") -> bool:
    """Send one email. Never raises; returns True when Resend accepted it."""

    if not settings.RESEND_API_KEY:
        logger.warning("RESEND_API_KEY is not set; email to %s not sent", mask_email(to))
        return False

    payload: dict = {
        "from": settings.MAIL_FROM,
        "to": [to],
        "reply_to": settings.MAIL_REPLY_TO,
        "subject": subject,
        "text": text,
        "tags": [{"name": "category", "value": category}],
    }
    if html:
        payload["html"] = html
    headers = {"Authorization": f"Bearer {settings.RESEND_API_KEY}", "Idempotency-Key": str(uuid.uuid4())}

    for attempt in range(3):
        try:
            response = httpx.post(settings.RESEND_API_URL, json=payload, headers=headers, timeout=10)
        except httpx.HTTPError as exc:
            if attempt == 2:
                logger.error("Resend request failed: %s", type(exc).__name__)
            continue
        if response.status_code < 300:
            logger.info("Resend accepted email id=%s", response.json().get("id"))
            return True
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            continue
        logger.error("Resend rejected email status=%s body=%s", response.status_code, response.text[:300])
        return False
    return False
