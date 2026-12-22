"""Synthetic issued projections. No sessions, files for branding, or provider calls."""

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models import WalletInvoice
from app.services import wallet_invoice_finalization_service as finalization
from app.services.wallet_invoice_pdf_service import _render_html
from app.services.wallet_invoice_presentation_service import (
    InvalidInvoicePresentation, build_invoice_presentation as build,
)
from test_wallet_invoice_finalization import trusted


def issued(*, offer=True, inter=False, paid="499.00"):
    invoice = WalletInvoice(
        id=uuid4(), purchase_id=uuid4(), user_id=uuid4(), sequence_id=uuid4(),
        status="issued", invoice_number="EMT/26-27/0001", currency="INR",
        payment_provider="razorpay", payment_reference="pay_Synthetic123",
        paid_at=datetime(2026, 3, 31, 18, 29, tzinfo=timezone.utc),
        paid_amount=Decimal(paid), original_amount=Decimal("550.00") if offer else None,
        purchased_coins=500, package_bonus_coins=50, offer_bonus_coins=50 if offer else 0,
        total_credited_coins=600 if offer else 550,
    )
    fields = finalization._prepare(invoice, trusted(invoice, inter=inter))
    for key, value in fields.items():
        setattr(invoice, key, value)
    return invoice


@pytest.mark.parametrize("inter", [True, False])
@pytest.mark.parametrize("offer", [True, False])
def test_mapping(offer, inter):
    invoice = issued(offer=offer, inter=inter)
    result = build(invoice)
    assert result.invoice_number == "EMT/26-27/0001"
    assert result.payment_date == date(2026, 3, 31)
    assert result.issue_date == date(2026, 4, 1)
    assert result.payment_reference == "pay_Synthetic123"
    assert result.payment_status == "paid" and result.currency == "INR"
    assert result.seller.address == ("Test street",)
    assert result.seller.state.code == "27" and result.seller.gstin == "27ABCDE1234F1Z5"
    assert result.customer.billing_address == ("Test address",)
    assert result.customer.billing_state.code == "29"
    assert result.place_of_supply.code == ("29" if inter else "27")
    assert result.reverse_charge is False
    assert (result.package_description, result.sac, result.package_quantity) == ("Synthetic package", "999999", 1)
    assert result.purchased_coins == 500 and result.package_bonus_coins == 50
    assert result.offer_bonus_coins == (50 if offer else 0)
    assert result.total_credited_coins == (600 if offer else 550)
    assert result.original_amount == (Decimal("550") if offer else None)
    assert result.discount_amount == (51 if offer else 0)
    assert result.taxable_value == Decimal("422.88")
    assert result.total_amount_paid == 499 and result.total_tax == Decimal("76.12")
    assert [(c.name, c.rate, c.amount) for c in result.tax_components] == (
        [("IGST", 18, Decimal("76.12"))] if inter else
        [("CGST", 9, Decimal("38.06")), ("SGST", 9, Decimal("38.06"))])
    assert result.amount_in_words == "Four Hundred Ninety-Nine Rupees Only"
    assert result.tax_amount_in_words == "Seventy-Six Rupees and Twelve Paise Only"
    assert (result.template_version, result.branding_version, result.document_language) == ("v1", "v1", "en")


def test_odd_paisa():
    invoice = issued(offer=False, paid="0.04")
    result = build(invoice)
    assert [c.amount for c in result.tax_components] == [Decimal("0.01"), 0]
    assert result.tax_amount_in_words == "One Paisa Only"
    invoice.tax_components[0]["amount"], invoice.tax_components[1]["amount"] = "0.00", "0.01"
    with pytest.raises(InvalidInvoicePresentation):
        build(invoice)


def test_maximum():
    result = build(issued(offer=False, paid="99999999.99"))
    assert result.total_amount_paid == Decimal("99999999.99")
    assert result.amount_in_words == (
        "Nine Crore Ninety-Nine Lakh Ninety-Nine Thousand Nine Hundred Ninety-Nine "
        "Rupees and Ninety-Nine Paise Only")


@pytest.mark.parametrize("inter", [True, False])
def test_template(inter):
    invoice = issued(inter=inter)
    invoice.buyer_snapshot["name"] = "<script>buyer</script> & Co"
    html = _render_html(build(invoice))
    for token in ("EMT/26-27/0001", "pay_Synthetic123", "Synthetic seller", "Test street",
                  "27ABCDE1234F1Z5", "&lt;script&gt;buyer&lt;/script&gt; &amp; Co",
                  "test@example.com", "Test address", "Synthetic package", "500 COINS",
                  "Package bonus: 50", "Offer bonus: 50", "Credited: 600", "SAC: 999999",
                  "₹550.00", "₹51.00", "₹422.88", "₹499.00", "Four Hundred Ninety-Nine Rupees Only",
                  "Seventy-Six Rupees and Twelve Paise Only"):
        assert token in html
    assert "<script>buyer" not in html
    for token in (("IGST @ 18%", "₹76.12") if inter else ("CGST @ 9%", "SGST @ 9%", "₹38.06")):
        assert token in html


def test_independent_of_live_sources(monkeypatch):
    invoice = issued()
    state = deepcopy({k: v for k, v in vars(invoice).items() if not k.startswith("_")})
    result = build(invoice)
    def forbidden(*args, **kwargs):
        pytest.fail("accessed a live source")
    monkeypatch.setattr(finalization, "allocate_invoice_number", forbidden)
    monkeypatch.setattr(finalization, "_check_settlement", forbidden)
    monkeypatch.setattr("time.time", forbidden)
    monkeypatch.setattr("locale.getlocale", forbidden)
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setenv("LANG", "fr_FR")
    monkeypatch.setenv("GST_RATE", "0")
    monkeypatch.setenv("SELLER_GSTIN", "changed")
    assert build(invoice).model_dump_json() == result.model_dump_json()
    assert state == {k: v for k, v in vars(invoice).items() if not k.startswith("_")}
    invoice.seller_snapshot["address"][0] = "new"
    assert result.seller.address == ("Test street",)
    with pytest.raises(ValidationError):
        result.customer.name = "other"


def test_calendar_month():
    invoice = issued()
    invoice.paid_at = datetime.fromisoformat("2026-04-30T18:29:59+00:00")
    invoice.issued_at = datetime.fromisoformat("2026-05-01T00:00:00+05:30")
    result = build(invoice)
    assert (result.payment_date, result.issue_date) == (date(2026, 4, 30), date(2026, 5, 1))


@pytest.mark.parametrize("field,value", [
    ("status", "pending"), ("status", "failed"), ("status", "review_required"), ("status", "other"),
    ("sequence_id", None), ("invoice_number", None), ("invoice_number", " "),
    ("invoice_number", "EMT/25-26/0001"), ("invoice_number", "EMT/26-27/0000"),
    ("invoice_number", "EMT/26-27/00001"), ("payment_reference", "secret"),
    ("payment_reference", None), ("payment_provider", None), ("issued_at", None),
    ("paid_at", None), ("issued_at", datetime(2026, 4, 1)), ("paid_at", datetime(2026, 4, 1)),
    ("paid_at", datetime(2026, 5, 1, tzinfo=timezone.utc)), ("issued_at", "today"),
    ("issued_at", datetime.max.replace(tzinfo=timezone.utc)), ("template_version", "v2"),
    ("financial_policy_version", "other"), ("currency", "USD"), ("total_credited_coins", 599),
    ("purchased_coins", True), ("package_bonus_coins", -1), ("offer_bonus_coins", 1),
    ("original_amount", None), ("paid_amount", Decimal("499.001")), ("paid_amount", 499.0),
    ("paid_amount", Decimal("100000000")), ("total_amount", Decimal("498.99")),
    ("total_amount", 499), ("total_tax", Decimal("NaN")), ("total_tax", Decimal("76.121")),
    ("taxable_amount", Decimal("422.89")), ("seller_snapshot", None), ("buyer_snapshot", None),
    ("place_of_supply_snapshot", None), ("tax_snapshot", None), ("line_items", None),
    ("tax_components", None), ("tax_snapshot", []), ("line_items", []),
    ("line_items", [{}]), ("tax_components", {}), ("buyer_snapshot", "secret"),
])
def test_reject_invalid(field, value):
    invoice = issued()
    setattr(invoice, field, value)
    with pytest.raises(InvalidInvoicePresentation) as error:
        build(invoice)
    assert str(error.value) == "invalid_issued_invoice" and error.value.__context__ is None


@pytest.mark.parametrize("path,value", [
    ("seller_snapshot.gstin", "29ABCDE1234F1Z5"), ("buyer_snapshot.registration", "registered"),
    ("buyer_snapshot.token", "secret"), ("buyer_snapshot.email", "bad"),
    ("place_of_supply_snapshot.code", "29"), ("tax_snapshot.sac", "bad"),
    ("tax_snapshot.reverse_charge", 0), ("tax_snapshot.total_rate", 18.0),
    ("tax_snapshot.components.0.rate", "8.000000"), ("tax_snapshot.supply", "inter_state"),
    ("tax_components.0.amount", "38.061"), ("tax_components.0.name", "IGST"),
    ("line_items.0.package_quantity", True), ("line_items.0.discount_amount", "49.00"),
    ("line_items.0.original_amount", "549.00"), ("line_items.0.paid_amount", "500.00"),
    ("line_items.0.sac", "999998"), ("line_items.0.package_description", ""),
])
def test_invalid_json(path, value):
    invoice = issued()
    keys = path.split(".")
    target = getattr(invoice, keys[0])
    for key in keys[1:-1]:
        target = target[int(key) if key.isdigit() else key]
    target[keys[-1]] = value
    with pytest.raises(InvalidInvoicePresentation):
        build(invoice)


def test_unknown_matching_version():
    invoice = issued()
    invoice.financial_policy_version = invoice.tax_snapshot["version"] = "future.v2"
    with pytest.raises(InvalidInvoicePresentation):
        build(invoice)


def test_manual_synthetic_policy_is_presentable(monkeypatch):
    invoice = issued()
    invoice.financial_policy_version = invoice.tax_snapshot["version"] = "manual.synthetic.v1"
    # The production default rejects isolated synthetic policies.
    from app.core.config import settings
    monkeypatch.setattr(settings, "WALLET_INVOICE_SYNTHETIC_POLICY_ENABLED", True)
    assert build(invoice).total_amount_paid == Decimal("499.00")


@pytest.mark.parametrize("value", [None, {}, WalletInvoice()])
def test_unavailable(value):
    with pytest.raises(InvalidInvoicePresentation, match="unavailable"):
        build(value)
