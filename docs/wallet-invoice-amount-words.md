# INR amount wording for v1 invoices

Use `app.services.wallet_invoice_amount_words.amount_to_words_inr(amount: Decimal) -> str`
for both the paid total and total tax. Supply the final financial value directly.
The converter performs no tax calculation, presentation assembly or persistence.

The accepted range is zero through ₹9,99,99,999.99 inclusive. The purchase
financial schema enforces Numeric(10, 2), even though the invoice columns and
presentation money fields allow Numeric(18, 2). Zero supports tax-free amounts.
The separate paid-total validation still requires a positive value.

Only Decimal inputs are accepted. Other types raise TypeError. Negative,
nonfinite, over-limit or fractional-paisa amounts raise ValueError. Signed zero,
scientific notation and redundant trailing zeros are accepted when exact.
The leading digit position determines how many coefficient digits contribute
to whole paise. Any remaining nonzero digit is rejected. Integer arithmetic
then separates rupees and paise without rounding or expanding large exponents.

| INR | English wording |
| --- | --- |
| 0.00 | Zero Rupees Only |
| 0.01 | One Paisa Only |
| 1.01 | One Rupee and One Paisa Only |
| 38.06 | Thirty-Eight Rupees and Six Paise Only |
| 76.12 | Seventy-Six Rupees and Twelve Paise Only |
| 499.00 | Four Hundred Ninety-Nine Rupees Only |
| 10000000.00 | One Crore Rupees Only |

Spell groups in crore, lakh, thousand, hundred and remaining units.
Hyphenate compound tens. Use lowercase “and” only between positive rupees
and paise. Use singular currency labels only when that entire component is one.
Omit empty components except for zero itself. End with one “Only”.

## Text length

The largest crore and hundred groups each need at most five letters.
The lakh, thousand, final two digits and paise groups each need at most
13 characters (“Seventy-Three”). All groups can reach those maxima together
at ₹3,73,73,373.73. With labels, punctuation and spaces the result is
117 characters. Omitting groups or using singular currency names cannot
increase this bound. Both v1 word fields accept 1–255 characters.
This establishes schema compatibility. Visual fit requires a rendering check
when presentation assembly is implemented.
