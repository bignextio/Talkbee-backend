"""Immutable presentation inputs from an already reconciled financial snapshot."""

from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, EmailStr, Field, model_validator


def _exact(value: object) -> object:
    if type(value) not in (Decimal, str, int):
        raise ValueError("Expected a decimal string, integer or Decimal")
    return value


Text = Annotated[str, Field(min_length=1, max_length=255)]
Address = Annotated[tuple[Text, ...], Field(min_length=1, max_length=8)]
Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Money = Annotated[
    Decimal,
    Field(ge=0, max_digits=18, decimal_places=2, allow_inf_nan=False),
    BeforeValidator(_exact),
]


class _Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class BillingState(_Snapshot):
    name: Text
    code: Text


class InvoiceSeller(_Snapshot):
    legal_name: Text
    address: Address
    gstin: Text
    state: BillingState


class InvoiceCustomer(_Snapshot):
    name: Text
    email: EmailStr
    billing_address: Address | None = None
    billing_state: BillingState | None = None


class TaxComponent(_Snapshot):
    name: Text
    rate: Annotated[
        Decimal,
        Field(ge=0, le=100, max_digits=9, decimal_places=6, allow_inf_nan=False),
        BeforeValidator(_exact),
    ]
    amount: Money


class InvoicePresentation(_Snapshot):
    """One fully paid package. Taxable value is net of any supplied discount.

    No tax policy is inferred. Only snapshots with exact two-decimal totals
    and no separate rounding adjustment are supported in this first version.
    """

    invoice_number: Text
    issue_date: date
    payment_date: date
    payment_reference: Text
    payment_status: Literal["paid"]
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    seller: InvoiceSeller
    customer: InvoiceCustomer
    place_of_supply: BillingState
    reverse_charge: bool = Field(strict=True)
    package_description: Text
    sac: Text
    package_quantity: Count = Field(gt=0)
    purchased_coins: Count = Field(gt=0)
    package_bonus_coins: Count
    offer_bonus_coins: Count
    total_credited_coins: Count
    taxable_value: Money
    discount_amount: Money = Decimal("0")
    original_amount: Money | None = None
    tax_components: tuple[TaxComponent, ...] = Field(max_length=16)
    total_tax: Money
    total_amount_paid: Money = Field(gt=0)
    amount_in_words: Text
    tax_amount_in_words: Text
    template_version: Literal["v1"]
    branding_version: Literal["v1"]
    document_language: Literal["en"]

    @model_validator(mode="after")
    def consistent_totals(self) -> "InvoicePresentation":
        if self.total_credited_coins != (
            self.purchased_coins + self.package_bonus_coins + self.offer_bonus_coins
        ):
            raise ValueError("Inconsistent coin total")
        if len({item.name.casefold() for item in self.tax_components}) != len(self.tax_components):
            raise ValueError("Duplicate tax component")
        with localcontext() as context:
            context.prec = 38
            if sum((item.amount for item in self.tax_components), Decimal(0)) != self.total_tax:
                raise ValueError("Inconsistent tax total")
            if self.taxable_value + self.total_tax != self.total_amount_paid:
                raise ValueError("Inconsistent paid amount")
            if self.discount_amount and self.original_amount is None:
                raise ValueError("A discount requires the original purchase amount")
            if self.original_amount is not None and (
                self.original_amount - self.discount_amount != self.total_amount_paid
            ):
                raise ValueError("Inconsistent discounted price")
        return self
