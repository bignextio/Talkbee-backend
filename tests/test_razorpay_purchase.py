"""Razorpay coin purchase: order creation, signature checks and settlement.

Signature and HTTP-client tests run anywhere. API tests reuse the coin
package fixture and need CALLS_TEST_DATABASE_URL (they skip otherwise).
"""
import hashlib
import hmac
import json
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models import Wallet
from app.models.coin_purchase import CoinPurchase
from app.models.wallet_transaction import WalletTransaction
from app.services import razorpay_service
from tests.test_coin_packages import api, pg_engine  # noqa: F401
from tests.payment_fakes import mock_checkout, payment_for

SECRET = "rzp_test_secret"


def sign(message: str, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def razorpay_keys(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", SECRET)
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "whsec_test")


@pytest.fixture
def stub_orders(razorpay_keys, monkeypatch):
    """Fake the Razorpay Orders API for the API tests."""
    counter = iter(range(1, 10_000))
    payments = mock_checkout(monkeypatch)

    def create_order(*, amount, currency, receipt, notes=None):
        n = next(counter)
        order_id, payment_id = f"order_test{n}", f"pay_test{n}"
        paise = razorpay_service.to_minor_units(amount)
        payments[payment_id] = payment_for(order_id, payment_id, paise, currency)
        return razorpay_service.RazorpayOrder(order_id, paise, currency)

    monkeypatch.setattr(razorpay_service, "create_order", create_order)
    return payments


# --- service -----------------------------------------------------------------


@pytest.mark.parametrize(("amount", "paise"), [
    (Decimal("49"), 4900), (Decimal("99.50"), 9950), (Decimal("0.015"), 2), (Decimal("1499.99"), 149999),
])
def test_to_minor_units(amount, paise):
    assert razorpay_service.to_minor_units(amount) == paise


def test_payment_signature(razorpay_keys):
    good = sign("order_1|pay_1")
    assert razorpay_service.verify_payment_signature(order_id="order_1", payment_id="pay_1", signature=good)
    assert not razorpay_service.verify_payment_signature(order_id="order_1", payment_id="pay_2", signature=good)
    assert not razorpay_service.verify_payment_signature(order_id="order_1", payment_id="pay_1", signature="")


def test_payment_signature_rejected_without_secret(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    assert not razorpay_service.verify_payment_signature(
        order_id="order_1", payment_id="pay_1", signature=sign("order_1|pay_1", ""),
    )


def test_webhook_signature(razorpay_keys):
    body = b'{"event":"payment.captured"}'
    good = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
    assert razorpay_service.verify_webhook_signature(body=body, signature=good)
    assert not razorpay_service.verify_webhook_signature(body=body + b" ", signature=good)


def test_create_order_posts_server_price(razorpay_keys, monkeypatch):
    seen = {}

    def fake_post(url, *, json, auth, timeout):
        seen.update(url=url, json=json, auth=auth)
        return httpx.Response(200, json={"id": "order_abc", "amount": json["amount"], "currency": "INR"})

    monkeypatch.setattr(httpx, "post", fake_post)
    order = razorpay_service.create_order(amount=Decimal("99.50"), currency="INR", receipt="TB-" + "x" * 50)
    assert order == razorpay_service.RazorpayOrder("order_abc", 9950, "INR")
    assert seen["url"].endswith("/orders")
    assert seen["json"]["amount"] == 9950
    assert len(seen["json"]["receipt"]) == 40
    assert seen["auth"] == ("rzp_test_key", SECRET)


def test_create_order_surfaces_rejection(razorpay_keys, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(
        401, json={"error": {"code": "BAD_REQUEST_ERROR", "description": "Authentication failed"}},
    ))
    with pytest.raises(razorpay_service.RazorpayAPIError):
        razorpay_service.create_order(amount=Decimal("49"), currency="INR", receipt="TB-1")


def test_create_order_requires_configuration(monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    with pytest.raises(razorpay_service.RazorpayNotConfiguredError):
        razorpay_service.create_order(amount=Decimal("49"), currency="INR", receipt="TB-1")


# --- API (PostgreSQL) ----------------------------------------------------------


def _initiate(client, headers, package):
    response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(package.id)}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _verify(client, headers, data, *, payment_id="pay_test1", signature=None):
    order_id = data["razorpay_order_id"]
    return client.post("/api/v1/wallet/purchase/verify", headers=headers, json={
        "purchase_id": data["purchase_id"],
        "razorpay_order_id": order_id,
        "razorpay_payment_id": payment_id,
        "razorpay_signature": signature or sign(f"{order_id}|{payment_id}"),
    })


def test_initiate_returns_checkout_details(api, stub_orders):
    client, db, _, _, packages, headers = api
    data = _initiate(client, headers, packages[0])
    assert data["razorpay_key_id"] == "rzp_test_key"
    assert data["razorpay_order_id"].startswith("order_")
    assert data["amount"] == 4925
    assert data["currency"] == "INR"
    purchase = db.get(CoinPurchase, UUID(data["purchase_id"]))
    assert purchase.provider_order_id == data["razorpay_order_id"]
    assert purchase.payment_provider == "razorpay"


def test_initiate_unconfigured_is_503(api, stub_orders, monkeypatch):
    client, db, _, _, packages, headers = api
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "")
    response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(packages[0].id)}, headers=headers)
    assert response.status_code == 503
    assert db.scalars(select(CoinPurchase)).all() == []


def test_verify_credits_once(api, stub_orders):
    client, db, user, _, packages, headers = api
    data = _initiate(client, headers, packages[0])
    first = _verify(client, headers, data)
    second = _verify(client, headers, data)
    assert first.status_code == second.status_code == 200
    assert first.json()["data"]["payment_status"] == "paid"
    assert first.json()["data"]["coins_credited"] == 105
    assert second.json()["data"]["balance_coins"] == first.json()["data"]["balance_coins"]
    db.expire_all()
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user.id))
    ledger = db.scalars(select(WalletTransaction).where(WalletTransaction.user_id == user.id)).all()
    assert [row.transaction_type for row in ledger] == ["purchase"]
    assert wallet.balance_coins == ledger[0].balance_after == first.json()["data"]["balance_coins"]


def test_verify_rejects_bad_signature(api, stub_orders):
    client, db, user, _, packages, headers = api
    data = _initiate(client, headers, packages[0])
    response = _verify(client, headers, data, signature=sign("forged"))
    assert response.status_code == 400
    db.expire_all()
    assert db.get(CoinPurchase, UUID(data["purchase_id"])).payment_status == "pending"
    assert db.scalars(select(WalletTransaction).where(WalletTransaction.user_id == user.id)).all() == []


def test_verify_rejects_other_users_purchase(api, stub_orders):
    from app.core import security

    client, _, _, other, packages, headers = api
    data = _initiate(client, headers, packages[0])
    other_headers = {"Authorization": f"Bearer {security.create_access_token(other.id)}"}
    assert _verify(client, other_headers, data).status_code == 404


def test_verify_rejects_mismatched_order(api, stub_orders):
    client, _, _, _, packages, headers = api
    first = _initiate(client, headers, packages[0])
    second = _initiate(client, headers, packages[0])
    forged = {**first, "razorpay_order_id": second["razorpay_order_id"]}
    assert _verify(client, headers, forged).status_code == 400


def test_webhook_settles_and_is_idempotent_with_verify(api, stub_orders):
    client, db, user, _, packages, headers = api
    data = _initiate(client, headers, packages[0])
    body = json.dumps({"entity": "event", "event": "payment.captured",
                       "payload": {"payment": {"entity": stub_orders["pay_test1"]}}}).encode()
    signature = hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
    hook = client.post("/api/v1/wallet/purchase/razorpay-webhook", content=body,
                       headers={"X-Razorpay-Signature": signature, "Content-Type": "application/json"})
    assert hook.status_code == 200 and hook.json() == {"status": "ok"}
    assert _verify(client, headers, data).status_code == 200
    db.expire_all()
    ledger = db.scalars(select(WalletTransaction).where(WalletTransaction.user_id == user.id)).all()
    assert len(ledger) == 1


def test_webhook_rejects_bad_signature(api, stub_orders):
    client, *_ = api
    response = client.post("/api/v1/wallet/purchase/razorpay-webhook", content=b"{}",
                           headers={"X-Razorpay-Signature": "nope"})
    assert response.status_code == 400

