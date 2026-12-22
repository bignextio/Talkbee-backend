"""Exercise the settlement guard without any database or network connection."""

from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.coin_purchase import CoinPurchase
from app.services.purchase_revalidation import (
    PurchaseTerms, SettlementConflict, lock_and_revalidate,
)
from app.services.razorpay_payment_service import fetch_payment


@pytest.fixture
def case(monkeypatch):
    purchase = CoinPurchase(
        id=uuid4(), user_id=uuid4(), package_id=uuid4(), personalized_offer_id=uuid4(),
        coin_amount=100, bonus_coins=5, offer_bonus_coins=20, total_coins=125,
        amount=Decimal("80"), original_amount=Decimal("100"), currency="INR",
        payment_status="pending", payment_provider="razorpay",
        provider_order_id="order_Abc", provider_payment_id=None,
    )
    db = Mock(spec=Session)
    db.scalar.side_effect = [purchase, None]
    terms = PurchaseTerms.from_purchase(purchase)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "test")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "test")

    def get(*args, **kwargs):
        db.scalar.assert_not_called()
        return httpx.Response(200, json=dict(
            entity="payment", id="pay_Abc", order_id="order_Abc", status="captured",
            captured=True, amount=8000, amount_refunded=0, currency="INR",
        ))

    monkeypatch.setattr(httpx, "get", get)
    return db, purchase, terms, fetch_payment("pay_Abc")


@pytest.mark.parametrize("concurrent", [False, True])
def test_purchase_lock_and_refresh(case, concurrent):
    db, purchase, terms, proof = case
    if concurrent:
        purchase.payment_status = "paid"
        purchase.provider_payment_id = "pay_Abc"
    assert lock_and_revalidate(db, terms, proof, "pay_Abc") is purchase
    statement = db.scalar.call_args_list[0].args[0]
    assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
    assert statement.get_execution_options()["populate_existing"]
    db.commit.assert_not_called()


@pytest.mark.parametrize("changes", [
    dict(id=uuid4()), dict(user_id=uuid4()), dict(package_id=uuid4()),
    dict(personalized_offer_id=None), dict(coin_amount=101, total_coins=126),
    dict(offer_bonus_coins=25, total_coins=130), dict(bonus_coins=0, total_coins=120),
    dict(amount=Decimal("100")), dict(amount=Decimal("79")), dict(currency="USD"),
    dict(payment_provider="other"), dict(provider_order_id="order_Other"),
    dict(payment_status="failed"), dict(payment_status="refunded"),
    dict(payment_status="paid"), dict(payment_status="paid", provider_payment_id="pay_Other"),
])
def test_changed_purchase(case, changes):
    db, purchase, terms, proof = case
    for name, value in changes.items():
        setattr(purchase, name, value)
    with pytest.raises(SettlementConflict):
        lock_and_revalidate(db, terms, proof, "pay_Abc")
    db.flush.assert_not_called()


def test_payment_on_another_purchase(case):
    db, purchase, terms, proof = case
    db.scalar.side_effect = [purchase, uuid4()]
    with pytest.raises(SettlementConflict):
        lock_and_revalidate(db, terms, proof, "pay_Abc")
    assert purchase.payment_status == "pending"


def test_wrong_expected_payment_before_lock(case):
    db, _, terms, proof = case
    with pytest.raises(SettlementConflict):
        lock_and_revalidate(db, terms, proof, "pay_Other")
    db.scalar.assert_not_called()
