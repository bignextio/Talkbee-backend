"""Actual PostgreSQL checks for PDF staging constraints and lease fencing."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import WalletInvoiceDocument, WalletInvoicePDFStaging
from app.services.wallet_invoice_finalization_service import finalize_wallet_invoice
from app.services.wallet_invoice_pdf_staging_service import (
    PDFDocumentClaim, PDFStagingError, stage_pdf_bytes,
)
from test_wallet_invoice_finalization import trusted
from test_wallet_invoice_finalization_postgres import intent
from test_wallet_invoice_intent_postgres import engine  # noqa: F401


PDF = b"%PDF-1.7\nsynthetic\n%%EOF"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    monkeypatch.setattr(settings, "WALLET_INVOICE_RENDER_ENABLED", True)


@pytest.fixture
def issued_document(engine):
    db = Session(engine)
    transaction = db.begin()
    try:
        invoice = intent(db)
        finalize_wallet_invoice(db, invoice.id, trusted(invoice))
        document = db.scalars(sa.select(WalletInvoiceDocument)).one()
        document.status = "processing"
        document.lease_token = uuid4()
        document.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        document.attempt_count = 1
        db.flush()
        yield db, invoice.id, document.id, document.lease_token
    finally:
        transaction.rollback()
        db.close()


def claim(row, token):
    return PDFDocumentClaim(
        row.id, row.invoice_id, token, row.lease_expires_at, row.template_version,
    )


def raw_insert(db, params):
    with db.begin_nested():
        db.execute(sa.text("""
            INSERT INTO wallet_invoice_pdf_staging
            (document_id, lease_token, content, sha256, size_bytes, template_version,
             renderer_version, generated_at)
            VALUES (:document_id, :lease_token, :content, :sha256, :size_bytes,
                    :template_version, :renderer_version, :generated_at)
        """), params)


def test_valid_checksum_and_metadata(issued_document):
    db, _, document_id, token = issued_document
    row = db.get(WalletInvoiceDocument, document_id)
    staged = stage_pdf_bytes(
        db, claim(row, token), PDF, template_version="v1", renderer_version="r1",
        generated_at=datetime.now(timezone.utc),
    )
    assert staged.lease_token == token
    assert staged.sha256 == sha256(PDF).hexdigest()
    assert db.scalar(sa.select(sa.func.count()).select_from(WalletInvoicePDFStaging)) == 1


def test_invalid_checksum_and_header_rejected(issued_document):
    db, _, document_id, token = issued_document
    params = dict(
        document_id=document_id, lease_token=token, content=PDF,
        sha256="0" * 64, size_bytes=len(PDF), template_version="v1",
        renderer_version="r1", generated_at=datetime.now(timezone.utc),
    )
    with pytest.raises(IntegrityError):
        raw_insert(db, params)
    params["content"] = b"NOT-A-PDF"
    params["sha256"] = sha256(params["content"]).hexdigest()
    params["size_bytes"] = len(params["content"])
    with pytest.raises(IntegrityError):
        raw_insert(db, params)


def test_wrong_token_and_reassignment_rejected(issued_document):
    db, _, document_id, token = issued_document
    row = db.get(WalletInvoiceDocument, document_id)
    wrong = uuid4()
    with pytest.raises(PDFStagingError, match="stale_pdf_claim"):
        stage_pdf_bytes(
            db, claim(row, wrong), PDF, template_version="v1", renderer_version="r1",
            generated_at=datetime.now(timezone.utc),
        )
    row.lease_token = uuid4()
    db.flush()
    with pytest.raises(IntegrityError):
        raw_insert(db, dict(
            document_id=document_id, lease_token=token, content=PDF,
            sha256=sha256(PDF).hexdigest(), size_bytes=len(PDF), template_version="v1",
            renderer_version="r1", generated_at=datetime.now(timezone.utc),
        ))


def test_expired_lease_rejected(issued_document):
    db, _, document_id, token = issued_document
    row = db.get(WalletInvoiceDocument, document_id)
    row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()
    with pytest.raises(IntegrityError):
        raw_insert(db, dict(
            document_id=document_id, lease_token=token, content=PDF,
            sha256=sha256(PDF).hexdigest(), size_bytes=len(PDF), template_version="v1",
            renderer_version="r1", generated_at=datetime.now(timezone.utc),
        ))


def test_ready_transition_requires_staged_token(issued_document):
    db, _, document_id, token = issued_document
    row = db.get(WalletInvoiceDocument, document_id)
    generated_at = datetime.now(timezone.utc)
    stage_pdf_bytes(
        db, claim(row, token), PDF, template_version="v1", renderer_version="r1",
        generated_at=generated_at,
    )
    row.sha256 = sha256(PDF).hexdigest()
    row.size_bytes = len(PDF)
    row.mime_type = "application/pdf"
    row.renderer_version = "r1"
    row.generated_at = generated_at
    row.object_key = f"wallet-invoices/v1/{row.invoice_id}/{row.id}.pdf"
    row.status = "ready"
    row.lease_token = None
    row.lease_expires_at = None
    db.flush()
    assert row.status == "ready"
    db.delete(db.get(WalletInvoicePDFStaging, document_id))
    db.flush()
    assert db.get(WalletInvoicePDFStaging, document_id) is None

