"""Synthetic arithmetic examples only. No seller or rate here is approved."""

import json
from datetime import date
from decimal import Decimal as D, Inexact, ROUND_DOWN, ROUND_UP, Rounded, localcontext
from fractions import Fraction

import pytest
from pydantic import ValidationError

from app.schemas.wallet_invoice_financial import FinancialInputs, FinancialResult
from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services.wallet_invoice_financial_service import (
    calculate_invoice_financials, jsonb_fields, presentation_fields,
)


def terms(rate="18", *, inter=False):
    origin = dict(code="27", name="Synthetic A")
    other = dict(code="29", name="Synthetic B")
    total = D(rate)
    components = (dict(name="IGST", rate=total),) if inter else (
        dict(name="CGST", rate=total / 2), dict(name="SGST", rate=total / 2),
    )
    return dict(
        policy=dict(
            version="test.v1", seller=dict(legal_name="Synthetic seller", address=("Test street",),
                                           gstin="27ABCDE1234F1Z5", state=origin),
            supply="inter_state" if inter else "intra_state", sac="999999",
            components=components, total_rate=total, tax_inclusive=True, reverse_charge=False,
            rounding="total_tax_half_up_cgst_first", regime="domestic_taxable",
        ),
        buyer=dict(registration="unregistered", name="Synthetic buyer", email="test@example.com",
                   billing_address=("Test address",), billing_state=other.copy()),
        place_of_supply=(other if inter else origin).copy(),
        purchase=dict(currency="INR", package_description="Test package", purchased_coins=500,
                      package_bonus_coins=50, offer_bonus_coins=50, total_credited_coins=600,
                      original_amount=D("550.00"), paid_amount=D("499.00")),
    )


def calculate(data):
    return calculate_invoice_financials(FinancialInputs(**data))


@pytest.mark.parametrize("inter", [False, True])
@pytest.mark.parametrize("rate,base,tax", [
    ("5", "475.24", "23.76"), ("12", "445.54", "53.46"),
    ("18", "422.88", "76.12"), ("28", "389.84", "109.16"),
])
def test_inclusive_examples(inter, rate, base, tax):
    result = calculate(terms(rate, inter=inter))
    assert (result.taxable_amount, result.total_tax) == (D(base), D(tax))
    assert result.paid_amount == result.total_amount == D("499")
    assert result.inputs.purchase.original_amount - result.discount_amount == D("499")
    assert result.discount_amount == D("51")
    assert tuple(c.name for c in result.tax_components) == (("IGST",) if inter else ("CGST", "SGST"))
    assert sum(c.amount for c in result.tax_components) == D(tax)


@pytest.mark.parametrize("amount,first,second", [
    ("0.01", "0", "0"), ("0.03", "0", "0"), ("0.04", "0.01", "0"),
    ("0.10", "0.01", "0.01"), ("0.20", "0.02", "0.01"),
])
def test_odd_paise(amount, first, second):
    data = terms()
    data["purchase"]["paid_amount"] = D(amount)
    result = calculate(data)
    assert [c.amount for c in result.tax_components] == [D(first), D(second)]


def test_half_paise_tie():
    data = terms("12")
    data["purchase"]["paid_amount"] = D("0.14")
    assert calculate(data).total_tax == D("0.02")


@pytest.mark.parametrize("inter", [False, True])
def test_zero_requires_explicit_arithmetic_only(inter):
    data = terms("0", inter=inter)
    with pytest.raises(ValidationError):
        calculate(data)
    data["policy"]["regime"] = "zero_rate_arithmetic"
    result = calculate(data)
    assert result.total_tax == 0 and result.taxable_amount == result.paid_amount
    assert all(c.amount == 0 for c in result.tax_components)
    assert jsonb_fields(result)["tax_snapshot"]["regime"] == "zero_rate_arithmetic"
    with pytest.raises(ValueError):
        presentation_fields(result)


@pytest.mark.parametrize("rate", ["0.000002", "5", "12", "18", "28", "99.999998", "100"])
def test_reconcile_against_exact_fraction(rate):
    data = terms(rate)
    data["purchase"].update(original_amount=None, offer_bonus_coins=0, total_credited_coins=550)
    for paise in [*range(1, 120), 10001, 49900, 9999999999]:
        data["purchase"]["paid_amount"] = D(paise) / 100
        result = calculate(data)
        exact = paise * Fraction(rate) / (100 + Fraction(rate))
        assert result.total_tax * 100 == int(exact + Fraction(1, 2))
        assert result.taxable_amount + result.total_tax == result.total_amount == D(paise) / 100
        assert sum(c.amount for c in result.tax_components) == result.total_tax
        assert result.inputs.purchase.original_amount is None and result.discount_amount == 0


def test_no_independent_bonus_tax():
    data = terms()
    result = calculate(data)
    data["purchase"].update(package_bonus_coins=0, offer_bonus_coins=0, total_credited_coins=500)
    assert calculate(data).tax_components == result.tax_components
    line, = jsonb_fields(result)["line_items"]
    assert [line[k] for k in ("purchased_coins", "package_bonus_coins", "offer_bonus_coins",
                              "total_credited_coins")] == [500, 50, 50, 600]


@pytest.mark.parametrize("field", ["original_amount", "paid_amount"])
@pytest.mark.parametrize("value", [False, 500, 500.0, "500.00", D("-1"), D(0), D("NaN"), D("sNaN"),
                                   D("Infinity"), D("-Infinity"), D("100000000"), D("500.001"),
                                   D("500.00000000000000000000001"), D("1E-100000")])
def test_bad_money(field, value):
    data = terms()
    data["purchase"][field] = value
    with pytest.raises(ValidationError):
        calculate(data)


@pytest.mark.parametrize("field,value", [
    ("currency", "USD"), ("original_amount", None), ("original_amount", D("498.99")),
    ("paid_amount", None), ("package_description", " "), ("total_credited_coins", 500),
    ("purchased_coins", 0), ("purchased_coins", True), ("purchased_coins", 2**63),
    ("package_bonus_coins", -1), ("offer_bonus_coins", 50.0), ("total_credited_coins", "600"),
])
def test_invalid_purchase(field, value):
    data = terms()
    data["purchase"][field] = value
    with pytest.raises(ValidationError):
        calculate(data)


@pytest.mark.parametrize("path", [
    "policy", "policy.version", "policy.seller", "policy.seller.legal_name", "policy.seller.gstin",
    "policy.seller.address", "policy.seller.state", "policy.seller.state.code",
    "policy.rounding", "policy.components", "policy.total_rate", "policy.supply", "policy.sac",
    "policy.reverse_charge", "policy.tax_inclusive", "policy.regime", "buyer", "buyer.name",
    "buyer.email", "buyer.registration",
    "place_of_supply", "place_of_supply.code", "place_of_supply.name",
])
def test_missing_information_requires_review(path):
    data = terms()
    parent = data
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[key]
    del parent[field]
    with pytest.raises(ValidationError) as error:
        calculate(data)
    assert error.value.errors()[0]["loc"] == tuple(path.split("."))
    assert "test@example.com" not in str(error.value)


@pytest.mark.parametrize("path,value", [
    ("policy.version", ""), ("policy.version", " "), ("policy.version", "a" * 65),
    ("policy.seller.gstin", "27ABCDE1234F1X5"), ("policy.seller.gstin", "27abcde1234F1Z5"),
    ("policy.seller.gstin", "29ABCDE1234F1Z5"), ("policy.seller.gstin", "bad"),
    ("policy.seller.state.code", "00"), ("policy.seller.address", ()), ("policy.seller.legal_name", " "),
    ("buyer.billing_state.code", "99"), ("buyer.billing_state.code", "2"),
    ("buyer.billing_address", ("",)), ("buyer.name", None), ("buyer.email", "invalid"),
    ("buyer.billing_address", ("bad\x00",)), ("buyer.name", "\x00bad"),
    ("buyer.registration", "registered"), ("buyer.gstin", "29ABCDE1234F1Z5"),
    ("place_of_supply", None), ("place_of_supply.name", "Conflicting"),
    ("place_of_supply.code", "29"), ("policy.regime", "export"), ("policy.regime", "exempt"),
    ("policy.regime", "zero_rate_arithmetic"), ("policy.supply", "inter_state"),
    ("policy.supply", "special"), ("policy.sac", "99xx00"), ("policy.sac", "123456"),
    ("policy.rounding", "bankers"), ("policy.tax_inclusive", False), ("policy.tax_inclusive", 1),
    ("policy.reverse_charge", True), ("policy.reverse_charge", 0), ("policy.total_rate", D(12)),
    ("policy.components", ()), ("policy.components", (dict(name="IGST", rate=D(18)),)),
    ("policy.components", (dict(name="CGST", rate=D(9)), dict(name="CGST", rate=D(9)))),
    ("policy.components", (dict(name="CGST", rate=D(8)), dict(name="SGST", rate=D(10)))),
    ("policy.components", (dict(name="SGST", rate=D(9)), dict(name="CGST", rate=D(9)))),
])
def test_invalid_policy_or_billing(path, value):
    data = terms()
    parent = data
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[key]
    parent[field] = value
    with pytest.raises(ValidationError):
        calculate(data)


@pytest.mark.parametrize("rate", [True, 18, 18.0, "18", D("NaN"), D("Infinity"), D("-1"),
                                  D("100.000001"), D("18.0000001")])
def test_bad_component_and_total_rates(rate):
    data = terms(inter=True)
    data["policy"]["components"][0]["rate"] = rate
    data["policy"]["total_rate"] = rate
    with pytest.raises(ValidationError):
        calculate(data)


def test_inter_state_requires_explicit_different_place():
    data = terms(inter=True)
    data["place_of_supply"] = data["policy"]["seller"]["state"]
    with pytest.raises(ValidationError):
        calculate(data)


@pytest.mark.parametrize("rounding", [ROUND_UP, ROUND_DOWN])
def test_ambient_context_independence(rounding):
    data = terms("17.123456")
    expected = jsonb_fields(calculate(data))
    with localcontext() as context:
        context.prec = 2
        context.rounding = rounding
        context.traps[Inexact] = context.traps[Rounded] = True
        assert jsonb_fields(calculate(data)) == expected


def test_jsonb_projection():
    result = calculate(terms())
    fields = jsonb_fields(result)
    assert set(fields) == {"seller_snapshot", "buyer_snapshot", "place_of_supply_snapshot",
                           "tax_snapshot", "tax_components", "line_items"}
    encoded = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    assert encoded == json.dumps(jsonb_fields(calculate(terms("18.00"))), sort_keys=True,
                                 separators=(",", ":"), allow_nan=False)
    def reject_float(token):
        pytest.fail("Unexpected JSON float")
    assert json.loads(encoded, parse_float=reject_float) == fields
    assert fields["tax_components"] == [
        dict(name="CGST", rate="9.000000", amount="38.06"),
        dict(name="SGST", rate="9.000000", amount="38.06"),
    ]
    assert fields["line_items"][0]["paid_amount"] == "499.00"
    assert fields["tax_snapshot"]["total_rate"] == "18.000000"
    fields["buyer_snapshot"]["name"] = "changed"
    assert jsonb_fields(result)["buyer_snapshot"]["name"] == "Synthetic buyer"
    with pytest.raises(ValidationError):
        result.inputs.policy.components[0].rate = D("8")
    with pytest.raises(ValidationError):
        result.total_tax = D("99")


def test_reject_changed_snapshot_and_unvalidated_copy():
    result = calculate(terms())
    with pytest.raises(ValidationError):
        FinancialResult.model_validate(result.model_copy(update={"total_tax": D("0")}))
    with pytest.raises(ValueError):
        jsonb_fields(result.model_copy(update={"tax_components": ()}))
    with pytest.raises(ValidationError):
        calculate_invoice_financials(result.inputs.model_copy(update={"place_of_supply": None}))


def test_reject_balanced_but_misallocated_snapshot():
    result = calculate(terms())
    first, second = result.tax_components
    changed = result.model_copy(update={"tax_components": (
        first.model_copy(update={"amount": D("38.05")}),
        second.model_copy(update={"amount": D("38.07")}),
    )})
    for projection in (jsonb_fields, presentation_fields):
        with pytest.raises(ValueError, match="disagrees"):
            projection(changed)


def test_maximum_amount_survives_restrictive_context():
    data = terms("17.123456", inter=True)
    data["purchase"].update(paid_amount=D("99999999.99"), original_amount=D("99999999.99"))
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_UP
        context.traps[Inexact] = context.traps[Rounded] = True
        result = calculate(data)
        assert jsonb_fields(result)["line_items"][0]["paid_amount"] == "99999999.99"
        assert result.discount_amount == 0


def test_presentation_compatibility():
    fields = presentation_fields(calculate(terms()))
    with pytest.raises(ValidationError):
        InvoicePresentation(**fields)
    # Only the test supplies synthetic document identity, dates and words.
    presentation = InvoicePresentation(
        **fields, invoice_number="TEST/ONLY", issue_date=date(2026, 5, 1),
        payment_date=date(2026, 5, 1), payment_reference="pay_TEST", payment_status="paid",
        amount_in_words="Four hundred ninety nine", tax_amount_in_words="Seventy six and twelve paise",
        template_version="v1", branding_version="v1", document_language="en",
    )
    assert presentation.total_amount_paid == D("499.00")
    assert presentation.taxable_value == D("422.88")
    assert presentation.customer.billing_state.code != presentation.place_of_supply.code
    assert presentation.tax_components[0].rate == D("9")


def test_unregistered_buyer_may_omit_the_address():
    # GST Rule 46(e): an unregistered buyer's address is needed only from Rs 50,000.
    data = terms()
    del data["buyer"]["billing_address"], data["buyer"]["billing_state"]
    result = calculate(data)
    assert result.inputs.buyer.billing_address is None and result.inputs.buyer.billing_state is None
    assert (result.taxable_amount, result.total_tax) == (D("422.88"), D("76.12"))


@pytest.mark.parametrize("field,value", [("billing_address", ()), ("billing_state", {"name": "X", "code": "99"})])
def test_a_supplied_address_is_still_checked(field, value):
    data = terms()
    data["buyer"][field] = value
    with pytest.raises(ValidationError):
        calculate(data)
