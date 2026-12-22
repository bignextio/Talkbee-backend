# Wallet invoice financial policy

This internal calculator supports synthetic examples. No seller, registration, rate, SAC, location rule, rounding method or tax treatment has been approved for production. The calculator has no database, clock, numbering, gateway, rendering or delivery dependency.

## Inputs and review

Construct `FinancialInputs` from four explicit inputs and pass it to `calculate_invoice_financials(inputs)`. The result and its nested models are frozen. Collections use tuples. Unexpected fields are rejected.

- `policy` is a `FinancialPolicy` with a version (1–64 ASCII characters, alphanumeric first, then alphanumeric, dot, underscore or hyphen), seller, regime, supply, SAC, component rates, total rate, tax inclusion, reverse-charge flag and rounding identifier. Resolve policy and effective version from controlled internal configuration. A version string alone cannot establish approval.
- `purchase` is a `PurchaseFinancials` snapshot from a verified paid INR purchase. Provide the historical package description, purchased coins, both bonuses, credited total, actual paid amount and explicit original amount or null. Validate payment authenticity, ownership and offer provenance upstream. Never retrieve today's package price. The calculator handles one package and does not validate settlement evidence.
- `buyer` requires an explicitly unregistered customer, name, email, billing address and billing state. The current user record lacks billing address, state and GSTIN. No collection API is implemented. A registered customer or supplied buyer GSTIN requires review rather than dropping business data.
- `place_of_supply` requires a separate state name and code from a trusted determination. Neither the billing state nor seller state establishes it. Never derive it from IP, email, language or phone. The supplied classification is checked against seller and explicit supply codes. The buyer's state may differ. Matching codes must have matching names ignoring case, and vice versa.

Synthetic input constraints use two-digit state codes 01–38, a six-digit SAC beginning with 99 and a 15-character seller GSTIN shaped as two digits, five uppercase letters, four digits, one letter, one nonzero alphanumeric entity character, Z and one alphanumeric check character. The first two digits must match the registered seller state. These are local syntax filters only. They do not check a GSTIN checksum, establish valid registration, confirm a state directory entry or establish the correct SAC or tax jurisdiction.

Missing or contradictory data raises Pydantic `ValidationError`. Future finalization should use sanitized field locations and reasons to request review before any number allocation. Avoid logging raw validation inputs, billing snapshots or customer details. This service writes no review status and cannot issue a document.

## Supported provisional arithmetic

Require `tax_inclusive=True`, `reverse_charge=False` and `rounding="total_tax_half_up_cgst_first"`. The explicit `domestic_taxable` regime requires a positive rate. For `intra_state` require matching seller and supply codes and an ordered pair of equally rated CGST then SGST. For `inter_state` require different codes and one IGST. Rates are percentages from 0 through 100 with at most six fractional places of precision. The component sum must equal the total. Nonnegative rate bounds are arithmetic limits only.

Zero requires `zero_rate_arithmetic` and zero-valued components. It establishes no exemption, legal zero-rating or document eligibility. The presentation projection rejects this regime. Reject unsupported combinations including exports, exempt classifications, reverse charge, exclusive pricing, unequal splits, additional levies and other component types.

Money and rates require finite Python Decimal inputs. Monetary values must be exactly representable in paise. Extra trailing zeros are harmless. The paid amount ranges from INR 0.01 to 99,999,999.99, matching the narrower purchase Numeric(10,2) limit within the invoice Numeric(18,2) limit. Coin counts are signed-bigint bounded, with positive purchases, nonnegative bonuses and an exact credited sum. An offer bonus requires the original price.

Let P be paid paise and R be the supplied percentage multiplied by 1,000,000. The denominator D is 100,000,000 + R.

1. Divide P × R by D with integer quotient q and remainder r.
2. Total tax in paise is q + 1 when 2 × r ≥ D and q otherwise. This rounds the combined inclusive tax once, with half-paise ties upward.
3. Taxable paise equal P minus total tax. IGST receives all the tax. In the equal-rate split SGST receives the integer half and CGST receives the remaining half including any odd paise. No separate rounding adjustment is created.
4. Preserve the original amount when supplied. Discount equals original minus paid. A missing original remains null and implies zero discount. Package and offer bonuses have no independent charge or additional tax base in this policy.

For a synthetic INR 499.00 payment at 18%, taxable value is 422.88 and total tax is 76.12. The split is 38.06 each, or 76.12 for IGST. A 0.04 payment at 18% produces 0.01 total tax, allocated to CGST first. These examples, including the tested 5%, 12%, 18% and 28% rates, do not select a production rate.

## Snapshot and presentation boundaries

Use the returned `FinancialResult` for taxable_amount, total_tax, paid_amount and total_amount. Preserve the source purchase fields and use `inputs.policy.version` for financial_policy_version. Both projections recompute the expected policy result before exporting it, including component allocation. Use the projections rather than trusting reconstructed models or unvalidated copies.

`jsonb_fields(result)` produces fresh JSON-compatible objects. Money uses fixed two-decimal strings, rates use six-decimal strings, counts are integers and flags are booleans. To compare deterministic text for identical inputs use `json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)`. JSONB object key order is immaterial.

| Column | Contents |
| --- | --- |
| seller_snapshot | Legal name, address lines, GSTIN and registered state |
| buyer_snapshot | Registration category, name, email, billing address and state |
| place_of_supply_snapshot | Explicit state name and code |
| tax_snapshot | Policy version, regime, supply, SAC, ordered rates, inclusion, reverse charge and rounding |
| line_items | One package, quantity one, description, SAC, coin breakdown, currency, original, paid, discount and taxable value |
| tax_components | Ordered name, rate and reconciled amount for each component |

`presentation_fields(result)` supplies only the financial and party subset for the existing InvoicePresentation. A future trusted caller must supply invoice number, issue and payment dates, payment reference and status, amount and tax in words, template version, branding version and document language. Amount-in-words generation and validation remain open. The current customer presentation cannot display registered business GSTIN data. No changes were made to templates or validation.

## Decisions before activation

Finance and Dev1 must approve the issuer and registration verification process, billing collection and retention, business buyer support, place-of-supply evidence and rules, SAC, rates and applicability dates, special regimes, pricing and bonus treatment, inclusive rounding and residual allocation, document eligibility and timing, wording, refund and credit-note policy, and policy version retention. Resolve these requirements before finalization or numbering. No production feature gate is enabled by this implementation.
