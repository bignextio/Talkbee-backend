"""Pure comparison against already-loaded CoinPurchase values."""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto
from typing import TYPE_CHECKING

from app.schemas.payment_evidence import MalformedEvidence, check_identifier
from app.services.razorpay_payment_service import VerifiedPayment

if TYPE_CHECKING:
    from app.models.coin_purchase import CoinPurchase


class Outcome(Enum):
    CAPTURED = auto()
    NOT_CAPTURED = auto()
    FAILED = auto()
    REFUNDED = auto()
    PARTIAL_REFUND_REVIEW = auto()
    IDENTITY_CONFLICT = auto()
    ORDER_MISMATCH = auto()
    AMOUNT_MISMATCH = auto()
    CURRENCY_MISMATCH = auto()
    UNSUPPORTED_PROVIDER = auto()
    ALREADY_SETTLED = auto()
    LEGACY_REVIEW = auto()
    INELIGIBLE_PURCHASE = auto()


@dataclass(frozen=True, slots=True)
class PurchaseSnapshot:
    payment_provider: str | None
    provider_order_id: str | None
    provider_payment_id: str | None
    payment_status: str
    amount: Decimal
    currency: str

    @classmethod
    def from_purchase(cls, purchase: "CoinPurchase") -> "PurchaseSnapshot":
        # Require loaded columns. Never trigger ORM lazy loads or refreshes.
        values = vars(purchase)
        return cls(
            payment_provider=values["payment_provider"],
            provider_order_id=values["provider_order_id"],
            provider_payment_id=values["provider_payment_id"],
            payment_status=values["payment_status"],
            amount=values["amount"],
            currency=values["currency"],
        )


def exact_minor_units(amount: Decimal, currency: str) -> int:
    if type(currency) is not str or currency != "INR":
        raise ValueError("Unsupported currency scale")
    if (type(amount) is not Decimal or not amount.is_finite()
            or amount <= 0 or amount.adjusted() > 7 or amount.adjusted() < -2):
        raise ValueError("Invalid purchase amount for Numeric(10, 2)")
    # The integral ratio preserves every digit even under a low precision context.
    numerator, denominator = amount.as_integer_ratio()
    units, remainder = divmod(numerator * 100, denominator)
    if remainder:
        raise ValueError("Inexact purchase amount")
    return units


def reconcile(purchase: PurchaseSnapshot, evidence: VerifiedPayment, *,
              expected_payment_id: str) -> Outcome:
    if type(evidence) is not VerifiedPayment:
        raise MalformedEvidence()
    check_identifier(expected_payment_id, "pay")
    payment = evidence.data
    paid = purchase.payment_status == "paid"
    if payment.payment_id != expected_payment_id:
        return Outcome.IDENTITY_CONFLICT
    if purchase.payment_provider and purchase.payment_provider != payment.provider:
        return Outcome.UNSUPPORTED_PROVIDER
    if purchase.provider_order_id and purchase.provider_order_id != payment.order_id:
        return Outcome.ORDER_MISMATCH
    if purchase.provider_payment_id and purchase.provider_payment_id != payment.payment_id:
        return Outcome.IDENTITY_CONFLICT
    if paid and not all((purchase.payment_provider, purchase.provider_order_id,
                         purchase.provider_payment_id)):
        return Outcome.LEGACY_REVIEW
    if purchase.payment_provider != payment.provider:
        return Outcome.UNSUPPORTED_PROVIDER
    if purchase.provider_order_id != payment.order_id:
        return Outcome.ORDER_MISMATCH
    if purchase.provider_payment_id == "":
        return Outcome.IDENTITY_CONFLICT
    if purchase.currency != payment.currency:
        return Outcome.CURRENCY_MISMATCH
    if exact_minor_units(purchase.amount, purchase.currency) != payment.amount:
        return Outcome.AMOUNT_MISMATCH
    if payment.amount_refunded == payment.amount:
        return Outcome.REFUNDED
    if payment.amount_refunded:
        return Outcome.PARTIAL_REFUND_REVIEW
    if payment.status == "failed":
        return Outcome.FAILED
    if payment.status != "captured" or not payment.captured:
        return Outcome.NOT_CAPTURED
    if paid:
        return Outcome.ALREADY_SETTLED
    if purchase.payment_status != "pending":
        return Outcome.INELIGIBLE_PURCHASE
    return Outcome.CAPTURED
