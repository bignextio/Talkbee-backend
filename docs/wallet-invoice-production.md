# Wallet invoices in production

Every paid coin purchase gets a GST tax invoice from FINZO SERVICE PRIVATE
LIMITED, emailed to the buyer as a PDF and downloadable in the app and the
admin panel.

## What is issued

| | |
|---|---|
| Seller | FINZO SERVICE PRIVATE LIMITED, GSTIN 32AAGCF6888G1ZC, Perumbavoor, Ernakulam, Kerala 683556 (GST REG-06 of 04/12/2025) |
| Number | `EMT/26-27/0001`: series EMT, Indian financial year, running counter per year |
| Item | "EmoTalker coins - <package name>", SAC 998439, quantity 1 |
| Tax | 18% GST inside the price: CGST 9% + SGST 9% |
| Place of supply | Kerala (32) |
| Buyer | App user's name (email if no name) and email, unregistered |

The values live in `app/services/wallet_invoice_business_config.py` under
policy version `finzo.gst18.v1`. Issued invoices keep their own copy. To change
any of them, add a new policy version; never edit an existing one.

Why intra-state: buyers are unregistered and no address is collected, so under
IGST Act s.12(2)(b)(ii) the place of supply is the supplier's location. GST
Rule 46(e) requires an unregistered buyer's address only from a taxable value of
Rs 50,000; purchases of Rs 50,000 or more go to `review_required` instead.
Bonus coins are free; tax is on the amount paid. Have the company's accountant
confirm the SAC and this treatment.

## Flow

1. Payment verified → invoice intent + `wallet.invoice.issue` outbox event.
2. Issue stage: number, tax and seller/buyer snapshot; PDF document queued.
3. Render stage: PDF rendered, stored privately, email queued.
4. Email stage: PDF emailed through the configured email provider.

`python -m app.workers.wallet_invoice_workers` runs stages 2-4. The Dockerfile
starts it with the other workers.

## Coolify settings

Environment variables (restart after changing):

```text
WALLET_INVOICE_ISSUANCE_ENABLED=true
WALLET_INVOICE_RENDER_ENABLED=true
WALLET_INVOICE_EMAIL_ENABLED=true
WALLET_INVOICE_DOWNLOAD_ENABLED=true
WALLET_INVOICE_STORAGE_PROVIDER=local
WALLET_INVOICE_STORAGE_ROOT=/var/lib/emotalker/invoices
```

Add a **persistent volume** mounted at `/var/lib/emotalker/invoices`. Without
it every redeploy deletes the stored PDFs, and downloads of older invoices then
return 404. Back the volume up: these are tax records (keep at least 8 years).
The container creates the folder with mode 0700 on start.
`scripts.invoice_status` reports the storage check as FAIL while the folder is
not on its own volume.

### If PDFs were lost (volume added late)

```bash
python -m scripts.repair_invoice_pdfs           # list stored PDFs whose file is gone
python -m scripts.repair_invoice_pdfs --apply   # render worker rebuilds them
```

Add the volume and redeploy first. The invoices themselves don't change; each
PDF is rendered again from the issued invoice and stored at the same path, and
each repair is recorded in `wallet_invoice_archive_repairs`. When
`invoice_status` shows the PDF as ready again, re-queue any stuck email with
`--requeue` (an email can't be re-queued while its PDF is being rebuilt).

Email uses the existing provider settings (`EMAIL_PROVIDER`, `RESEND_*` or
`SMTP_*`), the same ones account-deletion emails use.

Turn invoices on only in production. A staging server with these flags would
issue real numbered invoices under FINZO's GSTIN.

## When an email doesn't arrive

```bash
python -m scripts.invoice_status            # switches, storage, email, renderer, latest purchases
python -m scripts.invoice_status --retry-unsent
```

The worker logs one line per pass, such as `Invoice email pass: accepted=1` or
`Invoice render pass: retry(StorageUnavailable)=1`. Emails that fail before the
provider is called (email off or misconfigured, PDF unreadable) are retried
after 1, 5, 15 and then 60 minutes. A failure during sending is marked
`delivery_unknown` and not retried automatically, so a customer never gets the
same invoice twice; check the provider's dashboard before re-queuing it.

The failure code names Resend's answer, for example `resend_422_invalid_attachment`,
`resend_network_connectionerror` or `resend_500_application_error`. To see the
full message, send one invoice's email to yourself:

```bash
python -m scripts.invoice_email_test --number EMT/26-27/0004 --to you@example.com
python -m scripts.invoice_email_test --number EMT/26-27/0004 --to you@example.com --fresh  # PDF file missing
```

Once the Resend log confirms a stuck email was never sent, re-queue it with
`python -m scripts.invoice_status --requeue <delivery id>`.

## Purchases made before invoicing was on

```bash
python -m scripts.backfill_wallet_invoices --since 2026-12-01          # list
python -m scripts.backfill_wallet_invoices --since 2026-12-01 --apply  # queue
```

Run it inside the backend container after the flags are on. Re-running is safe.

## Not covered yet

- `review_required` invoices (Rs 50,000+, or a user whose email can't be
  validated) have no retry or resolve tool; they stay visible in the admin panel.
- PDFs are on the server's disk. A cloud adapter (for example Cloudflare R2) can
  replace it through `PrivateInvoiceStorage`.
- The renderer runs in the API container, not the separate locked-down slot
  `wallet_invoice_render_supervisor.py` recommends.
- Refunds do not produce credit notes.
