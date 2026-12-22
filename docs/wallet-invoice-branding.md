# Emotalker wallet invoice branding and rendering

## Implementation status

The v1 PDF invoice and payment success email branding implementation
has completed local visual verification and native Linux regression
testing on 18 December 2026.

This document describes the rendering layer, not production activation.
Invoice issuance, rendering, email delivery and download feature flags
remain disabled in the verified local configuration.

## Rendering architecture

Historical issued invoice snapshots are converted into a validated
InvoicePresentation by the presentation service.

The PDF rendering pipeline uses Jinja2, HTML, CSS and WeasyPrint 70.0.
PDF generation does not depend on live customer or package records.

Relevant implementation components:

- app/services/wallet_invoice_presentation_service.py
- app/services/wallet_invoice_pdf_service.py
- app/services/wallet_invoice_amount_words.py
- app/templates/invoices/v1/invoice.html
- app/templates/invoices/v1/invoice.css
- app/static/branding/v1/emotalker-logo.png

The current presentation contract uses template version v1,
branding version v1 and document language en.

## Approved branding asset

The approved Emotalker horizontal logo is used in both the PDF
invoice and payment success email.

Asset: app/static/branding/v1/emotalker-logo.png

Format: transparent PNG
Dimensions: 2334 x 400 pixels
Size: 204912 bytes

SHA256:
632C628328D88E721056180F6877617F8EC00516171F4301D42A6FE1CF4B6916

The PDF uses a dark purple logo background to preserve the visibility
of the light-colored lettering.

The email uses a centered logo and dark purple branded layout.

No unauthorized signature image is included.

## PDF invoice design

The A4 invoice includes:

- Emotalker branding and tax invoice heading.
- Seller identity and registration details.
- Invoice number, issue date and payment reference.
- Customer and billing information.
- Purchased coins, package bonuses and applicable offer bonuses.
- Original price, discount and paid amount where applicable.
- Taxable value and applicable GST components.
- Total amount and INR amount in words.
- Payment confirmation and authorization section.

Financial information comes from validated historical snapshots.
The renderer must not recalculate prices using current package data.

## Pagination

Standard invoices are designed to fit on one A4 page.

Long customer details may flow across multiple pages.
The GST summary is kept together wherever supported by the layout.

Extended seller details use a vertically stacked seller and invoice
metadata layout when either of these conditions is met:

- Seller legal name exceeds 100 characters.
- Joined seller address exceeds 400 characters.

These are presentation heuristics, not financial validation limits.

Continuation pages display the invoice number and current page
number relative to the total page count.

The first page does not display the continuation footer.

Verified synthetic fixtures:

| Scenario | Pages |
| --- | ---: |
| Standard intra-state invoice | 1 |
| Discounted inter-state invoice | 1 |
| Maximum purchase amount | 1 |
| Long customer details | 2 |
| Combined long seller and customer details | 3 |

These exact page counts apply to the regression fixtures and are
not a guarantee for every possible valid invoice.

In the combined long-content fixture, invoice metadata appears
after the extended seller details on the second page.

The renderer enforces a maximum of 10 pages and 5 MiB per PDF.

## Payment success email

The branded email includes:

- Centered Emotalker logo.
- Payment success confirmation.
- Customer greeting.
- Purchased coins and applicable bonus breakdown.
- Total credited coins.
- Amount paid.
- Invoice number and date.
- PDF attachment information.

The logo is embedded using an inline content identifier.

Email rendering verifies the supplied archived PDF checksum.
The attachment must contain the exact archived PDF bytes rather
than a newly generated replacement document.

Email template rendering does not itself send an email.

Actual transport integration, provider attachment support,
delivery tracking and retry handling remain separate work.

## Rendering security

The implementation uses validated presentation data and escaped
template values.

Rendering resources are restricted to approved local assets.
Unapproved remote resources, arbitrary local file access and
unsupported resource references are rejected.

PDF output is subject to size, page-count and integrity checks.

The rendering supervisor provides bounded subprocess execution,
timeout handling and response validation.

Subprocess supervision alone does not provide complete operating
system or network isolation. Production deployment must establish
the required isolation separately.

## Regression verification

Native Linux verification used the existing isolated dependency
container with Python 3.11.18 and pytest 9.2.0.

Final regression results:

| Metric | Result |
| --- | ---: |
| Selected test files | 8 |
| Tests collected | 335 |
| Tests passed | 335 |
| Failures | 0 |
| Errors | 0 |
| Skips | 0 |
| Pytest duration | 55.96 seconds |
| Container exit code | 0 |

The regression includes amount wording, branding, email templates,
PDF rendering, historical presentation, rendering supervision,
timeouts and HTML/CSS template security.

Permanent branding regression tests are located in:

tests/test_wallet_invoice_branding_integration.py

These tests verify the approved asset checksum, exact fixture
pagination, continuation footers, grouped GST summary, applicable
tax labels and PDF attachment integrity.

Rendered-layout assertions use WeasyPrint internal page-box
objects before PDF serialization. This interface is version
dependent and is confined to tests.

Independent automated extraction of final PDF text is not
implemented. Final generated PDF previews were visually inspected.

The email preview was inspected in a browser. This does not
establish Gmail, Outlook or mobile email-client compatibility.

## Production requirements

The following remain required before production activation:

- Finance-approved seller identity, GST registration, SAC and tax policy.
- Trusted customer billing information and place-of-supply collection.
- Approved authorization or signature policy.
- Private PDF storage and durable archive worker.
- Email transport, attachments and delivery worker.
- Email-client compatibility verification.
- Authenticated, owner-scoped invoice download APIs.
- Production Docker packaging and runtime isolation verification.
- Integration with the existing Razorpay settlement workflow.
- Full backend regression and deployment review.

The current synthetic financial fixtures do not establish
production GST compliance.

The final branding regression excludes PostgreSQL integration
tests, real payment requests and actual email delivery.

All four invoice feature flags must remain disabled until the
appropriate deployment prerequisites and approvals are satisfied.

Dev1 approval is required before merging into develop.

## Related documentation

- [Historical invoice presentation](wallet-invoice-presentation.md)
- [INR amount wording](wallet-invoice-amount-words.md)
- [Financial policy](wallet-invoice-financial-policy.md)
- [Invoice finalization](wallet-invoice-finalization.md)
- [Invoice issuance worker](wallet-invoice-issuance-worker.md)
- [Payment verification](wallet-payment-verification.md)
