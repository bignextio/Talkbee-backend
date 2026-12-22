"""Immutable, internal inputs for synthetic domestic tax-inclusive calculations."""

from decimal import Decimal
from itertools import combinations
from typing import Annotated, Literal

from pydantic import (
    BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, model_validator,
)


def scaled(value: Decimal, places: int) -> int:
    """Convert a finite decimal to integer units without context rounding."""
    numerator, denominator = value.as_integer_ratio()
    units, remainder = divmod(numerator * 10**places, denominator)
    if remainder:
        raise ValueError("Inexact fixed-point value")
    return units


def _fixed(value: object, places: int, maximum: int | Decimal) -> Decimal:
    """Canonicalize exactly representable inputs without Decimal context rounding."""
    if type(value) is not Decimal or not value.is_finite() or value < 0 or value > maximum:
        raise ValueError("Expected a finite nonnegative Decimal within bounds")
    if value.is_zero():
        return Decimal("0." + "0" * places)
    if value.adjusted() < -places:
        raise ValueError("Unsupported decimal precision")
    scale = 10 ** places
    units = scaled(value, places)
    return Decimal(f"{units // scale}.{units % scale:0{places}d}")


def _money(value: object) -> Decimal:
    # CoinPurchase Numeric(10, 2) is narrower than WalletInvoice Numeric(18, 2).
    return _fixed(value, 2, Decimal("99999999.99"))


def _rate(value: object) -> Decimal:
    return _fixed(value, 6, 100)


Money = Annotated[Decimal, BeforeValidator(_money)]
Rate = Annotated[Decimal, BeforeValidator(_rate)]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
Text = Annotated[str, Field(
    min_length=1, max_length=255,
    pattern=r"^[^\s\x00-\x1f\x7f]([^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f])?$",
)]
Address = Annotated[tuple[Text, ...], Field(min_length=1, max_length=8)]


class _Frozen(BaseModel):
    model_config = ConfigDict(
        frozen=True, strict=True, extra="forbid", revalidate_instances="always",
        hide_input_in_errors=True,
    )


class State(_Frozen):
    name: Text
    code: str = Field(pattern=r"^(0[1-9]|[12][0-9]|3[0-8])$")


class Seller(_Frozen):
    legal_name: Text
    address: Address
    state: State
    # Shape and state prefix only. No checksum or registration lookup.
    gstin: str = Field(pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

    @model_validator(mode="after")
    def matching_state(self):
        if self.gstin[:2] != self.state.code:
            raise ValueError("Seller registration prefix and state disagree")
        return self


class Buyer(_Frozen):
    registration: Literal["unregistered"]
    name: Text
    email: EmailStr
    # Optional for unregistered buyers: GST Rule 46(e) asks for them only from
    # a taxable value of Rs 50,000. Callers decide whether a sale may omit them.
    billing_address: Address | None = None
    billing_state: State | None = None


class ComponentRate(_Frozen):
    name: Literal["CGST", "SGST", "IGST"]
    rate: Rate


class FinancialPolicy(_Frozen):
    version: str = Field(max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    seller: Seller
    regime: Literal["domestic_taxable", "zero_rate_arithmetic"]
    supply: Literal["intra_state", "inter_state"]
    sac: str = Field(pattern=r"^99[0-9]{4}$")
    components: tuple[ComponentRate, ...] = Field(min_length=1, max_length=2)
    total_rate: Rate
    tax_inclusive: bool
    reverse_charge: bool
    rounding: Literal["total_tax_half_up_cgst_first"]

    @model_validator(mode="after")
    def supported_policy(self):
        if not self.tax_inclusive or self.reverse_charge:
            raise ValueError("Only inclusive forward-charge arithmetic is supported")
        expected = ("CGST", "SGST") if self.supply == "intra_state" else ("IGST",)
        if tuple(c.name for c in self.components) != expected:
            raise ValueError("Supply requires the matching ordered tax components")
        if self.components[0].rate != self.components[-1].rate:
            raise ValueError("Unequal split rates are unsupported")
        if sum(scaled(c.rate, 6) for c in self.components) != scaled(self.total_rate, 6):
            raise ValueError("Component rates disagree with total rate")
        if self.total_rate.is_zero() != (self.regime == "zero_rate_arithmetic"):
            raise ValueError("Zero-rate arithmetic requires explicit separate treatment")
        return self


class PurchaseFinancials(_Frozen):
    currency: Literal["INR"]
    package_description: Text
    purchased_coins: Count = Field(gt=0)
    package_bonus_coins: Count
    offer_bonus_coins: Count
    total_credited_coins: Count
    original_amount: Money | None
    paid_amount: Money

    @model_validator(mode="after")
    def reconciled(self):
        if self.paid_amount.is_zero():
            raise ValueError("Positive paid amount required")
        if self.original_amount is not None and self.original_amount < self.paid_amount:
            raise ValueError("Original amount below payment")
        if self.offer_bonus_coins and self.original_amount is None:
            raise ValueError("Missing original offer amount")
        if self.purchased_coins + self.package_bonus_coins + self.offer_bonus_coins != self.total_credited_coins:
            raise ValueError("Inconsistent credited coins")
        return self


class FinancialInputs(_Frozen):
    policy: FinancialPolicy
    purchase: PurchaseFinancials
    buyer: Buyer
    place_of_supply: State

    @model_validator(mode="after")
    def consistent_supply(self):
        seller = self.policy.seller.state
        place = self.place_of_supply
        if (seller.code == place.code) != (self.policy.supply == "intra_state"):
            raise ValueError("Explicit place of supply conflicts with supply classification")
        regions = tuple(r for r in (seller, place, self.buyer.billing_state) if r is not None)
        for region, other in combinations(regions, 2):
            if (region.code == other.code) != (region.name.casefold() == other.name.casefold()):
                raise ValueError("Inconsistent state names and codes")
        return self


class TaxAmount(ComponentRate):
    amount: Money


class FinancialResult(_Frozen):
    inputs: FinancialInputs
    discount_amount: Money
    taxable_amount: Money
    total_tax: Money
    tax_components: tuple[TaxAmount, ...]

    @property
    def paid_amount(self) -> Decimal:
        return self.inputs.purchase.paid_amount

    @property
    def total_amount(self) -> Decimal:
        return self.paid_amount

    @model_validator(mode="after")
    def reconciled(self):
        purchase = self.inputs.purchase
        rates = self.inputs.policy.components
        if tuple((c.name, c.rate) for c in self.tax_components) != tuple((c.name, c.rate) for c in rates):
            raise ValueError("Unexpected tax components")
        paid = scaled(self.paid_amount, 2)
        tax = scaled(self.total_tax, 2)
        if scaled(self.taxable_amount, 2) + tax != paid:
            raise ValueError("Unbalanced payment")
        if sum(scaled(c.amount, 2) for c in self.tax_components) != tax:
            raise ValueError("Unbalanced tax components")
        original = purchase.original_amount if purchase.original_amount is not None else self.paid_amount
        if scaled(original, 2) - scaled(self.discount_amount, 2) != paid:
            raise ValueError("Unbalanced discount")
        return self
