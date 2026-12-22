"""Admin access to customer wallet invoices: /api/v1/admin/invoices.

Read-only. Needs invoices.read. Invoices carry the buyer's name, email and
billing address, so every PDF download is written to the admin audit log and
responses are never cached.
"""

import logging
from datetime import datetime
from math import ceil
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.admin_Permissions import require_permission
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.schemas.admin_invoices import AdminInvoiceDetailResponse, AdminInvoiceListResponse
from app.schemas.host_payout import PayoutErrorResponse
from app.services import admin_invoice_service as invoices
from app.services.admin_audit_service import record_admin_write
from app.services.wallet_invoice_pdf_service import attachment_filename
from app.services.wallet_invoice_storage_service import InvoiceStorageError, StorageNotFound, StorageUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/invoices", tags=["Admin Invoices"])

_TEXT = {
    401: "Admin authentication required.",
    403: "Missing invoices.read permission.",
    404: "No such invoice, or its PDF is missing from storage.",
    409: "The invoice isn't issued yet or its PDF is still being generated.",
    503: "Invoice storage is temporarily unavailable.",
}


def _responses(*codes: int) -> dict:
    return {code: {"description": _TEXT[code], "model": PayoutErrorResponse} for code in (401, 403, *codes)}


def _error(status_code: int, key: str) -> LocalizedHTTPException:
    return LocalizedHTTPException(status_code=status_code, message_key=key)


async def _run(func, *args, **kwargs):
    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except invoices.InvoiceNotFound:
        raise _error(404, "common.not_found") from None
    except SQLAlchemyError:
        logger.exception("Admin invoice storage error")
        raise _error(503, "invoice.storage_unavailable") from None


@router.get(
    "",
    response_model=AdminInvoiceListResponse,
    summary="List Invoices",
    description=(
        "Customer invoices for coin purchases, newest first (by issue date, else creation date). "
        "search matches part of the invoice number, payment reference, user email or name, or an exact "
        "invoice, user or purchase UUID. Requires a Bearer access token and invoices.read. Request body: none."
    ),
    responses=_responses(503),
)
async def list_invoices(
    search: str | None = Query(None, max_length=200, description="Invoice number, payment reference, email, name or UUID."),
    status: invoices.InvoiceStatus | None = Query(None, description="Only invoices in this status."),
    document_status: invoices.DocumentStatus | None = Query(None, description="Only invoices whose PDF is in this state."),
    user_id: UUID | None = Query(None, description="Only this app user's invoices."),
    date_from: datetime | None = Query(None, description="Issued (or created) at or after, ISO 8601."),
    date_to: datetime | None = Query(None, description="Issued (or created) before, ISO 8601."),
    page: int = Query(1, ge=1, description="One-based page number."),
    page_size: int = Query(20, ge=1, le=100, description="Invoices per page."),
    _admin: AdminUser = Depends(require_permission("invoices.read")),
    db: Session = Depends(get_db),
):
    result = await _run(
        invoices.list_invoices, db, page=page, page_size=page_size, search=search, status=status,
        document_status=document_status, user_id=user_id, date_from=date_from, date_to=date_to,
    )
    total = result["total"]
    return {"success": True, "data": {
        "items": result["items"],
        "pagination": {"page": page, "page_size": page_size, "total": total,
                       "total_pages": ceil(total / page_size) if total else 0},
    }}


@router.get(
    "/{invoice_id}",
    response_model=AdminInvoiceDetailResponse,
    summary="Get Invoice",
    description=(
        "One invoice with the seller, buyer, line items and tax exactly as printed on the PDF. "
        "Requires a Bearer access token and invoices.read. Request body: none."
    ),
    responses=_responses(404, 503),
)
async def get_invoice(
    invoice_id: UUID = Path(description="Invoice ID."),
    _admin: AdminUser = Depends(require_permission("invoices.read")),
    db: Session = Depends(get_db),
):
    return {"success": True, "data": await _run(invoices.get_invoice, db, invoice_id)}


def _pdf_and_audit(db: Session, *, invoice_id: UUID, admin_id, ip_address: str | None):
    invoice, content = invoices.invoice_pdf(db, invoice_id)
    record_admin_write(
        db, admin_id=admin_id, action="invoice.pdf.download", target_type="wallet_invoice",
        target_id=invoice.id, after={"invoice_number": invoice.invoice_number, "user_id": str(invoice.user_id)},
        ip_address=ip_address,
    )
    db.commit()
    return invoice, content


@router.get(
    "/{invoice_id}/download",
    summary="Download Invoice PDF",
    description=(
        "The archived invoice PDF, as application/pdf, verified against its stored checksum. Every download "
        "is recorded in the admin audit log. Needs WALLET_INVOICE_DOWNLOAD_ENABLED. Requires invoices.read."
    ),
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "The invoice PDF."},
        **_responses(404, 409, 503),
    },
)
async def download_invoice(
    request: Request,
    invoice_id: UUID = Path(description="Invoice ID."),
    admin: AdminUser = Depends(require_permission("invoices.read")),
    db: Session = Depends(get_db),
):
    if not settings.WALLET_INVOICE_DOWNLOAD_ENABLED:
        raise _error(503, "invoice.download_disabled")
    try:
        invoice, content = await _run(
            _pdf_and_audit, db, invoice_id=invoice_id, admin_id=admin.id,
            ip_address=request.client.host if request.client else None,
        )
    except invoices.InvoicePdfNotReady:
        raise _error(409, "invoice.pdf_not_ready") from None
    except StorageNotFound:
        db.rollback()
        raise _error(404, "invoice.pdf_missing") from None
    except (InvoiceStorageError, StorageUnavailable, ValueError, TypeError):
        db.rollback()
        logger.exception("Reading the invoice PDF failed")
        raise _error(503, "invoice.storage_unavailable") from None
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{attachment_filename(invoice.invoice_number)}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
