"""Rebuilding a stored invoice PDF whose file was lost (no persistent volume).

Runs against a migrated disposable PostgreSQL database (CALLS_TEST_DATABASE_URL).
"""

from datetime import datetime, timezone
from hashlib import sha256

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from app.models import WalletInvoice, WalletInvoiceDocument
from app.services.wallet_invoice_storage_service import StorageNotFound, StorageUnavailable, generate_object_key
from app.services.wallet_invoice_pdf_staging_service import claim_pdf_document
from scripts import repair_invoice_pdfs as repair
from test_wallet_invoice_intent_postgres import engine, paid_purchase  # noqa: F401
from test_wallet_invoice_production_postgres import _issue, _queue, db  # noqa: F401

PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF"


class Storage:
    def __init__(self, error=None):
        self.error = error

    def read_verified(self, metadata):
        if self.error:
            raise self.error("gone")
        return PDF


def _ready(db):  # noqa: F811
    _, intent = _queue(db)
    invoice = _issue(db, intent.id)
    document = db.scalar(sa.select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
    document.status = "ready"
    document.object_key = generate_object_key(invoice.id, document.id)
    document.sha256 = sha256(PDF).hexdigest()
    document.size_bytes = len(PDF)
    document.mime_type = "application/pdf"
    document.renderer_version = "test"
    document.generated_at = datetime.now(timezone.utc)
    db.commit()
    return invoice, document


def test_a_lost_file_goes_back_to_the_render_worker(db):  # noqa: F811
    invoice, document = _ready(db)
    number, total, key = invoice.invoice_number, invoice.total_amount, document.object_key

    assert [d.id for d, _, _ in repair.find_lost(db, Storage(StorageNotFound)) if d.id == document.id]
    assert repair.send_back(db, Storage(StorageNotFound), document.id)
    db.commit()
    db.expire_all()

    document = db.get(WalletInvoiceDocument, document.id)
    assert (document.status, document.failure_code) == ("failed", "archive_missing")
    assert document.next_retry_at <= datetime.now(timezone.utc)
    assert document.object_key == key  # rebuilt at the same path
    invoice = db.get(WalletInvoice, invoice.id)
    assert (invoice.invoice_number, invoice.total_amount, invoice.status) == (number, total, "issued")
    audit = db.execute(sa.text(
        "SELECT reason, lost_object_key, operator_identity FROM wallet_invoice_archive_repairs "
        "WHERE document_id = :id"), {"id": document.id}).one()
    assert tuple(audit) == ("storagenotfound", key, "scripts.repair_invoice_pdfs")

    claim = claim_pdf_document(db, document.id)  # what the render worker does next
    assert claim.template_version == document.template_version


def test_a_present_file_is_left_alone(db):  # noqa: F811
    _, document = _ready(db)
    assert not repair.send_back(db, Storage(), document.id)
    assert document.id not in [d.id for d, _, _ in repair.find_lost(db, Storage())]


def test_broken_storage_stops_the_script_instead_of_repairing(db):  # noqa: F811
    _, document = _ready(db)
    with pytest.raises(StorageUnavailable):
        repair.send_back(db, Storage(StorageUnavailable), document.id)


@pytest.mark.parametrize("statement", [
    # No repair flag: still immutable.
    "UPDATE wallet_invoice_documents SET status='failed', failure_code='archive_missing', "
    "next_retry_at=now() WHERE id=:id",
    # Flag set but no audit row.
    "SELECT set_config('app.wallet_invoice_archive_repair', CAST(:id AS text), true); "
    "UPDATE wallet_invoice_documents SET status='failed', failure_code='archive_missing', "
    "next_retry_at=now() WHERE id=:id",
    # Deleting stays forbidden even with the flag.
    "SELECT set_config('app.wallet_invoice_archive_repair', CAST(:id AS text), true); "
    "DELETE FROM wallet_invoice_documents WHERE id=:id",
])
def test_ready_documents_stay_immutable_outside_the_repair(db, statement):  # noqa: F811
    _, document = _ready(db)
    with pytest.raises(DBAPIError, match="immutable"):
        with db.begin_nested():
            for part in statement.split("; "):
                db.execute(sa.text(part), {"id": document.id})
