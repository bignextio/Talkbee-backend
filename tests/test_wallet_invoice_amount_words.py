"""Independent v1 wording examples, including every possible paise remainder."""

from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, localcontext

import pytest
from pydantic import TypeAdapter

from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services.wallet_invoice_amount_words import amount_to_words_inr


PAISE = """
Zero One Two Three Four Five Six Seven Eight Nine
Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen Seventeen Eighteen Nineteen
Twenty Twenty-One Twenty-Two Twenty-Three Twenty-Four Twenty-Five Twenty-Six Twenty-Seven Twenty-Eight Twenty-Nine
Thirty Thirty-One Thirty-Two Thirty-Three Thirty-Four Thirty-Five Thirty-Six Thirty-Seven Thirty-Eight Thirty-Nine
Forty Forty-One Forty-Two Forty-Three Forty-Four Forty-Five Forty-Six Forty-Seven Forty-Eight Forty-Nine
Fifty Fifty-One Fifty-Two Fifty-Three Fifty-Four Fifty-Five Fifty-Six Fifty-Seven Fifty-Eight Fifty-Nine
Sixty Sixty-One Sixty-Two Sixty-Three Sixty-Four Sixty-Five Sixty-Six Sixty-Seven Sixty-Eight Sixty-Nine
Seventy Seventy-One Seventy-Two Seventy-Three Seventy-Four Seventy-Five Seventy-Six Seventy-Seven Seventy-Eight Seventy-Nine
Eighty Eighty-One Eighty-Two Eighty-Three Eighty-Four Eighty-Five Eighty-Six Eighty-Seven Eighty-Eight Eighty-Nine
Ninety Ninety-One Ninety-Two Ninety-Three Ninety-Four Ninety-Five Ninety-Six Ninety-Seven Ninety-Eight Ninety-Nine
""".split()

MAX_WORDS = (
    "Nine Crore Ninety-Nine Lakh Ninety-Nine Thousand Nine Hundred Ninety-Nine "
    "Rupees and Ninety-Nine Paise Only"
)
LONGEST = (
    "Three Crore Seventy-Three Lakh Seventy-Three Thousand Three Hundred "
    "Seventy-Three Rupees and Seventy-Three Paise Only"
)


def check(value, expected):
    amount = Decimal(value)
    result = amount_to_words_inr(amount)
    assert result == expected == amount_to_words_inr(amount)
    assert result == " ".join(result.split())
    assert result.endswith(" Only") and result.count("Only") == 1
    assert len(result) <= 255


@pytest.mark.parametrize("n", range(100))
def test_every_remainder(n):
    ending = PAISE[n] + (" Paisa Only" if n == 1 else " Paise Only")
    check(f"0.{n:02}", ending if n else "Zero Rupees Only")
    check(f"1.{n:02}", "One Rupee and " + ending if n else "One Rupee Only")
    check(f"2.{n:02}", "Two Rupees and " + ending if n else "Two Rupees Only")


@pytest.mark.parametrize("value,expected", [
    ("-0", "Zero Rupees Only"),
    ("-0.000", "Zero Rupees Only"),
    ("0E+999999999", "Zero Rupees Only"),
    ("-0E-999999999", "Zero Rupees Only"),
    ("0.01000", "One Paisa Only"),
    ("1.00000", "One Rupee Only"),
    ("100", "One Hundred Rupees Only"),
    ("101", "One Hundred One Rupees Only"),
    ("119", "One Hundred Nineteen Rupees Only"),
    ("999.99", "Nine Hundred Ninety-Nine Rupees and Ninety-Nine Paise Only"),
    ("1000", "One Thousand Rupees Only"),
    ("1001.01", "One Thousand One Rupees and One Paisa Only"),
    ("99999.99", "Ninety-Nine Thousand Nine Hundred Ninety-Nine Rupees and Ninety-Nine Paise Only"),
    ("100000", "One Lakh Rupees Only"),
    ("100001", "One Lakh One Rupees Only"),
    ("9999999.99", "Ninety-Nine Lakh Ninety-Nine Thousand Nine Hundred Ninety-Nine Rupees and Ninety-Nine Paise Only"),
    ("10000000", "One Crore Rupees Only"),
    ("10000001", "One Crore One Rupees Only"),
    ("1.02030405E+7", "One Crore Two Lakh Three Thousand Forty Rupees and Fifty Paise Only"),
    ("2E+6", "Twenty Lakh Rupees Only"),
    ("1E-2", "One Paisa Only"),
    ("99999999.99", MAX_WORDS),
    ("99999999.990000", MAX_WORDS),
    ("9999999999E-2", MAX_WORDS),
])
def test_examples(value, expected):
    check(value, expected)


def test_discounted_invoice_and_taxes():
    # Synthetic 550 less 51, inclusive of 18% GST.
    check("499.00", "Four Hundred Ninety-Nine Rupees Only")
    check("422.88", "Four Hundred Twenty-Two Rupees and Eighty-Eight Paise Only")
    check("38.06", "Thirty-Eight Rupees and Six Paise Only")  # Each of CGST and SGST
    check("76.12", "Seventy-Six Rupees and Twelve Paise Only")  # IGST or total tax


@pytest.mark.parametrize("value", [
    "-0.01", "-100", "-1E-999999999", "NaN", "sNaN", "-NaN", "Infinity", "-Infinity",
    "0.001", "0.005", "1.999", "499.000001", "99999999.991", "100000000",
    "1E+999999999", "1E-999999999", "0.01" + "0" * 5000 + "1",
])
def test_invalid_amount(value):
    with pytest.raises(ValueError):
        amount_to_words_inr(Decimal(value))


@pytest.mark.parametrize("value", [0, 1, False, True, 1.0, float("nan"), "1.00", b"1", None, [], {}])
def test_invalid_type(value):
    with pytest.raises(TypeError):
        amount_to_words_inr(value)


@pytest.mark.parametrize("rounding", [ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN])
def test_context_independence(rounding):
    with localcontext() as ctx:
        ctx.prec = 1
        ctx.Emin, ctx.Emax = -1, 1
        ctx.rounding = rounding
        ctx.clear_flags()
        for signal in ctx.traps:
            ctx.traps[signal] = True
        check("99999999.99", MAX_WORDS)
        check("1.01" + "0" * 5000, "One Rupee and One Paisa Only")
        with pytest.raises(ValueError):
            amount_to_words_inr(Decimal("0.009"))
        assert not any(ctx.flags.values())


@pytest.mark.parametrize("name", ["amount_in_words", "tax_amount_in_words"])
def test_longest_presentation_text(name):
    check("37373373.73", LONGEST)
    assert len(LONGEST) == 117
    field = InvoicePresentation.model_fields[name]
    adapter = TypeAdapter(field.rebuild_annotation())
    assert adapter.validate_python(LONGEST) == LONGEST
