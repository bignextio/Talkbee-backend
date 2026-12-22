"""Find stored invoice PDFs whose file is gone and have the render worker rebuild them.

    python -m scripts.repair_invoice_pdfs            # dry run: list ready PDFs missing from storage
    python -m scripts.repair_invoice_pdfs --apply    # send those back to the render worker

Run it inside the backend container, after the invoice storage folder is on a
persistent volume (otherwise the rebuilt files are lost again on the next deploy).

The invoice itself (number, amounts, buyer) is not touched: only its PDF is
rendered again from the issued invoice and stored at the same path. Each repair
is recorded in wallet_invoice_archive_repairs. Existing email deliveries are kept,
so no second email is queued; re-queue stuck ones with scripts.invoice_status
--requeue once the PDF shows ready again (usually within a minute).
"""

import argparse

from sqlalchemy import select, text

from app.core.database import SessionLocal
from app.models import WalletInvoice, WalletInvoiceDocument
from app.services.wallet_invoice_storage_factory import configured_invoice_storage
from app.services.wallet_invoice_storage_service import (
    ArchiveMetadata, InvalidPDF, StorageIntegrityError, StorageNotFound,
)

LOST = (StorageNotFound, StorageIntegrityError, InvalidPDF)
OPERATOR = "scripts.repair_invoice_pdfs"


def _problem(storage, document) -> str | None:
    """Why this ready document's file can't be served, or None if it's fine.

    StorageUnavailable (storage itself broken) is not caught: repairing then
    would only fail again, so the script stops instead.
    """
    try:
        storage.read_verified(ArchiveMetadata(
            object_key=document.object_key, sha256=document.sha256, size_bytes=document.size_bytes,
        ))
    except LOST as exc:
        return type(exc).__name__.lower()
    return None


def find_lost(db, storage):
    rows = db.execute(
        select(WalletInvoiceDocument, WalletInvoice.invoice_number)
        .join(WalletInvoice, WalletInvoice.id == WalletInvoiceDocument.invoice_id)
        .where(WalletInvoiceDocument.status == "ready")
        .order_by(WalletInvoice.invoice_number)
    ).all()
    return [(doc, number, problem) for doc, number in rows if (problem := _problem(storage, doc))]


def send_back(db, storage, document_id) -> bool:
    """Move one ready document with a lost file back to failed, due now. Caller commits."""
    document = db.scalar(select(WalletInvoiceDocument).where(
        WalletInvoiceDocument.id == document_id).with_for_update())
    if document is None or document.status != "ready":
        return False
    problem = _problem(storage, document)
    if problem is None:
        return False
    db.execute(text("SELECT set_config('app.wallet_invoice_archive_repair', :id, true)"),
               {"id": str(document.id)})
    db.execute(text(
        "INSERT INTO wallet_invoice_archive_repairs "
        "(document_id, invoice_id, lost_object_key, lost_sha256, reason, operator_identity) "
        "VALUES (:document_id, :invoice_id, :key, :sha, :reason, :operator)"
    ), {"document_id": document.id, "invoice_id": document.invoice_id, "key": document.object_key,
        "sha": document.sha256, "reason": problem, "operator": OPERATOR})
    db.execute(text(
        "UPDATE wallet_invoice_documents SET status = 'failed', failure_code = 'archive_missing', "
        "next_retry_at = now(), updated_at = now() WHERE id = :id"
    ), {"id": document.id})
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Send them to the render worker (default: list only)")
    args = parser.parse_args(argv)

    storage = configured_invoice_storage()
    with SessionLocal() as db:
        lost = find_lost(db, storage)
    if not lost:
        print("Every stored invoice PDF is present and intact.")
        return 0
    print(f"{len(lost)} stored invoice PDF(s) missing or damaged:")
    for document, number, problem in lost:
        print(f"  {number:<15} {problem:<22} document {document.id}")
    if not args.apply:
        print("\nDry run. Add --apply to have the render worker rebuild them.")
        return 0

    repaired = 0
    for document, number, _ in lost:
        with SessionLocal() as db, db.begin():
            if send_back(db, storage, document.id):
                repaired += 1
                print(f"  queued {number}")
    print(f"\nQueued {repaired} for re-render. Check with: python -m scripts.invoice_status")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
