"""Minimal Razorpay Orders API client and signature checks.

Only the server ever sees ``RAZORPAY_KEY_SECRET``; the app receives the
public key id and the order id created here.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


class RazorpayNotConfiguredError(RuntimeError):
    """Raised when Razorpay credentials are missing from the environment."""


class RazorpayAPIError(RuntimeError):
    """Raised when Razorpay rejects a request or cannot be reached."""


@dataclass(frozen=True)
class RazorpayOrder:
    order_id: str
    amount_paise: int
    currency: str


def is_configured() -> bool:
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def to_minor_units(amount: Decimal) -> int:
    """Convert a rupee amount to paise without float rounding errors."""

    return int((Decimal(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def create_order(
    *,
    amount: Decimal,
    currency: str,
    receipt: str,
    notes: dict[str, str] | None = None,
) -> RazorpayOrder:
    """Create a Razorpay order for the server-side price of a package."""

    if not is_configured():
        raise RazorpayNotConfiguredError("Razorpay credentials are not configured")

    payload = {
        "amount": to_minor_units(amount),
        "currency": currency,
        # Razorpay limits receipts to 40 characters.
        "receipt": receipt[:40],
        "notes": notes or {},
    }
    try:
        response = httpx.post(
            f"{settings.RAZORPAY_API_BASE_URL.rstrip('/')}/orders",
            json=payload,
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
            timeout=settings.RAZORPAY_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        logger.warning("Razorpay order request failed (%s)", type(exc).__name__)
        raise RazorpayAPIError("Could not reach Razorpay") from exc

    if response.status_code >= 400:
        # Log Razorpay's error code/description, never credentials.
        try:
            error = response.json().get("error", {})
        except ValueError:
            error = {}
        logger.warning(
            "Razorpay order creation rejected (HTTP %s, %s: %s)",
            response.status_code,
            error.get("code"),
            error.get("description"),
        )
        raise RazorpayAPIError("Razorpay rejected the order")

    body = response.json()
    order_id = body.get("id")
    if not isinstance(order_id, str) or not order_id:
        raise RazorpayAPIError("Razorpay order response has no id")
    return RazorpayOrder(
        order_id=order_id,
        amount_paise=int(body.get("amount", payload["amount"])),
        currency=str(body.get("currency", currency)),
    )


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_payment_signature(
    *,
    order_id: str,
    payment_id: str,
    signature: str,
) -> bool:
    """Check the signature Razorpay Checkout returns after a payment."""

    if not settings.RAZORPAY_KEY_SECRET or not signature:
        return False
    expected = _hmac_hex(
        settings.RAZORPAY_KEY_SECRET,
        f"{order_id}|{payment_id}".encode(),
    )
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(*, body: bytes, signature: str) -> bool:
    """Check the ``X-Razorpay-Signature`` header of a webhook delivery."""

    if not settings.RAZORPAY_WEBHOOK_SECRET or not signature:
        return False
    expected = _hmac_hex(settings.RAZORPAY_WEBHOOK_SECRET, body)
    return hmac.compare_digest(expected, signature)
