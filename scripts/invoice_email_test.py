"""Send one invoice's email to yourself and print exactly what Resend answers.

    python -m scripts.invoice_email_test --number EMT/26-27/0004 --to you@example.com

Builds the same email the worker sends (stored PDF attached, inline logo) and
sends it through the same code, with "[Test]" in the subject, to --to only.
The customer's delivery record is not touched. On failure it prints Resend's
status code, error name and message, which the worker stores only as a code.

--fresh renders a new PDF instead of reading the stored one (it isn't saved
anywhere), so the email can be tested even while the stored file is missing.
"""

import argparse
import sys
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import WalletInvoice, WalletInvoiceDocument
from app.services.email_service import EmailAttachment, EmailService
from app.services.wallet_invoice_email_service import render_payment_email
from app.services.wallet_invoice_presentation_service import build_invoice_presentation
from app.services.wallet_invoice_storage_factory import configured_invoice_storage
from app.services.wallet_invoice_storage_service import ArchiveMetadata, StorageNotFound


def _spy_on_resend(captured: dict) -> None:
    """Keep Resend's own exception, which the provider replaces with a safe one."""
    import resend

    original = resend.Emails.send

    def send(params, options=None):
        try:
            return original(params, options=options)
        except Exception as exc:
            captured["error"] = exc
            raise

    resend.Emails.send = send


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--number", required=True, help="Invoice number, e.g. EMT/26-27/0004.")
    parser.add_argument("--to", required=True, help="Your own address. The customer gets nothing.")
    parser.add_argument("--fresh", action="store_true",
                        help="Attach a newly rendered PDF instead of the stored one (nothing is saved).")
    args = parser.parse_args(argv)

    with SessionLocal() as db:
        invoice = db.scalar(select(WalletInvoice).where(WalletInvoice.invoice_number == args.number))
        if invoice is None:
            print(f"No invoice {args.number}.")
            return 1
        document = db.scalar(select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
        presentation = build_invoice_presentation(invoice)
        if args.fresh:
            from app.services.wallet_invoice_render_supervisor import render_invoice_pdf

            pdf = render_invoice_pdf(presentation).content
            checksum = sha256(pdf).hexdigest()
        elif document is None or document.status != "ready":
            print(f"The PDF of {args.number} isn't stored yet ({document.status if document else 'no document'}).")
            return 1
        else:
            try:
                pdf = configured_invoice_storage().read_verified(ArchiveMetadata(
                    document.object_key, document.sha256, document.size_bytes, document.mime_type))
            except StorageNotFound:
                print(f"The stored PDF of {args.number} is missing from storage. "
                      "Run scripts.repair_invoice_pdfs, or add --fresh to test the email now.")
                return 1
            checksum = document.sha256
    email = render_payment_email(presentation, archived_pdf=pdf, archived_sha256=checksum)
    print(f"Built the email: PDF {len(pdf)} bytes, logo {len(email.logo_png)} bytes, provider {settings.EMAIL_PROVIDER}.")

    captured: dict = {}
    if settings.EMAIL_PROVIDER == "resend":
        _spy_on_resend(captured)
    try:
        message_id = EmailService().send_email(
            args.to, f"[Test] {email.subject}", email.text, html_body=email.html,
            inline_logo=email.logo_png, inline_logo_cid=email.logo_cid,
            idempotency_key=f"wallet-invoice-email-test:{uuid4()}",
            attachments=(EmailAttachment(email.attachment_filename, pdf),),
        )
    except Exception as exc:  # noqa: BLE001 - report everything
        print(f"FAILED: {type(exc).__name__}: {exc}")
        detail = getattr(exc, "detail", None)
        if detail:
            print(f"  code stored by the worker: {detail}")
        raw = captured.get("error")
        if raw is not None:
            print(f"  Resend said: {type(raw).__name__} status={getattr(raw, 'code', None)} "
                  f"name={getattr(raw, 'error_type', None)} message={getattr(raw, 'message', raw)}")
            transport = raw.__context__
            if getattr(transport, "cause", None):
                print(f"  network error: {transport.cause}: {getattr(transport, 'text', '')}")
        return 2
    print(f"Sent. Resend email ID {message_id}. Check {args.to} and the Resend dashboard.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
