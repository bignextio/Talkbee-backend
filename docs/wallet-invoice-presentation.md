# Historical wallet invoice presentation

`build_invoice_presentation(invoice: WalletInvoice) -> InvoicePresentation` is an
internal projection of an issued record. The caller must authorize access and
supply a trusted, fully loaded invoice. Load fresh persisted values before
detaching or expiring the instance. The builder checks SQLAlchemy's unloaded
attribute set before reading columns. It never obtains a session, follows a
relationship, reads the current purchase, or renders a document.

## Field sources

| Presentation field | Source on WalletInvoice |
| --- | --- |
| invoice_number | invoice_number, checked against the visible v1 series, period and positive counter format |
| issue_date, payment_date | issued_at, paid_at converted separately to calendar dates in Asia/Kolkata |
| payment_reference | payment_reference under the original Razorpay payment ID contract |
| payment_status | paid, guaranteed at the original verified issuance |
| currency | currency, restricted to INR |
| seller.legal_name, address, gstin, state.name and state.code | corresponding seller_snapshot fields |
| customer.name, email, billing_address, billing_state.name and billing_state.code | corresponding buyer_snapshot fields, unregistered buyers only |
| place_of_supply.name and code | place_of_supply_snapshot |
| reverse_charge | tax_snapshot.reverse_charge |
| package_description, sac, package_quantity | corresponding line_items[0] fields |
| purchased_coins, package_bonus_coins, offer_bonus_coins, total_credited_coins | same-named columns reconciled against line_items[0] |
| original_amount | original_amount, including explicit null for standard purchases |
| discount_amount | line_items[0].discount_amount as exact Decimal |
| taxable_value | taxable_amount |
| tax_components | tax_components in stored order, with name, rate and amount |
| total_tax, total_amount_paid | total_tax, total_amount reconciled with paid_amount |
| amount_in_words, tax_amount_in_words | amount_to_words_inr applied to total_amount and total_tax respectively |
| template_version | template_version |
| branding_version, document_language | fixed v1 template contract, v1 and en |

The invoice has no independent branding or language columns. The v1 customer
schema has no GSTIN. A registered buyer needs a separately approved contract.
A refund leaves this historical paid presentation intact. Refund documents
and credit notes need their own policy.

## Validation and limitations

The builder requires the issued state, sequence identity, an aware payment
instant no later than issuance, and the April–March period of issuance.
It checks the visible number without allocating or reading the sequence.
Finalization retains the database checks for purchase, issue event, document,
sequence ownership and counter. The builder cannot authenticate an arbitrary
object or detect a coordinated rewrite of all historical inputs.

The shared finalization validator reconstructs financial inputs from the stored
policy, seller, buyer, place and purchase fields. It compares the canonical
projection with all six JSONB columns, scalar totals and financial policy
version. It preserves JSON boolean versus integer distinctions. Arithmetic
checks include supply, component ordering, exact rates and residual paise.
The builder uses the stored amounts after comparison. The sole verified policy
identifier is test.v1. Add production identifiers only after approval and
historical compatibility tests. Never substitute a current policy.

InvalidInvoicePresentation exposes only invoice_fields_unavailable or
invalid_issued_invoice. Do not log the source invoice or resulting presentation
because both contain personal billing information. The result contains frozen
nested models and tuples. Email and PDF processing, asset approval, authorization
and storage remain separate responsibilities.
