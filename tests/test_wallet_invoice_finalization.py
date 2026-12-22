"""Offline issuance checks with synthetic policies and no operational caller."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import WalletInvoice
from app.services import wallet_invoice_finalization_service as service
from app.services.wallet_invoice_numbering_service import NumberingPolicy
from test_wallet_invoice_financial import terms


def trusted(invoice, *, inter=False, scope="example"):
    data = terms(inter=inter)
    return service.FinalizationInputs(
        purchase_id=invoice.purchase_id, user_id=invoice.user_id, policy=data["policy"],
        buyer=data["buyer"], place_of_supply=data["place_of_supply"],
        package_description="Synthetic package", numbering=NumberingPolicy(issuer_scope=scope, series="EMT"),
        registration=service.IssuerRegistration(scope, data["policy"]["seller"]["gstin"]),
        template_version="v1", issued_at=invoice.paid_at + timedelta(minutes=1),
    )


@pytest.fixture
def invoice():
    return WalletInvoice(id=uuid4(), purchase_id=uuid4(), user_id=uuid4(),
                         paid_at=datetime.now(timezone.utc), currency="INR", purchased_coins=50,
                         package_bonus_coins=1, offer_bonus_coins=0, total_credited_coins=51,
                         paid_amount=Decimal("499.00"), original_amount=None)


def test_disabled(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    db = Mock(spec=Session)
    result = service.finalize_wallet_invoice(db, uuid4())
    assert result.outcome == service.Outcome.DISABLED
    assert not db.mock_calls
    with pytest.raises(FrozenInstanceError):
        result.invoice_number = "test"


def test_transaction_required(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    with Session() as db:
        with pytest.raises(service.InvalidInvocation, match="transaction"):
            service.finalize_wallet_invoice(db, uuid4())
        assert not db.in_transaction()


@pytest.mark.parametrize("change", [
    dict(issued_at=None), dict(issued_at=datetime(2026, 1, 1)),
    dict(issued_at=datetime(2001, 1, 1, tzinfo=timezone.utc)),
])
def test_issue_time(invoice, change):
    with pytest.raises(service.InvalidInvocation):
        service._prepare(invoice, replace(trusted(invoice), **change))


@pytest.mark.parametrize("change", [
    dict(user_id=uuid4()), dict(purchase_id=uuid4()),
    dict(registration=service.IssuerRegistration("other", "27ABCDE1234F1Z5")),
    dict(registration=service.IssuerRegistration("example", "27ABCDE1234F1Z6")),
])
def test_binding(invoice, change):
    with pytest.raises(service.IntegrityConflict):
        service._prepare(invoice, replace(trusted(invoice), **change))


@pytest.mark.parametrize("inter", [False, True])
def test_data_projection(invoice, inter):
    data = trusted(invoice, inter=inter)
    fields = service._prepare(invoice, data)
    assert fields["total_tax"] == Decimal("76.12")
    assert fields["taxable_amount"] == Decimal("422.88")
    assert fields["line_items"][0]["paid_amount"] == "499.00"
    assert fields["tax_components"][0]["name"] == ("IGST" if inter else "CGST")
    assert "invoice_number" not in fields and "test@example.com" not in repr(data)
    assert "27ABCDE1234F1Z5" not in repr(data.registration)


def test_no_untrusted_amounts(invoice):
    with pytest.raises(TypeError):
        replace(trusted(invoice), paid_amount=Decimal("1"))


def test_replay_rejects_balanced_but_wrong_tax(invoice):
    fields = service._prepare(invoice, trusted(invoice))
    for key, value in fields.items():
        setattr(invoice, key, value)
    invoice.invoice_number = "EMT/26-27/0001"
    invoice.issued_at = datetime(2026, 6, 1, tzinfo=timezone.utc)
    invoice.paid_at = invoice.issued_at
    invoice.total_amount = invoice.paid_amount
    invoice.tax_components[0]["amount"] = "38.05"
    invoice.tax_components[1]["amount"] = "38.07"
    db = Mock()
    db.get.return_value = Mock(issuer_scope="example", series="EMT", period="2026-2027", last_value=1)
    doc = Mock(template_version="v1", status="ready")
    with pytest.raises(service.IntegrityConflict, match="issued_json_mismatch"):
        service._issued_result(db, invoice, doc, service.Outcome.ALREADY_ISSUED)
