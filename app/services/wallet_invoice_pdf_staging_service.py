"""Lease-fenced insertion of temporary invoice PDF bytes."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import WalletInvoiceDocument, WalletInvoicePDFStaging


LEASE_SECONDS = 300
MAX_PDF_BYTES = 5 * 1024 * 1024


class PDFStagingError(RuntimeError):
    """A PDF cannot be staged under the current document lease."""


class PDFStagingDisabled(PDFStagingError):
    pass


@dataclass(frozen=True, slots=True)
class PDFDocumentClaim:
    document_id: uuid.UUID
    invoice_id: uuid.UUID
    lease_token: uuid.UUID
    lease_expires_at: datetime
    template_version: str


def _require_enabled() -> None:
    if not settings.WALLET_INVOICE_RENDER_ENABLED:
        raise PDFStagingDisabled("pdf_staging_disabled")


def checksum_matches(content: bytes, expected: str) -> bool:
    return (
        type(content) is bytes and type(expected) is str
        and compare_digest(sha256(content).hexdigest(), expected)
    )


def claim_pdf_document(
    db: Session, document_id: uuid.UUID, *, lease_seconds: int = LEASE_SECONDS
) -> PDFDocumentClaim:
    """Claim one document inside the caller's transaction."""
    _require_enabled()
    if type(document_id) is not uuid.UUID or type(lease_seconds) is not int or lease_seconds <= 0:
        raise PDFStagingError("invalid_pdf_claim")
    document = db.scalar(
        select(WalletInvoiceDocument)
        .where(WalletInvoiceDocument.id == document_id)
        .with_for_update()
    )
    if document is None or document.status not in ("pending", "failed"):
        raise PDFStagingError("document_not_claimable")
    token = uuid.uuid4()
    expires = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
    document.status = "processing"
    document.lease_token = token
    document.lease_expires_at = expires
    document.attempt_count += 1
    document.next_retry_at = None
    document.failure_code = None
    db.flush([document])
    return PDFDocumentClaim(
        document.id, document.invoice_id, token, expires, document.template_version or ""
    )


def stage_pdf_bytes(
    db: Session,
    claim: PDFDocumentClaim,
    content: bytes,
    *,
    template_version: str,
    renderer_version: str,
    generated_at: datetime,
) -> WalletInvoicePDFStaging:
    """Insert immutable PDF bytes while rechecking the exact current lease."""
    _require_enabled()
    if type(claim) is not PDFDocumentClaim or type(content) is not bytes:
        raise PDFStagingError("invalid_pdf_staging")
    if not 0 < len(content) <= MAX_PDF_BYTES or not content.startswith(b"%PDF-"):
        raise PDFStagingError("invalid_pdf_bytes")
    if type(generated_at) is not datetime or generated_at.utcoffset() is None:
        raise PDFStagingError("invalid_pdf_timestamp")
    document = db.scalar(
        select(WalletInvoiceDocument)
        .where(WalletInvoiceDocument.id == claim.document_id)
        .with_for_update()
    )
    now = datetime.now(timezone.utc)
    if (
        document is None
        or document.status != "processing"
        or document.lease_token != claim.lease_token
        or document.lease_expires_at is None
        or document.lease_expires_at <= now
        or document.template_version != template_version
    ):
        raise PDFStagingError("stale_pdf_claim")
    row = WalletInvoicePDFStaging(
        document_id=claim.document_id,
        lease_token=claim.lease_token,
        content=content,
        sha256=sha256(content).hexdigest(),
        size_bytes=len(content),
        template_version=template_version,
        renderer_version=renderer_version,
        generated_at=generated_at,
    )
    db.add(row)
    db.flush([row])
    return row
