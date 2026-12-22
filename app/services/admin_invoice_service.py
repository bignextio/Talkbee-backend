"""Read-only admin access to customer wallet invoices.

Invoices are financial records: admins can find, read and download them, never
change them. Every PDF download is written to the admin audit log by the route.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import User, WalletInvoice, WalletInvoiceDocument
from app.services.wallet_invoice_storage_factory import configured_invoice_storage
from app.services.wallet_invoice_storage_service import ArchiveMetadata

InvoiceStatus = Literal["pending", "review_required", "issued", "failed"]
DocumentStatus = Literal["pending", "processing", "ready", "failed"]


class InvoiceNotFound(Exception):
    pass


class InvoicePdfNotReady(Exception):
    pass


def _uuid(text: str) -> UUID | None:
    try:
        return UUID(text)
    except ValueError:
        return None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filtered(query, *, search, status, document_status, user_id, date_from, date_to):
    if user_id is not None:
        query = query.where(WalletInvoice.user_id == user_id)
    if status is not None:
        query = query.where(WalletInvoice.status == status)
    if document_status is not None:
        query = query.where(WalletInvoiceDocument.status == document_status)
    # Issued invoices are dated by issue, the rest by when they were created.
    when = func.coalesce(WalletInvoice.issued_at, WalletInvoice.created_at)
    if date_from is not None:
        query = query.where(when >= date_from)
    if date_to is not None:
        query = query.where(when < date_to)
    text = (search or "").strip()
    if text:
        exact = _uuid(text)
        if exact is not None:
            query = query.where(or_(
                WalletInvoice.id == exact, WalletInvoice.user_id == exact, WalletInvoice.purchase_id == exact,
            ))
        else:
            like = f"%{_escape_like(text)}%"
            query = query.where(or_(
                WalletInvoice.invoice_number.ilike(like, escape="\\"),
                WalletInvoice.payment_reference.ilike(like, escape="\\"),
                User.email.ilike(like, escape="\\"),
                User.name.ilike(like, escape="\\"),
            ))
    return query


def _base():
    return (
        select(WalletInvoice, WalletInvoiceDocument.status, User.email, User.name)
        .join(User, User.id == WalletInvoice.user_id)
        .outerjoin(WalletInvoiceDocument, WalletInvoiceDocument.invoice_id == WalletInvoice.id)
    )


def summary(invoice: WalletInvoice, document_status: str | None, email: str | None, name: str | None) -> dict:
    return {
        "id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "status": invoice.status,
        "document_status": document_status,
        "user_id": invoice.user_id,
        "user_email": email,
        "user_name": name,
        "purchase_id": invoice.purchase_id,
        "issued_at": invoice.issued_at,
        "paid_at": invoice.paid_at,
        "created_at": invoice.created_at,
        "payment_provider": invoice.payment_provider,
        "payment_reference": invoice.payment_reference,
        "currency": invoice.currency,
        "total_credited_coins": invoice.total_credited_coins,
        "taxable_amount": invoice.taxable_amount,
        "total_tax": invoice.total_tax,
        "total_amount": invoice.total_amount,
    }


def list_invoices(
    db: Session, *, page: int, page_size: int, search: str | None = None,
    status: InvoiceStatus | None = None, document_status: DocumentStatus | None = None,
    user_id: UUID | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
) -> dict:
    filters = dict(search=search, status=status, document_status=document_status, user_id=user_id,
                   date_from=date_from, date_to=date_to)
    query = _filtered(_base(), **filters)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.execute(
        query.order_by(
            func.coalesce(WalletInvoice.issued_at, WalletInvoice.created_at).desc(), WalletInvoice.id.desc(),
        ).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {"items": [summary(*row) for row in rows], "total": total}


def get_invoice(db: Session, invoice_id: UUID) -> dict:
    row = db.execute(_base().where(WalletInvoice.id == invoice_id)).first()
    if row is None:
        raise InvoiceNotFound
    invoice = row[0]
    return {
        **summary(*row),
        "purchased_coins": invoice.purchased_coins,
        "package_bonus_coins": invoice.package_bonus_coins,
        "offer_bonus_coins": invoice.offer_bonus_coins,
        "original_amount": invoice.original_amount,
        "paid_amount": invoice.paid_amount,
        "seller": invoice.seller_snapshot,
        "buyer": invoice.buyer_snapshot,
        "place_of_supply": invoice.place_of_supply_snapshot,
        "line_items": invoice.line_items,
        "tax_components": invoice.tax_components,
    }


def invoice_pdf(db: Session, invoice_id: UUID) -> tuple[WalletInvoice, bytes]:
    """The archived PDF, checked against its stored hash and size.

    Raises InvoiceNotFound, InvoicePdfNotReady, or the storage errors of
    wallet_invoice_storage_service (StorageNotFound when the file is gone).
    """

    invoice = db.get(WalletInvoice, invoice_id)
    if invoice is None:
        raise InvoiceNotFound
    document = db.scalar(select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
    if invoice.status != "issued" or document is None or document.status != "ready":
        raise InvoicePdfNotReady
    content = configured_invoice_storage().read_verified(ArchiveMetadata(
        object_key=document.object_key, sha256=document.sha256,
        size_bytes=document.size_bytes, mime_type=document.mime_type,
    ))
    return invoice, content
