# Trusted invoice inputs

`app/services/wallet_invoice_trusted_resolver.py` turns an invoice intent into
the inputs for issuance:

- Purchase: the settled `coin_purchases` row. It must be paid through Razorpay
  in INR, with a payment ID and payment time, owned by the invoice's user.
- Seller, tax policy, place of supply and numbering:
  `app/services/wallet_invoice_business_config.py` (FINZO SERVICE PRIVATE
  LIMITED, 18% GST, series EMT).
- Buyer: the user's name (their email if no name is set) and email, as an
  unregistered customer with no billing address.

It returns `None`, and the issuance worker marks the invoice
`review_required`, when the purchase isn't paid, belongs to someone else, is
Rs 50,000 or more (GST Rule 46(e) then requires the buyer's address), or the
user's email fails validation.

`production_resolver(identity)` is the worker entry point and opens its own
read-only session. See [wallet-invoice-production.md](wallet-invoice-production.md)
for the deployment settings.
