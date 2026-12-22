# Wallet invoice permanent storage

The application uses `WALLET_INVOICE_STORAGE_PROVIDER` as a provider-neutral
selection boundary. The safe default is `none`, which makes archive and
download operations fail closed. No cloud credentials are required by the
application core.

For isolated Linux development only, select the private filesystem adapter:

```text
WALLET_INVOICE_STORAGE_PROVIDER=local
WALLET_INVOICE_STORAGE_ROOT=/var/lib/emotalker/invoices
```

The root and every generated object directory must be owned by the service
user with mode `0700`. The adapter uses descriptor-relative operations,
no-follow protections, atomic creation, and read-back checksum verification.
It is not a production cloud adapter and is intentionally unavailable on
Windows.

A future S3-compatible or managed-storage adapter should implement
`PrivateInvoiceStorage`, preserve conditional create semantics, verify the
persisted bytes before success, and raise the existing storage exceptions.
Cloud credentials and bucket policy belong in deployment configuration, not
invoice business logic.
