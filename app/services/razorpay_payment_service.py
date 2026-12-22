"""Authenticate evidence before entering any future settlement transaction."""

import json
from dataclasses import dataclass
from enum import Enum

import httpx

from app.core.config import settings
from app.schemas.payment_evidence import MalformedEvidence, PaymentData, check_identifier
from app.services.razorpay_service import RazorpayNotConfiguredError, verify_webhook_signature


class Failure(Enum):
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    AUTH = "authentication_failed"
    RATE_LIMIT = "rate_limited"
    NOT_FOUND = "not_found"
    REDIRECT = "redirect"
    REJECTED = "rejected"
    ID_MISMATCH = "payment_id_mismatch"


class ProviderError(RuntimeError):
    def __init__(self, reason: Failure):
        self.reason = reason
        super().__init__(reason.value)


_AUTHORITY = object()


@dataclass(frozen=True, slots=True, init=False)
class VerifiedPayment:
    """Module-private issuance guard against accidental use of client data."""

    data: PaymentData

    def __init__(self, data: PaymentData, *, authority: object):
        if authority is not _AUTHORITY or type(data) is not PaymentData:
            raise MalformedEvidence()
        object.__setattr__(self, "data", data)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MalformedEvidence()
        result[key] = value
    return result


def _invalid_constant(_):
    raise MalformedEvidence()


class UnsupportedEvent(MalformedEvidence):
    """Authenticated event outside wallet settlement."""


class IncompleteWebhook(MalformedEvidence):
    """Required evidence is missing. Do not acknowledge successful delivery."""


def _parse(raw: bytes, *, webhook: bool) -> PaymentData:
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
        source = "fetch"
        entity = body
        if webhook:
            source = body["event"]
            if type(source) is not str or not source:
                raise MalformedEvidence()
            if source not in ("payment.captured", "order.paid"):
                raise UnsupportedEvent()
            if body["entity"] != "event":
                raise MalformedEvidence()
            payload = body["payload"]
            entity = payload["payment"]["entity"]
        if entity["entity"] != "payment":
            raise MalformedEvidence()
        # created_at is not a capture timestamp.
        payment = PaymentData(
            provider="razorpay", source=source, payment_id=entity["id"],
            order_id=entity["order_id"], status=entity["status"], captured=entity["captured"],
            amount=entity["amount"], currency=entity["currency"],
            amount_refunded=entity["amount_refunded"], refund_status=entity.get("refund_status"),
        )
        if webhook:
            if payment.status != "captured":
                raise MalformedEvidence()
            if source == "order.paid" or "order" in payload:
                order = payload["order"]["entity"]
                if (order["entity"] != "order" or order["id"] != payment.order_id
                        or order["status"] != "paid" or order["currency"] != payment.currency
                        or type(order["amount"]) is not int or order["amount"] != payment.amount
                        or type(order["amount_paid"]) is not int or order["amount_paid"] != payment.amount
                        or type(order["amount_due"]) is not int or order["amount_due"] != 0):
                    raise MalformedEvidence()
        return payment
    except UnsupportedEvent:
        raise
    except KeyError:
        if webhook:
            raise IncompleteWebhook() from None
    except (ValueError, TypeError, RecursionError):
        pass
    raise MalformedEvidence()


def verify_webhook_payment(*, body: bytes, signature: str) -> VerifiedPayment:
    if (type(body) is not bytes or type(signature) is not str or not signature.isascii()
            or not settings.RAZORPAY_WEBHOOK_SECRET.strip()
            or not verify_webhook_signature(body=body, signature=signature)):
        raise ProviderError(Failure.AUTH)
    return VerifiedPayment(_parse(body, webhook=True), authority=_AUTHORITY)


def fetch_payment(payment_id: str) -> VerifiedPayment:
    check_identifier(payment_id, "pay")
    key, secret = settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET
    if not key.strip() or not secret.strip():
        raise RazorpayNotConfiguredError("Razorpay credentials are not configured")
    failure = None
    try:
        response = httpx.get(
            f"https://api.razorpay.com/v1/payments/{payment_id}",
            auth=(key, secret), timeout=settings.RAZORPAY_TIMEOUT_SECONDS,
            follow_redirects=False, trust_env=False,
        )
    except httpx.TimeoutException:
        failure = Failure.TIMEOUT
    except httpx.HTTPError:
        failure = Failure.UNAVAILABLE
    # Raise outside the handler so request credentials cannot escape via exception chains.
    if failure:
        raise ProviderError(failure)
    code = response.status_code
    if code != 200:
        if 300 <= code < 400:
            raise ProviderError(Failure.REDIRECT)
        if code >= 500:
            raise ProviderError(Failure.UNAVAILABLE)
        raise ProviderError({
            401: Failure.AUTH, 403: Failure.AUTH, 404: Failure.NOT_FOUND,
            408: Failure.TIMEOUT, 429: Failure.RATE_LIMIT,
        }.get(code, Failure.REJECTED))
    payment = _parse(response.content, webhook=False)
    if payment.payment_id != payment_id:
        raise ProviderError(Failure.ID_MISMATCH)
    return VerifiedPayment(payment, authority=_AUTHORITY)
