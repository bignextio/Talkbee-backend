"""JSONB round trips and ORM loading boundaries in disposable PostgreSQL."""

from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import defer

from app.core.config import settings
from app.models import OutboxEvent, WalletInvoice, WalletInvoiceDocument, WalletInvoiceSequence
from app.models.coin_purchase import CoinPurchase
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.wallet_invoice_finalization_service import finalize_wallet_invoice
from app.services.wallet_invoice_presentation_service import (
    InvalidInvoicePresentation, build_invoice_presentation as build,
)
from test_wallet_invoice_finalization import trusted
from test_wallet_invoice_finalization_postgres import intent, rows
from test_wallet_invoice_intent_postgres import db, engine  # noqa: F401


def issued(db, monkeypatch, offer=False, inter=False):
    with monkeypatch.context() as patch:
        patch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
        invoice = intent(db, offer)
        identity = invoice.id
        finalize_wallet_invoice(db, identity, trusted(invoice, inter=inter))
    db.expunge_all()
    return db.get(WalletInvoice, identity)


@contextmanager
def no_sql(db):
    connection = db.connection()
    def forbidden(*args):
        pytest.fail("presentation attempted SQL")
    sa.event.listen(connection, "before_cursor_execute", forbidden)
    try:
        yield
    finally:
        sa.event.remove(connection, "before_cursor_execute", forbidden)


@pytest.mark.parametrize("offer", [False, True])
@pytest.mark.parametrize("inter", [False, True])
def test_jsonb_and_refund(db, monkeypatch, offer, inter):
    invoice = issued(db, monkeypatch, offer, inter)
    identity = invoice.id
    before = build(invoice)
    assert before.total_amount_paid == Decimal("49.25")
    assert before.discount_amount == Decimal("50.75" if offer else "0")
    assert before.offer_bonus_coins == (20 if offer else 0)
    assert before.package_bonus_coins == 5
    assert [c.name for c in before.tax_components] == (["IGST"] if inter else ["CGST", "SGST"])
    purchase = db.get(CoinPurchase, invoice.purchase_id)
    purchase.payment_status = "refunded"
    db.execute(sa.text("UPDATE users SET name='Changed', email='changed@example.test' WHERE id=:id"),
               {"id": invoice.user_id})
    db.execute(sa.text("UPDATE coin_packages SET price=price+1 WHERE id=:id"),
               {"id": purchase.package_id})
    db.flush()
    db.expunge_all()
    invoice = db.get(WalletInvoice, identity)
    assert db.get(CoinPurchase, invoice.purchase_id).payment_status == "refunded"
    models = (WalletInvoice, WalletInvoiceDocument, WalletInvoiceSequence, OutboxEvent,
              Wallet, WalletTransaction)
    original = deepcopy([rows(db, model) for model in models])
    with no_sql(db):
        result = build(invoice)
        assert result == before and result.payment_status == "paid"
        assert not db.new and not db.dirty and not db.deleted
        db.expunge(invoice)
        assert build(invoice) == before
    assert original == [rows(db, model) for model in models]


@pytest.mark.parametrize("field", ["status", "seller_snapshot", "tax_components", "original_amount",
                                   "invoice_number", "paid_at", "total_amount"])
@pytest.mark.parametrize("mode", ["expired", "deferred"])
def test_missing_attributes_never_refresh(db, monkeypatch, field, mode):
    invoice = issued(db, monkeypatch)
    if mode == "expired":
        db.expire(invoice, [field])
    else:
        identity = invoice.id
        db.expunge(invoice)
        invoice = db.get(WalletInvoice, identity, options=[defer(getattr(WalletInvoice, field))])
    with no_sql(db), pytest.raises(InvalidInvoicePresentation, match="unavailable"):
        build(invoice)
