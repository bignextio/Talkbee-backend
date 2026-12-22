"""Bounded invoice render/archive worker for a separate deployment slot."""

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
import signal
import threading
from uuid import UUID

from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import WalletInvoice, WalletInvoiceDocument
from app.services.wallet_invoice_archive_service import archive_staged_pdf
from app.services.wallet_invoice_pdf_staging_service import (
    PDFDocumentClaim, claim_pdf_document, stage_pdf_bytes,
)
from app.services.wallet_invoice_presentation_service import build_invoice_presentation
from app.services.wallet_invoice_render_supervisor import render_invoice_pdf
from app.services.wallet_invoice_storage_factory import configured_invoice_storage

MAX_BATCH = 4
RETRY_SECONDS = 60


@dataclass(frozen=True, slots=True)
class RenderResult:
    document_id: UUID
    status: str
    error: str | None = None


def claim_batch(limit: int = 1) -> tuple[PDFDocumentClaim, ...]:
    if not settings.WALLET_INVOICE_RENDER_ENABLED:
        return ()
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid_render_batch_size")
    claims = []
    with SessionLocal() as db, db.begin():
        now = datetime.now(timezone.utc)
        ids = db.scalars(select(WalletInvoiceDocument.id).where(
            or_(WalletInvoiceDocument.status == "pending",
                (WalletInvoiceDocument.status == "failed")
                & (WalletInvoiceDocument.next_retry_at <= now)),
        ).order_by(WalletInvoiceDocument.created_at, WalletInvoiceDocument.id)
        .with_for_update(skip_locked=True).limit(limit)).all()
        for document_id in ids:
            claims.append(claim_pdf_document(db, document_id))
    return tuple(claims)


def _record_failure(claim: PDFDocumentClaim, code: str) -> None:
    with SessionLocal() as db, db.begin():
        document = db.scalar(select(WalletInvoiceDocument).where(
            WalletInvoiceDocument.id == claim.document_id,
            WalletInvoiceDocument.status == "processing",
            WalletInvoiceDocument.lease_token == claim.lease_token,
        ).with_for_update())
        if document is None:
            return
        document.status = "failed"
        document.failure_code = code[:64]
        document.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=RETRY_SECONDS)
        document.lease_token = None
        document.lease_expires_at = None


def process_claim(claim: PDFDocumentClaim) -> RenderResult:
    if not settings.WALLET_INVOICE_RENDER_ENABLED:
        return RenderResult(claim.document_id, "disabled")
    try:
        with SessionLocal() as db, db.begin():
            invoice = db.get(WalletInvoice, claim.invoice_id)
            document = db.scalar(select(WalletInvoiceDocument).where(
                WalletInvoiceDocument.id == claim.document_id,
                WalletInvoiceDocument.status == "processing",
                WalletInvoiceDocument.lease_token == claim.lease_token,
            ).with_for_update())
            if invoice is None or document is None:
                return RenderResult(claim.document_id, "stale")
            presentation = build_invoice_presentation(invoice)
            rendered = render_invoice_pdf(presentation)
            stage_pdf_bytes(db, claim, rendered.content,
                            template_version=presentation.template_version,
                            renderer_version="supervisor-v1",
                            generated_at=datetime.now(timezone.utc))
            archive_staged_pdf(db, claim.document_id, configured_invoice_storage())
        return RenderResult(claim.document_id, "ready")
    except Exception as exc:
        _record_failure(claim, type(exc).__name__.lower().replace(" ", "_")[:64])
        return RenderResult(claim.document_id, "retry", type(exc).__name__)


def run_once(limit: int = 1) -> tuple[RenderResult, ...]:
    return tuple(process_claim(claim) for claim in claim_batch(limit))

def run_forever(*, poll_seconds: float = 5.0, stop_event: threading.Event | None = None) -> None:
    if poll_seconds <= 0:
        raise ValueError("invalid_render_poll_interval")
    stopping = stop_event or threading.Event()
    while not stopping.is_set():
        run_once()
        stopping.wait(poll_seconds)

def main() -> int:
    if not settings.WALLET_INVOICE_RENDER_ENABLED:
        return 0
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run_forever(stop_event=stop)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
