"""English INR wording for v1 invoice totals and taxes."""

from decimal import Decimal


# Match the Numeric(10, 2) purchase limit enforced by the financial schema.
_MAX_AMOUNT = Decimal("99999999.99")
_SMALL = (
    "Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen",
)
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")
_GROUPS = ((10_000_000, "Crore"), (100_000, "Lakh"), (1_000, "Thousand"), (100, "Hundred"))


def _whole_paise(amount: Decimal) -> int:
    if type(amount) is not Decimal:
        raise TypeError("Expected a Decimal amount")
    if not amount.is_finite() or amount < 0 or amount > _MAX_AMOUNT:
        raise ValueError("Amount outside invoice range")
    if amount.is_zero():
        return 0

    # adjusted() locates the leading digit without expanding extreme exponents.
    # At most ten digits contribute to the integer paise value.
    width = amount.adjusted() + 3
    if width < 1:
        raise ValueError("Fractional paise")
    digits = amount.as_tuple().digits
    if any(digits[width:]):
        raise ValueError("Fractional paise")
    units = 0
    for digit in digits[:width]:
        units = units * 10 + digit
    return units * 10 ** max(0, width - len(digits))


def _below_hundred(value: int) -> str:
    if value < 20:
        return _SMALL[value]
    tens, ones = divmod(value, 10)
    return _TENS[tens] + ("-" + _SMALL[ones] if ones else "")


def _rupee_words(value: int) -> str:
    parts = []
    for divisor, label in _GROUPS:
        group, value = divmod(value, divisor)
        if group:
            parts.extend((_below_hundred(group), label))
    if value or not parts:
        parts.append(_below_hundred(value))
    return " ".join(parts)


def amount_to_words_inr(amount: Decimal) -> str:
    """Spell an exact Decimal from zero through 99,999,999.99 INR inclusive."""
    rupees, paise = divmod(_whole_paise(amount), 100)
    parts = []
    if rupees or not paise:
        parts.append(_rupee_words(rupees) + (" Rupee" if rupees == 1 else " Rupees"))
    if paise:
        parts.append(_below_hundred(paise) + (" Paisa" if paise == 1 else " Paise"))
    return " and ".join(parts) + " Only"
