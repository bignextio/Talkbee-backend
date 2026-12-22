"""Admin invoice list, details and audited PDF download."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.core.admin_Permissions import AdminRole, has_permission
from app.core.admin_dependencies import get_current_admin
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.services import admin_invoice_service as service
from app.services.wallet_invoice_storage_service import StorageNotFound, StorageUnavailable

URL = "/api/v1/admin/invoices"
PDF = b"%PDF-1.7\nINVOICE\n%%EOF"
NOW = datetime(2026, 12, 20, 10, tzinfo=timezone.utc)


def _invoice(**changes):
    fields = dict(
        id=uuid4(), invoice_number="EMT/2026-27/000123", status="issued", user_id=uuid4(),
        purchase_id=uuid4(), issued_at=NOW, paid_at=NOW, created_at=NOW, payment_provider="razorpay",
        payment_reference="pay_ABC123", currency="INR", total_credited_coins=110,
        taxable_amount=Decimal("100.00"), total_tax=Decimal("18.00"), total_amount=Decimal("118.00"),
        purchased_coins=100, package_bonus_coins=10, offer_bonus_coins=0,
        original_amount=Decimal("118.00"), paid_amount=Decimal("118.00"),
        seller_snapshot={"legal_name": "BigNext Technologies Private Limited", "gstin": "29ABCDE1234F1Z5"},
        buyer_snapshot={"name": "Asha", "email": "asha@example.com"},
        place_of_supply_snapshot={"name": "Kerala", "code": "32"},
        line_items=[{"package_description": "Starter pack", "taxable_value": "100.00"}],
        tax_components=[{"name": "IGST", "rate": "18.000000", "amount": "18.00"}],
    )
    fields.update(changes)
    return SimpleNamespace(**fields)


def _document(status="ready"):
    return SimpleNamespace(status=status, object_key=f"wallet-invoices/v1/{uuid4()}/{uuid4()}.pdf", sha256="0" * 64,
                           size_bytes=len(PDF), mime_type="application/pdf")


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_DOWNLOAD_ENABLED", True)
    db = MagicMock()
    admin = SimpleNamespace(id=uuid4(), role="finance", is_active=True)
    originals = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_admin] = lambda: admin
    client = TestClient(app)
    try:
        yield SimpleNamespace(db=db, admin=admin, client=client)
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(originals)


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_finance_and_super_admins_read_invoices_others_do_not():
    assert has_permission(AdminRole.SUPER_ADMIN, "invoices.read")
    assert has_permission(AdminRole.FINANCE, "invoices.read")
    assert not has_permission(AdminRole.SUPPORT, "invoices.read")
    assert not has_permission(AdminRole.ADMIN, "invoices.read")


@pytest.mark.parametrize("path", ["", f"/{uuid4()}", f"/{uuid4()}/download"])
def test_support_gets_403(api, path):
    api.admin.role = "support"
    assert api.client.get(URL + path).status_code == 403
    api.db.execute.assert_not_called()


def test_list_pages_and_names_the_buyer(api):
    invoice = _invoice()
    api.db.scalar.return_value = 21
    api.db.execute.return_value.all.return_value = [(invoice, "ready", "asha@example.com", "Asha")]

    response = api.client.get(URL, params={"page": 2, "page_size": 10})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["pagination"] == {"page": 2, "page_size": 10, "total": 21, "total_pages": 3}
    item = data["items"][0]
    assert item["invoice_number"] == "EMT/2026-27/000123"
    assert item["document_status"] == "ready"
    assert item["user_email"] == "asha@example.com"
    assert item["total_amount"] == "118.00"
    sql = _sql(api.db.execute.call_args.args[0])
    assert "LIMIT 10 OFFSET 10" in sql
    assert "ORDER BY coalesce(wallet_invoices.issued_at, wallet_invoices.created_at) DESC" in sql


def test_filters_reach_the_query():
    db = MagicMock()
    db.scalar.return_value = 0
    db.execute.return_value.all.return_value = []
    user = uuid4()
    service.list_invoices(db, page=1, page_size=20, search="50%_off", status="issued",
                          document_status="ready", user_id=user,
                          date_from=datetime(2026, 12, 1, tzinfo=timezone.utc))
    sql = _sql(db.execute.call_args.args[0])
    assert f"wallet_invoices.user_id = '{user}'" in sql
    assert "wallet_invoices.status = 'issued'" in sql
    assert "wallet_invoice_documents.status = 'ready'" in sql
    # LIKE wildcards typed by the admin are matched literally.
    params = db.execute.call_args.args[0].compile(dialect=postgresql.dialect()).params
    assert "%50\\%\\_off%" in params.values()
    assert "users.email ILIKE" in sql


def test_uuid_search_matches_invoice_user_or_purchase():
    db = MagicMock()
    db.scalar.return_value = 0
    db.execute.return_value.all.return_value = []
    target = uuid4()
    service.list_invoices(db, page=1, page_size=20, search=str(target))
    sql = _sql(db.execute.call_args.args[0])
    for column in ("wallet_invoices.id", "wallet_invoices.user_id", "wallet_invoices.purchase_id"):
        assert f"{column} = '{target}'" in sql
    assert "ILIKE" not in sql


def test_details_show_what_was_printed(api):
    invoice = _invoice()
    api.db.execute.return_value.first.return_value = (invoice, "ready", "asha@example.com", "Asha")

    response = api.client.get(f"{URL}/{invoice.id}")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["seller"]["gstin"] == "29ABCDE1234F1Z5"
    assert data["tax_components"][0]["amount"] == "18.00"
    assert data["place_of_supply"]["code"] == "32"
    assert data["package_bonus_coins"] == 10


def test_unknown_invoice_is_404(api):
    api.db.execute.return_value.first.return_value = None
    assert api.client.get(f"{URL}/{uuid4()}").status_code == 404
    api.db.get.return_value = None
    assert api.client.get(f"{URL}/{uuid4()}/download").status_code == 404


class _Storage:
    def __init__(self, result):
        self.result = result

    def read_verified(self, metadata):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_download_returns_the_pdf_and_audits_it(api, monkeypatch):
    invoice = _invoice()
    api.db.get.return_value = invoice
    api.db.scalar.return_value = _document()
    monkeypatch.setattr(service, "configured_invoice_storage", lambda: _Storage(PDF))

    response = api.client.get(f"{URL}/{invoice.id}/download")

    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="EMT-2026-27-000123.pdf"'
    assert response.headers["cache-control"] == "no-store"
    audit = api.db.add.call_args.args[0]
    assert isinstance(audit, AdminAuditLog)
    assert audit.action == "invoice.pdf.download"
    assert audit.admin_id == api.admin.id
    assert audit.target_id == str(invoice.id)
    api.db.commit.assert_called_once()


@pytest.mark.parametrize(("invoice", "document", "storage", "status"), [
    (_invoice(), _document("processing"), PDF, 409),
    (_invoice(), None, PDF, 409),
    (_invoice(status="review_required", invoice_number=None), _document(), PDF, 409),
    (_invoice(), _document(), StorageNotFound("gone"), 404),
    (_invoice(), _document(), StorageUnavailable("down"), 503),
])
def test_download_problems(api, monkeypatch, invoice, document, storage, status):
    api.db.get.return_value = invoice
    api.db.scalar.return_value = document
    monkeypatch.setattr(service, "configured_invoice_storage", lambda: _Storage(storage))

    response = api.client.get(f"{URL}/{invoice.id}/download")

    assert response.status_code == status
    assert response.json()["detail"]
    api.db.add.assert_not_called()
    api.db.commit.assert_not_called()


def test_download_off_on_this_server(api, monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_DOWNLOAD_ENABLED", False)
    response = api.client.get(f"{URL}/{uuid4()}/download")
    assert response.status_code == 503
    api.db.get.assert_not_called()


def test_documented_in_openapi(api):
    paths = api.client.get("/openapi.json").json()["paths"]
    assert {f"{URL}", f"{URL}/{{invoice_id}}", f"{URL}/{{invoice_id}}/download"} <= set(paths)
    assert "application/pdf" in paths[f"{URL}/{{invoice_id}}/download"]["get"]["responses"]["200"]["content"]
