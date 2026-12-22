"""Show where coin-purchase invoices and their emails are, and why they stopped.

    python -m scripts.invoice_status                 # setup checks + latest 10 purchases
    python -m scripts.invoice_status --limit 30
    python -m scripts.invoice_status --retry-unsent  # re-queue emails stuck before sending
    python -m scripts.invoice_status --requeue <delivery id> [...]  # after checking Resend

Sends nothing and prints no customer names or email addresses. Run it inside the
backend container so it sees the same settings as the workers.

--retry-unsent re-queues only deliveries marked delivery_unknown by an error that
happens before the email provider is called (email switched off or misconfigured,
PDF missing from storage), so none of them can have been sent. Each one is
recorded in the email reconciliation audit table.
"""

import argparse
import os
from uuid import UUID

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import CoinPurchase, WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery

# failure_code values (lower-cased exception names) that only occur before sending.
UNSENT_CODES = frozenset({
    "emaildisablederror", "emailconfigurationerror", "storageunavailable", "storagenotfound",
    "invalidobjectkey", "storageintegrityerror", "invalidinvoicepresentation",
    "resend_network_connecttimeout", "resend_network_sslerror",
})


def _check(label: str, func) -> None:
    try:
        detail = func()
        print(f"  ok    {label}{f': {detail}' if detail else ''}")
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        print(f"  FAIL  {label}: {type(exc).__name__}: {exc}")


def _storage():
    from app.services.wallet_invoice_storage_factory import configured_invoice_storage

    configured_invoice_storage()
    where = f"{settings.WALLET_INVOICE_STORAGE_PROVIDER} at {settings.WALLET_INVOICE_STORAGE_ROOT}"
    if settings.WALLET_INVOICE_STORAGE_PROVIDER == "local" and not separate_volume(settings.WALLET_INVOICE_STORAGE_ROOT):
        raise RuntimeError(f"{where} is inside the container, not on a persistent volume: "
                           "every stored PDF is lost on the next deploy")
    return where


def separate_volume(root) -> bool:
    """A mounted volume sits on a different device than the container's own filesystem."""
    return os.stat(root).st_dev != os.stat("/").st_dev


def _email():
    from app.services.email_service import EmailService, is_email_provider_enabled

    if settings.EMAIL_PROVIDER == "resend":
        from app.services.resend_email_provider import ResendEmailProvider

        ResendEmailProvider(settings).validate_configuration()
        sender = settings.RESEND_FROM_EMAIL
    else:
        EmailService(settings)._validate_configuration()
        sender = settings.SMTP_FROM_EMAIL
    if not is_email_provider_enabled(settings):
        raise RuntimeError(f"{settings.EMAIL_PROVIDER} is switched off")
    return f"{settings.EMAIL_PROVIDER}, from {sender}"


def _renderer():
    from app.services import wallet_invoice_pdf_service as pdf

    pdf._renderer()
    return "WeasyPrint and Pillow importable"


def setup() -> None:
    print("Switches:")
    for flag in ("ISSUANCE", "RENDER", "EMAIL", "DOWNLOAD"):
        value = getattr(settings, f"WALLET_INVOICE_{flag}_ENABLED")
        print(f"  {'on ' if value else 'OFF'}   WALLET_INVOICE_{flag}_ENABLED")
    print("Checks:")
    _check("PDF storage", _storage)
    _check("email provider", _email)
    _check("PDF renderer", _renderer)


def latest(limit: int) -> None:
    with SessionLocal() as db:
        rows = db.execute(
            select(CoinPurchase, WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery)
            .outerjoin(WalletInvoice, WalletInvoice.purchase_id == CoinPurchase.id)
            .outerjoin(WalletInvoiceDocument, WalletInvoiceDocument.invoice_id == WalletInvoice.id)
            .outerjoin(WalletInvoiceEmailDelivery, WalletInvoiceEmailDelivery.invoice_id == WalletInvoice.id)
            .where(CoinPurchase.payment_status == "paid")
            .order_by(CoinPurchase.paid_at.desc())
            .limit(limit)
        ).all()
    try:
        from app.services.wallet_invoice_storage_factory import configured_invoice_storage

        storage = configured_invoice_storage()
    except Exception:  # noqa: BLE001 - already reported by the storage check
        storage = None
    print(f"Latest {len(rows)} paid purchase(s):")
    print(f"  {'paid at (UTC)':<17} {'amount':>9}  {'invoice':<15} {'number':<15} {'pdf':<20} email")
    for purchase, invoice, document, delivery in rows:
        pdf = "-" if document is None else document.status + (f"({document.failure_code})" if document.failure_code else "")
        if document is not None and document.status == "ready" and storage is not None and file_lost(storage, document):
            pdf = "ready, FILE MISSING"
        if delivery is None:
            mail = "-"
        else:
            mail = delivery.status + (f"({delivery.failure_code})" if delivery.failure_code else "")
            if delivery.status in ("delivery_unknown", "failed"):
                mail += f" id {delivery.id}"
            if delivery.status == "retry_scheduled":
                mail += f" next {delivery.next_retry_at:%H:%M}"
        print(f"  {purchase.paid_at:%Y-%m-%d %H:%M} {purchase.amount:>9}  "
              f"{invoice.status if invoice else 'NO INVOICE':<15} {(invoice.invoice_number if invoice else None) or '-':<15} "
              f"{pdf:<20} {mail}")
    print("""
Reading it:
  NO INVOICE        issuance was off when paid -> scripts.backfill_wallet_invoices
  review_required   not issued automatically (Rs 50,000+ or invalid email)
  pdf pending       render stage hasn't run: WALLET_INVOICE_RENDER_ENABLED, worker logs
  pdf failed(...)   render or storage error, retried every minute
  FILE MISSING      the stored PDF is gone (no persistent volume?) -> scripts.repair_invoice_pdfs
  email -           PDF not stored yet, so no email queued
  delivery_unknown  sending was attempted; check the email provider, or --retry-unsent""")


def file_lost(storage, document) -> bool:
    from app.services.wallet_invoice_storage_service import ArchiveMetadata
    from scripts.repair_invoice_pdfs import LOST

    try:
        storage.read_verified(ArchiveMetadata(document.object_key, document.sha256, document.size_bytes))
    except LOST:
        return True
    except Exception:  # noqa: BLE001 - storage itself is down; the check above says so
        return False
    return False


def retry_unsent() -> None:
    from app.services.wallet_invoice_email_reconciliation_service import reconcile_email_delivery

    with SessionLocal() as db:
        stuck = db.execute(select(WalletInvoiceEmailDelivery.id, WalletInvoiceEmailDelivery.invoice_id,
                                  WalletInvoiceEmailDelivery.failure_code)
                           .where(WalletInvoiceEmailDelivery.status == "delivery_unknown")).all()
    retried = 0
    for delivery_id, invoice_id, code in stuck:
        if code not in UNSENT_CODES:
            print(f"  left {delivery_id}: {code} may have reached the provider; check it there")
            continue
        reconcile_email_delivery(
            invoice_id=invoice_id, delivery_id=delivery_id, operator_identity="scripts.invoice_status",
            outcome="confirmed_non_submission", reason="Failed before the email provider was called",
            evidence=f"failure_code={code}",
        )
        retried += 1
    print(f"Re-queued {retried} of {len(stuck)} stuck email(s).")


def requeue(ids) -> None:
    """Send again after the operator checked Resend's log shows no such email."""
    from app.services.wallet_invoice_email_reconciliation_service import reconcile_email_delivery

    with SessionLocal() as db, db.begin():
        rows = {row.id: row for row in db.scalars(select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.id.in_(ids)).with_for_update())}
        for delivery_id in ids:
            row = rows.get(delivery_id)
            if row is not None and row.status == "failed":
                row.status, row.failure_code = "pending", None
                print(f"  re-queued failed {delivery_id}")
    for delivery_id in ids:
        row = rows.get(delivery_id)
        if row is None:
            print(f"  no delivery {delivery_id}")
        elif row.status == "delivery_unknown":
            reconcile_email_delivery(
                invoice_id=row.invoice_id, delivery_id=delivery_id, operator_identity="scripts.invoice_status",
                outcome="confirmed_non_submission", reason="Operator checked the Resend log: not sent",
                evidence=f"failure_code={row.failure_code}",
            )
            print(f"  re-queued unknown {delivery_id}")
        elif row.status not in ("failed", "pending"):
            print(f"  left {delivery_id}: {row.status}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--retry-unsent", action="store_true")
    parser.add_argument("--requeue", nargs="+", type=UUID, metavar="DELIVERY_ID",
                        help="Send these again. Only after Resend's log shows they were not sent.")
    args = parser.parse_args(argv)
    setup()
    print()
    if args.requeue:
        requeue(args.requeue)
        print()
    if args.retry_unsent:
        retry_unsent()
        print()
    latest(args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
