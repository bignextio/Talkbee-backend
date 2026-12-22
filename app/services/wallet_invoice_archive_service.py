"""Lease-safe promotion of a rendered PDF from staging to private storage."""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WalletInvoiceDocument, WalletInvoicePDFStaging
from app.services.wallet_invoice_storage_service import (
    ArchiveMetadata, PrivateInvoiceStorage,
    generate_object_key, validate_pdf,
)


class InvoiceArchiveError(RuntimeError):
    """The archive could not be verified or the worker lost its lease."""


def archive_staged_pdf(
    db: Session,
    document_id: UUID,
    storage: PrivateInvoiceStorage,
) -> ArchiveMetadata:
    """Promote one staged PDF. Caller owns commit/rollback.

    The document is locked before its staging row. Storage is verified before
    the ready transition, and staging is deleted only after that transition
    flushes successfully. Any exception leaves the transaction for rollback.
    """
    if type(document_id) is not UUID or storage is None:
        raise InvoiceArchiveError("invalid_archive_request")

    document = db.scalar(select(WalletInvoiceDocument).where(
        WalletInvoiceDocument.id == document_id,
    ).with_for_update())
    if document is None:
        raise InvoiceArchiveError("missing_document")
    if document.status != "processing" or document.lease_token is None:
        raise InvoiceArchiveError("document_not_owned")

    staged = db.scalar(select(WalletInvoicePDFStaging).where(
        WalletInvoicePDFStaging.document_id == document.id,
    ).with_for_update())
    if staged is None or staged.lease_token != document.lease_token:
        raise InvoiceArchiveError("staging_lease_mismatch")

    validate_pdf(staged.content, expected_sha256=staged.sha256, expected_size=staged.size_bytes)
    metadata = ArchiveMetadata(
        object_key=generate_object_key(document.invoice_id, document.id),
        sha256=staged.sha256,
        size_bytes=staged.size_bytes,
    )
    try:
        storage.put_if_absent(metadata, staged.content)
        verified = storage.read_verified(metadata)
    except Exception as exc:
        raise InvoiceArchiveError("storage_verification_failed") from exc
    if verified != staged.content:
        raise InvoiceArchiveError("storage_content_mismatch")

    now = datetime.now(timezone.utc)
    document.object_key = metadata.object_key
    document.sha256 = metadata.sha256
    document.size_bytes = metadata.size_bytes
    document.mime_type = metadata.mime_type
    document.template_version = staged.template_version
    document.renderer_version = staged.renderer_version
    document.generated_at = staged.generated_at
    document.status = "ready"
    document.lease_token = None
    document.lease_expires_at = None
    document.next_retry_at = None
    document.failure_code = None
    document.updated_at = now
    db.flush([document])

    db.delete(staged)
    db.flush([staged])
    return metadata
