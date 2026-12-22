"""Exercise exact snapshot validation before database coercion can round inputs."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.coin_purchase import CoinPurchase
from app.services.wallet_invoice_intent_service import (
    InvoiceIntentConflict, _snapshot, create_wallet_invoice_intent,
)


def test_disabled_does_not_touch_session_or_purchase(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    db = Mock(spec=Session)
    assert create_wallet_invoice_intent(db, object()) is None
    assert not db.mock_calls


def test_transaction_and_persistence_required(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    with Session() as db:
        with pytest.raises(InvoiceIntentConflict, match="transaction"):
            create_wallet_invoice_intent(db, CoinPurchase())
        assert not db.in_transaction()
        with db.begin():
            with pytest.raises(InvoiceIntentConflict, match="flushed"):
                create_wallet_invoice_intent(db, CoinPurchase(id=uuid4()))


@pytest.mark.parametrize("changes", [
    *(dict(payment_status=s) for s in ("pending", "failed", "refunded")),
    dict(payment_provider=None), dict(payment_provider="other"),
    *(dict(provider_payment_id=v) for v in (None, "", " ", "pay_", "order_X")),
    *(dict(provider_order_id=v) for v in (None, "", " ", "pay_X")),
    dict(paid_at=None), dict(paid_at="bad"), dict(paid_at=datetime(2026, 1, 1)),
    dict(currency="USD"), dict(currency="inr"),
    *(dict(amount=v) for v in (None, True, 1, 2.5, "2.50", Decimal("0"), Decimal("-1"),
                                Decimal("Infinity"), Decimal("NaN"), Decimal("0.001"),
                                Decimal("100000000.00"), Decimal("49.25000000000000000000001"))),
    dict(coin_amount=0, total_coins=0), dict(coin_amount=True, total_coins=1),
    dict(bonus_coins=-1, total_coins=99), dict(offer_bonus_coins=-1, total_coins=99),
    dict(total_coins=101), dict(total_coins=100.0),
    dict(offer_bonus_coins=1, total_coins=101), dict(original_amount=Decimal("80")),
    *(dict(personalized_offer_id=uuid4(), original_amount=v)
      for v in (None, Decimal("49.24"), Decimal("60.001"), Decimal("NaN"),
                Decimal("Infinity"), Decimal("-50"), 60.0)),
])
def test_invalid_snapshot(changes):
    fields = dict(id=uuid4(), user_id=uuid4(), payment_status="paid", payment_provider="razorpay",
                  provider_order_id="order_A1", provider_payment_id="pay_A1",
                  paid_at=datetime.now(timezone.utc), amount=Decimal("49.25"), currency="INR",
                  coin_amount=100, bonus_coins=0, offer_bonus_coins=0, total_coins=100)
    with pytest.raises(InvoiceIntentConflict):
        _snapshot(CoinPurchase(**(fields | changes)))
