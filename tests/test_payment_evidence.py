"""Offline provider, webhook and purchase comparison tests."""

import hashlib
import hmac
import json
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timezone
from decimal import Decimal, localcontext

import httpx
import pytest

from app.core.config import settings
from app.schemas.payment_evidence import MalformedEvidence
from app.services.payment_reconciliation_service import (
    Outcome, PurchaseSnapshot, exact_minor_units, reconcile,
)
from app.services.razorpay_payment_service import (
    Failure, ProviderError, RazorpayNotConfiguredError, VerifiedPayment,
    fetch_payment, verify_webhook_payment,
)

PAY = dict(entity="payment", id="pay_A1", order_id="order_B2", status="captured",
           captured=True, amount=8000, currency="INR", amount_refunded=0, refund_status=None)
ORDER = dict(entity="order", id="order_B2", status="paid", amount=8000,
             amount_paid=8000, amount_due=0, currency="INR")
BUY = PurchaseSnapshot("razorpay", "order_B2", None, "pending", Decimal("80.00"), "INR")


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "secret")
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "hook")
    calls = []

    def respond(result):
        def get(url, **kwargs):
            calls.append(url)
            assert url == "https://api.razorpay.com/v1/payments/pay_A1"
            assert kwargs["auth"] == ("key", "secret")
            assert kwargs["follow_redirects"] is kwargs["trust_env"] is False
            assert 0 < kwargs["timeout"] <= 60
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(httpx, "get", get)
        return calls

    respond(httpx.Response(200, json=PAY))
    return respond


def compare(evidence, purchase=BUY):
    return reconcile(purchase, evidence, expected_payment_id="pay_A1")


@pytest.mark.parametrize("change,outcome", [
    ({}, Outcome.CAPTURED),
    (dict(status="authorized", captured=False), Outcome.NOT_CAPTURED),
    (dict(status="failed", captured=False), Outcome.FAILED),
    (dict(status="refunded", amount_refunded=8000, refund_status="full"), Outcome.REFUNDED),
    (dict(amount_refunded=1, refund_status="partial"), Outcome.PARTIAL_REFUND_REVIEW),
    (dict(amount=7999), Outcome.AMOUNT_MISMATCH),
    (dict(amount=10000), Outcome.AMOUNT_MISMATCH),
    (dict(currency="USD"), Outcome.CURRENCY_MISMATCH),
])
def test_purchase(provider, change, outcome):
    provider(httpx.Response(200, json=PAY | change))
    assert compare(fetch_payment("pay_A1")) is outcome


def test_offer_snapshot():
    from types import SimpleNamespace

    purchase = SimpleNamespace(**asdict(BUY), original_amount=Decimal("100"),
                               package=SimpleNamespace(price=Decimal("100")))
    purchase.package.price = Decimal("120")
    snapshot = PurchaseSnapshot.from_purchase(purchase)
    assert compare(fetch_payment("pay_A1"), snapshot) is Outcome.CAPTURED


@pytest.mark.parametrize("change,outcome", [
    (dict(payment_provider="other"), Outcome.UNSUPPORTED_PROVIDER),
    (dict(provider_order_id="order_C"), Outcome.ORDER_MISMATCH),
    (dict(provider_payment_id="pay_C"), Outcome.IDENTITY_CONFLICT),
    (dict(payment_status="paid", provider_payment_id="pay_C"), Outcome.IDENTITY_CONFLICT),
    (dict(payment_status="paid", provider_payment_id="pay_A1"), Outcome.ALREADY_SETTLED),
    (dict(payment_status="paid"), Outcome.LEGACY_REVIEW),
    (dict(payment_status="failed"), Outcome.INELIGIBLE_PURCHASE),
])
def test_identity(change, outcome):
    assert compare(fetch_payment("pay_A1"), replace(BUY, **change)) is outcome


def test_trust_and_timestamp():
    proof = fetch_payment("pay_A1")
    with pytest.raises(FrozenInstanceError):
        proof.data.amount = 2
    with pytest.raises(MalformedEvidence):
        compare(proof.data)
    with pytest.raises(MalformedEvidence):
        VerifiedPayment(proof.data, authority=object())
    with pytest.raises(MalformedEvidence):
        replace(proof.data, captured_at=datetime.now())
    assert replace(proof.data, captured_at=datetime.now(timezone.utc)).captured_at
    assert reconcile(BUY, proof, expected_payment_id="pay_Z") is Outcome.IDENTITY_CONFLICT


@pytest.mark.parametrize("value,units", [("0.01", 1), ("49.990", 4999), ("99999999.99", 9999999999)])
def test_exact(value, units):
    with localcontext() as context:
        context.prec = 2
        assert exact_minor_units(Decimal(value), "INR") == units


@pytest.mark.parametrize("value", [Decimal(x) for x in (
    "NaN", "Infinity", "-Infinity", "0", "-1", "1.001", "1.00000000000000000000000000001"
)] + [True, 1.0, "1"])
def test_invalid_price(value):
    with pytest.raises(ValueError):
        exact_minor_units(value, "INR")


def test_unknown_scale():
    with pytest.raises(ValueError):
        exact_minor_units(BUY.amount, "USD")


@pytest.mark.parametrize("field", PAY.keys() - {"refund_status"})
def test_missing(provider, field):
    provider(httpx.Response(200, json={k: v for k, v in PAY.items() if k != field}))
    with pytest.raises(MalformedEvidence):
        fetch_payment("pay_A1")


@pytest.mark.parametrize("change", [
    dict(captured=False), dict(captured=1), dict(status="failed"), dict(status="unknown"),
    dict(id="pay_a?"), dict(order_id="order_"), dict(order_id="order_" + "a"*59),
    dict(currency="inr"), dict(currency="INRR"), dict(amount=True), dict(amount=0),
    dict(amount=-1), dict(amount=8000.0), dict(amount_refunded=False),
    dict(amount_refunded=0.0), dict(amount_refunded=-1), dict(amount_refunded=8001),
    dict(refund_status="partial"), dict(amount_refunded=8000), dict(entity="order"),
])
def test_malformed(provider, change):
    provider(httpx.Response(200, json=PAY | change))
    with pytest.raises(MalformedEvidence):
        fetch_payment("pay_A1")


@pytest.mark.parametrize("payment_id", ["pay_", "pay_a/../", "pay_" + "a"*61, None])
def test_invalid_path(provider, payment_id):
    calls = provider(None)
    with pytest.raises(MalformedEvidence):
        fetch_payment(payment_id)
    assert not calls


def test_missing_config(monkeypatch, provider):
    calls = provider(None)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    with pytest.raises(RazorpayNotConfiguredError):
        fetch_payment("pay_A1")
    assert not calls


@pytest.mark.parametrize("result,reason", [
    (httpx.ReadTimeout("secret"), Failure.TIMEOUT),
    (httpx.ConnectError("secret"), Failure.UNAVAILABLE),
    (401, Failure.AUTH), (403, Failure.AUTH), (429, Failure.RATE_LIMIT),
    (404, Failure.NOT_FOUND), (500, Failure.UNAVAILABLE), (302, Failure.REDIRECT),
    (httpx.Response(200, json=PAY | dict(id="pay_C")), Failure.ID_MISMATCH),
])
def test_failure(provider, result, reason, caplog):
    if isinstance(result, int):
        result = httpx.Response(result, text="secret", headers={"location": "https://example.org"})
    calls = provider(result)
    with pytest.raises(ProviderError) as error:
        fetch_payment("pay_A1")
    assert error.value.reason is reason
    assert error.value.__context__ is None
    assert "secret" not in str(error.value) + caplog.text
    assert len(calls) == 1


@pytest.mark.parametrize("raw", [b"secret", b"[]", b'{"id":1,"id":2}', b'{"a":NaN}'])
def test_invalid_response(provider, raw):
    provider(httpx.Response(200, content=raw))
    with pytest.raises(MalformedEvidence) as error:
        fetch_payment("pay_A1")
    assert error.value.__context__ is None


def webhook(event="payment.captured", payment=PAY, order=None, tamper=False):
    payload = {}
    if payment is not None:
        payload["payment"] = {"entity": payment}
    if order is not None:
        payload["order"] = {"entity": order}
    body = json.dumps(dict(entity="event", event=event, payload=payload)).encode()
    signature = hmac.new(b"hook", body, hashlib.sha256).hexdigest()
    return verify_webhook_payment(body=body + (b" " if tamper else b""), signature=signature)


def test_webhooks():
    assert compare(webhook()) is Outcome.CAPTURED
    assert webhook("order.paid", order=ORDER).data.source == "order.paid"
    with pytest.raises(ProviderError) as error:
        webhook(tamper=True)
    assert error.value.reason is Failure.AUTH


@pytest.mark.parametrize("kwargs", [
    dict(payment=None), dict(event="order.paid"), dict(event="payment.failed"),
    dict(payment=PAY | dict(status="authorized", captured=False)),
    dict(payment={k: v for k, v in PAY.items() if k != "captured"}),
    dict(order=ORDER | dict(id="order_X")), dict(order=ORDER | dict(amount=8001)),
    dict(order=ORDER | dict(currency="USD")), dict(order=ORDER | dict(amount_due=False)),
    dict(event="order.paid", order=ORDER | dict(amount_paid=1)),
])
def test_invalid_webhooks(kwargs):
    with pytest.raises(MalformedEvidence):
        webhook(**kwargs)
