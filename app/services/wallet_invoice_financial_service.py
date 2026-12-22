"""Pure arithmetic and projections. No tax eligibility or issuance decisions."""

from decimal import Decimal

from app.schemas.wallet_invoice_financial import (
    FinancialInputs, FinancialResult, TaxAmount, scaled,
)


def _rupees(paise: int) -> Decimal:
    return Decimal(f"{paise // 100}.{paise % 100:02d}")


def calculate_invoice_financials(inputs: FinancialInputs) -> FinancialResult:
    """Use only a verified purchase snapshot and an explicitly supplied policy."""
    inputs = FinancialInputs.model_validate(inputs)
    purchase, policy = inputs.purchase, inputs.policy
    paid = scaled(purchase.paid_amount, 2)
    original = paid if purchase.original_amount is None else scaled(purchase.original_amount, 2)
    rate = scaled(policy.total_rate, 6)
    denominator = 100_000_000 + rate
    # Round the combined inclusive tax once, nearest paise with ties upward.
    tax, remainder = divmod(paid * rate, denominator)
    tax += int(2 * remainder >= denominator)
    # Only IGST or the explicitly ordered, equal-rate CGST/SGST pair is supported.
    share, residual = divmod(tax, len(policy.components))
    components = tuple(
        TaxAmount(name=component.name, rate=component.rate,
                  amount=_rupees(share + int(index < residual)))
        for index, component in enumerate(policy.components)
    )
    return FinancialResult(
        inputs=inputs, discount_amount=_rupees(original - paid),
        taxable_amount=_rupees(paid - tax), total_tax=_rupees(tax),
        tax_components=components,
    )


def _checked(result: FinancialResult) -> FinancialResult:
    # Do not serialize a balanced but incorrectly rated or rounded snapshot.
    expected = calculate_invoice_financials(result.inputs)
    if expected != result:
        raise ValueError("Financial result disagrees with policy")
    return expected


def jsonb_fields(result: FinancialResult) -> dict:
    """Return fresh JSON-compatible values for the six invoice JSONB columns."""
    result = _checked(result)
    inputs = result.inputs
    return {
        "seller_snapshot": inputs.policy.seller.model_dump(mode="json"),
        "buyer_snapshot": inputs.buyer.model_dump(mode="json"),
        "place_of_supply_snapshot": inputs.place_of_supply.model_dump(mode="json"),
        "tax_snapshot": inputs.policy.model_dump(mode="json", exclude={"seller"}),
        "line_items": [{
            **inputs.purchase.model_dump(mode="json"),
            "package_quantity": 1,
            "sac": inputs.policy.sac,
            "discount_amount": str(result.discount_amount),
            "taxable_value": str(result.taxable_amount),
        }],
        "tax_components": [item.model_dump(mode="json") for item in result.tax_components],
    }


def presentation_fields(result: FinancialResult) -> dict:
    """Financial subset of InvoicePresentation. Never manufacture document fields."""
    result = _checked(result)
    inputs = result.inputs
    if inputs.policy.regime == "zero_rate_arithmetic":
        raise ValueError("Zero-rate arithmetic has no approved tax invoice presentation")
    return {
        **inputs.purchase.model_dump(exclude={"paid_amount"}),
        "seller": inputs.policy.seller.model_dump(),
        "customer": inputs.buyer.model_dump(exclude={"registration"}),
        "place_of_supply": inputs.place_of_supply.model_dump(),
        "reverse_charge": inputs.policy.reverse_charge,
        "sac": inputs.policy.sac,
        "package_quantity": 1,
        "taxable_value": result.taxable_amount,
        "discount_amount": result.discount_amount,
        "tax_components": tuple(item.model_dump() for item in result.tax_components),
        "total_tax": result.total_tax,
        "total_amount_paid": result.total_amount,
    }
