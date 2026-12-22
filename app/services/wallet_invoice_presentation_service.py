"""Internal, query-free projection of a fully loaded issued wallet invoice."""

import re
from datetime import datetime, timezone
from decimal import Context, Decimal, localcontext
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import inspect

from app.models import WalletInvoice
from app.core.config import settings
from app.schemas.payment_evidence import check_identifier
from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services.wallet_invoice_amount_words import amount_to_words_inr
from app.services.wallet_invoice_business_config import PRODUCTION_POLICY_VERSIONS
from app.services.wallet_invoice_finalization_service import (
    IntegrityConflict, validate_historical_financials,
)
from app.services.wallet_invoice_numbering_service import financial_year


_REQUIRED = frozenset("""
    status sequence_id invoice_number issued_at payment_provider payment_reference paid_at
    currency purchased_coins package_bonus_coins offer_bonus_coins total_credited_coins
    original_amount paid_amount taxable_amount total_tax total_amount seller_snapshot
    buyer_snapshot place_of_supply_snapshot tax_snapshot line_items tax_components
    template_version financial_policy_version
""".split())
# Synthetic test policies plus the production policies in the business config.
_SUPPORTED_POLICIES = frozenset({"test.v1", "manual.synthetic.v1"}) | PRODUCTION_POLICY_VERSIONS


class InvalidInvoicePresentation(ValueError):
    """The supplied invoice cannot safely be presented."""


def _dates(invoice: WalletInvoice):
    paid, issued = invoice.paid_at, invoice.issued_at
    if any(type(t) is not datetime or t.utcoffset() is None for t in (paid, issued)):
        raise ValueError
    if issued.astimezone(timezone.utc) < paid.astimezone(timezone.utc):
        raise ValueError

    # Check the visible v1 number without loading a sequence or inventing an issuer.
    number = invoice.invoice_number
    if type(number) is not str or len(number) > 16:
        raise ValueError
    match = re.fullmatch(r"[A-HJKM-NP-Z]{1,5}/([0-9]{2}-[0-9]{2})/([0-9]{4,})", number)
    start, end = financial_year(issued).split("-")
    if not match or match[1] != f"{start[-2:]}-{end[-2:]}":
        raise ValueError
    counter = int(match[2])
    if not counter or match[2] != f"{counter:04d}":
        raise ValueError
    zone = ZoneInfo("Asia/Kolkata")
    return paid.astimezone(zone).date(), issued.astimezone(zone).date()


def _assemble(invoice: WalletInvoice) -> InvoicePresentation:
    allowed_policies = {"test.v1", *PRODUCTION_POLICY_VERSIONS}
    if settings.WALLET_INVOICE_SYNTHETIC_POLICY_ENABLED:
        allowed_policies.add("manual.synthetic.v1")
    if (invoice.status != "issued" or not isinstance(invoice.sequence_id, UUID)
            or invoice.template_version != "v1"
            or invoice.financial_policy_version not in allowed_policies
            or invoice.payment_provider != "razorpay"):
        raise ValueError
    check_identifier(invoice.payment_reference, "pay")
    payment_date, issue_date = _dates(invoice)
    for value in (invoice.paid_amount, invoice.taxable_amount, invoice.total_tax, invoice.total_amount):
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError
    # Validate the exact projection, then read the stored values, including the
    # original component amounts and discount, directly from the invoice.
    validate_historical_financials(invoice)
    item = invoice.line_items[0]
    buyer = invoice.buyer_snapshot
    return InvoicePresentation(
        invoice_number=invoice.invoice_number, issue_date=issue_date, payment_date=payment_date,
        payment_reference=invoice.payment_reference, payment_status="paid", currency=invoice.currency,
        seller=invoice.seller_snapshot,
        customer={key: buyer.get(key) for key in ("name", "email", "billing_address", "billing_state")},
        place_of_supply=invoice.place_of_supply_snapshot,
        reverse_charge=invoice.tax_snapshot["reverse_charge"],
        package_description=item["package_description"], sac=item["sac"],
        package_quantity=item["package_quantity"], purchased_coins=invoice.purchased_coins,
        package_bonus_coins=invoice.package_bonus_coins, offer_bonus_coins=invoice.offer_bonus_coins,
        total_credited_coins=invoice.total_credited_coins, original_amount=invoice.original_amount,
        discount_amount=Decimal(item["discount_amount"]), taxable_value=invoice.taxable_amount,
        tax_components=invoice.tax_components, total_tax=invoice.total_tax,
        total_amount_paid=invoice.total_amount,
        amount_in_words=amount_to_words_inr(invoice.total_amount),
        tax_amount_in_words=amount_to_words_inr(invoice.total_tax),
        template_version=invoice.template_version, branding_version="v1", document_language="en",
    )


def build_invoice_presentation(invoice: WalletInvoice) -> InvoicePresentation:
    """Return frozen historical fields only. Callers must authorize and load the invoice."""
    if type(invoice) is not WalletInvoice or _REQUIRED.intersection(inspect(invoice).unloaded):
        raise InvalidInvoicePresentation("invoice_fields_unavailable")
    try:
        with localcontext(Context(prec=38)):
            return _assemble(invoice)
    except (IntegrityConflict, ValueError, TypeError, LookupError, ArithmeticError, RecursionError):
        # Do not attach validation inputs, JSON contents or provider data.
        pass
    raise InvalidInvoicePresentation("invalid_issued_invoice")
