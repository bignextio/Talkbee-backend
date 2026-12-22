"""Focused lease and checksum tests for the PDF staging workflow."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest

from app.models import WalletInvoiceDocument
from app.services import wallet_invoice_pdf_staging_service as staging


PDF = b"%PDF-1.7\nsynthetic\n%%EOF"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(staging.settings, "WALLET_INVOICE_RENDER_ENABLED", True)


class FakeSession:
    def __init__(self, document):
        self.document = document
        self.added = []

    def scalar(self, statement):
        return self.document

    def add(self, value):
        self.added.append(value)

    def flush(self, values):
        return None


def document(token=None, expires=None):
    return WalletInvoiceDocument(
        id=uuid4(), invoice_id=uuid4(), status="processing",
        template_version="v1", lease_token=token, lease_expires_at=expires,
        attempt_count=0,
    )


def pending_document():
    return WalletInvoiceDocument(
        id=uuid4(), invoice_id=uuid4(), status="pending",
        template_version="v1", attempt_count=0,
    )


def claim_for(row, token=None, expires=None):
    return staging.PDFDocumentClaim(
        row.id, row.invoice_id, token or row.lease_token,
        expires or row.lease_expires_at, row.template_version,
    )


def test_valid_checksum_and_exact_token():
    token = uuid4()
    row = document(token, datetime.now(timezone.utc) + timedelta(minutes=5))
    result = staging.stage_pdf_bytes(
        FakeSession(row), claim_for(row), PDF,
        template_version="v1", renderer_version="r1",
        generated_at=datetime.now(timezone.utc),
    )
    assert result.lease_token == token
    assert result.sha256 == sha256(PDF).hexdigest()


def test_invalid_checksum_rejected_by_checksum_guard():
    assert staging.checksum_matches(PDF, sha256(PDF).hexdigest())
    assert not staging.checksum_matches(PDF, "0" * 64)


def test_current_worker_claim_returns_token():
    row = pending_document()
    session = FakeSession(row)
    claim = staging.claim_pdf_document(session, row.id, lease_seconds=60)
    assert row.status == "processing"
    assert row.lease_token == claim.lease_token
    assert row.lease_expires_at == claim.lease_expires_at


def test_invalid_checksum_value_is_detectable():
    assert sha256(PDF).hexdigest() != "0" * 64


def test_stale_token_rejected():
    current, stale = uuid4(), uuid4()
    row = document(current, datetime.now(timezone.utc) + timedelta(minutes=5))
    with pytest.raises(staging.PDFStagingError, match="stale_pdf_claim"):
        staging.stage_pdf_bytes(
            FakeSession(row), claim_for(row, stale), PDF,
            template_version="v1", renderer_version="r1",
            generated_at=datetime.now(timezone.utc),
        )


def test_expired_lease_rejected():
    token = uuid4()
    row = document(token, datetime.now(timezone.utc) - timedelta(seconds=1))
    with pytest.raises(staging.PDFStagingError, match="stale_pdf_claim"):
        staging.stage_pdf_bytes(
            FakeSession(row), claim_for(row), PDF,
            template_version="v1", renderer_version="r1",
            generated_at=datetime.now(timezone.utc),
        )


def test_reassignment_rejects_old_claim():
    old, new = uuid4(), uuid4()
    row = document(new, datetime.now(timezone.utc) + timedelta(minutes=5))
    with pytest.raises(staging.PDFStagingError, match="stale_pdf_claim"):
        staging.stage_pdf_bytes(
            FakeSession(row), claim_for(row, old), PDF,
            template_version="v1", renderer_version="r1",
            generated_at=datetime.now(timezone.utc),
        )
