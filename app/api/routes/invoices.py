"""Authenticated customer invoice history, details and download endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models import User, WalletInvoice, WalletInvoiceDocument
from app.services.wallet_invoice_storage_factory import configured_invoice_storage
from app.services.wallet_invoice_storage_service import (
    ArchiveMetadata, InvoiceStorageError, StorageNotFound, StorageUnavailable,
)
from app.services.wallet_invoice_pdf_service import attachment_filename

router = APIRouter(prefix="/api/v1/invoices", tags=["Invoices"])


def _owned(db: Session, user_id: UUID, invoice_id: UUID):
    invoice = db.scalar(select(WalletInvoice).where(
        WalletInvoice.id == invoice_id, WalletInvoice.user_id == user_id,
    ))
    if invoice is None:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return invoice


def _summary(invoice, document):
    return {
        "id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "status": invoice.status,
        "issued_at": invoice.issued_at,
        "paid_at": invoice.paid_at,
        "payment_reference": invoice.payment_reference,
        "currency": invoice.currency,
        "total_amount": invoice.total_amount,
        "document_status": document.status if document else None,
    }


@router.get("", summary="List my invoices")
def list_invoices(
    page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    base = select(WalletInvoice).where(WalletInvoice.user_id == current_user.id)
    total = len(db.scalars(base).all())
    rows = db.scalars(base.order_by(WalletInvoice.created_at.desc(), WalletInvoice.id.desc())
                     .offset((page - 1) * limit).limit(limit)).all()
    documents = {d.invoice_id: d for d in db.scalars(select(WalletInvoiceDocument).where(
        WalletInvoiceDocument.invoice_id.in_([r.id for r in rows])
    )).all()} if rows else {}
    return {"success": True, "data": {"items": [_summary(r, documents.get(r.id)) for r in rows],
                                      "total": total, "page": page, "limit": limit}}


@router.get("/{invoice_id}", summary="Get my invoice details")
def invoice_details(
    invoice_id: UUID = Path(...), current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    invoice = _owned(db, current_user.id, invoice_id)
    document = db.scalar(select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
    return {"success": True, "data": {**_summary(invoice, document),
        "seller": invoice.seller_snapshot, "buyer": invoice.buyer_snapshot,
        "line_items": invoice.line_items, "tax_components": invoice.tax_components,
        "place_of_supply": invoice.place_of_supply_snapshot}}


@router.get(
    "/{invoice_id}/download",
    summary="Download my invoice PDF",
    responses={
        200: {"description": "Invoice PDF", "content": {"application/pdf": {}}},
        404: {"description": "Invoice or archived PDF not found"},
        409: {"description": "Invoice PDF is not ready"},
        503: {"description": "Invoice PDF storage is unavailable"},
    },
)
@router.get("/{invoice_id}/pdf", include_in_schema=False)
def download_invoice(
    invoice_id: UUID = Path(...), current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    invoice = _owned(db, current_user.id, invoice_id)
    if not settings.WALLET_INVOICE_DOWNLOAD_ENABLED:
        raise HTTPException(status_code=404, detail="Invoice download unavailable")
    document = db.scalar(select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
    if document is None or document.status != "ready":
        raise HTTPException(status_code=409, detail="Invoice PDF is not ready")
    try:
        storage = configured_invoice_storage()
        metadata = ArchiveMetadata(
            object_key=document.object_key,
            sha256=document.sha256,
            size_bytes=document.size_bytes,
            mime_type=document.mime_type,
        )
        content = storage.read_verified(metadata)
    except StorageNotFound:
        raise HTTPException(status_code=404, detail="Invoice PDF is unavailable") from None
    except (InvoiceStorageError, StorageUnavailable, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="Invoice PDF is unavailable") from None
    return Response(content=content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{attachment_filename(invoice.invoice_number)}"'})
