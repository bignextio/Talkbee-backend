# Trusted invoice inputs

The current `users` table stores identity name and email, but not a customer
billing address or billing state. `coin_packages` stores package description
and price, while `coin_purchases` stores the settled payment and coin snapshot.

The application currently has no authoritative seller legal configuration,
GSTIN registration record, approved tax policy, issuer scope/series, or
customer billing profile. The trusted resolver therefore returns `None` and
the existing issuance worker keeps the invoice in `review_required` rather
than fabricating legal or tax information.

Before enabling issuance, provide an approved business-configuration provider
and a customer billing-profile source, then validate them through the existing
`FinancialInputs`, `FinancialPolicy`, `Seller`, `Buyer`, and `NumberingPolicy`
schemas. Do not enable the feature flags until those sources are present and
covered by isolated PostgreSQL tests.
