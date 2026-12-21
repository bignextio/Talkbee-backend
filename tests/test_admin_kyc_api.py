"""Admin PAN PDF download and its removal on account deletion, against PostgreSQL.

Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.kyc_verification import PanDocument, PanVerification, UpiVerification
from app.services import kyc_verification_service as kyc
from app.services.account_deletion_service import finalize_expired_accounts

PDF = b"%PDF-1.7\nJOHN SNOW\n%%EOF"


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "pan_documents" not in inspect(engine).get_table_names():
        pytest.skip("pan_documents is not migrated in the test database")
    yield engine
    engine.dispose()


@pytest.fixture
def env(pg_engine, monkeypatch):
    monkeypatch.setattr(settings, "KYC_ENCRYPTION_KEY", SecretStr("cd" * 32))
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        host = User(email=f"kyc-admin-{uuid4().hex}@example.test")
        db.add(host)
        db.flush()
        db.add(Host(user_id=host.id))
        admins = {}
        for role in ("super_admin", "support"):
            admin = AdminUser(email=f"{role}-{uuid4().hex}@example.test", hashed_password="x", name=role, role=role)
            db.add(admin)
            admins[role] = admin
        db.commit()
        state = {"admin": admins["super_admin"]}
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_admin] = lambda: state["admin"]
        try:
            yield {
                "api": TestClient(app),
                "db": db,
                "host": host,
                "admins": admins,
                "as_admin": lambda role: state.__setitem__("admin", admins[role]),
            }
        finally:
            app.dependency_overrides.clear()
            db.close()
            outer.rollback()


def verified_pan_with_pdf(env) -> PanVerification:
    record = PanVerification(
        user_id=env["host"].id,
        verification_id=f"dgl_{uuid4().hex[:20]}",
        verification_method="DIGILOCKER",
        verification_status="VERIFIED",
        masked_pan="XXXXXX234F",
        environment="sandbox",
        consent_given=True,
        consent_timestamp=datetime.now(timezone.utc),
    )
    env["db"].add(record)
    env["db"].commit()
    kyc.store_pan_document(env["db"], record_id=record.id, content=PDF)
    return record


def url(env) -> str:
    return f"/api/v1/admin/kyc/users/{env['host'].id}/pan-document"


def test_super_admin_downloads_pdf_and_it_is_audited(env):
    record = verified_pan_with_pdf(env)
    response = env["api"].get(url(env))
    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "no-store"
    assert record.verification_id in response.headers["content-disposition"]
    audit = env["db"].scalar(select(AdminAuditLog).where(AdminAuditLog.action == "kyc.pan_document.download"))
    assert audit.admin_id == env["admins"]["super_admin"].id
    assert audit.target_id == str(record.id)


def test_other_admin_roles_cannot_download(env):
    verified_pan_with_pdf(env)
    env["as_admin"]("support")
    response = env["api"].get(url(env))
    assert response.status_code == 403
    assert PDF not in response.content


def test_no_pdf_is_404(env):
    response = env["api"].get(url(env))
    assert response.status_code == 404


def test_store_is_idempotent_and_only_for_verified(env):
    record = verified_pan_with_pdf(env)
    kyc.store_pan_document(env["db"], record_id=record.id, content=PDF)
    count = env["db"].query(PanDocument).filter(PanDocument.pan_verification_id == record.id).count()
    assert count == 1

    pending = PanVerification(
        user_id=env["host"].id,
        verification_id=f"dgl_{uuid4().hex[:20]}",
        verification_method="DIGILOCKER",
        verification_status="PENDING",
        environment="sandbox",
        consent_given=True,
        consent_timestamp=datetime.now(timezone.utc),
    )
    env["db"].add(pending)
    env["db"].commit()
    assert kyc.store_pan_document(env["db"], record_id=pending.id, content=PDF) is None


def test_finalized_account_deletion_removes_the_pdf(env):
    verified_pan_with_pdf(env)
    host = env["host"]
    now = datetime.now(timezone.utc)
    host.is_deletion_requested = True
    host.deletion_requested_at = now - timedelta(days=31)
    host.scheduled_deletion_at = now - timedelta(minutes=1)
    host.deletion_reason = "test"
    env["db"].commit()

    assert finalize_expired_accounts(env["db"]) >= 1
    env["db"].commit()
    assert env["db"].scalar(select(PanDocument).where(PanDocument.user_id == host.id)) is None
    # The verification result itself is kept, as before.
    assert env["db"].scalar(select(PanVerification).where(PanVerification.user_id == host.id)) is not None


def summary_url(env) -> str:
    return f"/api/v1/admin/kyc/users/{env['host'].id}"


def test_summary_for_user_without_kyc_is_not_started(env):
    response = env["api"].get(summary_url(env))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["kyc_status"] == "NOT_STARTED"
    assert data["pan"] is None and data["upi"] is None
    assert data["has_pan_document"] is False


def test_summary_shows_provider_names_and_pdf_and_is_audited(env):
    record = verified_pan_with_pdf(env)
    record.registered_name = "JOHN SNOW"
    env["db"].add(UpiVerification(
        user_id=env["host"].id, verification_id=kyc.new_verification_id("upi"), merchant_user_id=str(env["host"].id),
        vpa="john@okaxis", customer_name="John Snow", name_at_bank="JOHN SNOW", verification_status="VALID",
        verified_at=datetime.now(timezone.utc), environment="sandbox", consent_given=True,
        consent_timestamp=datetime.now(timezone.utc), consent_purpose=settings.CASHFREE_UPI_CONSENT_PURPOSE,
    ))
    env["db"].commit()

    response = env["api"].get(summary_url(env))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["pan"]["masked_pan"] == "XXXXXX234F"
    assert data["pan"]["registered_name"] == "JOHN SNOW"
    assert data["upi"]["vpa"] == "john@okaxis"
    assert data["upi"]["name_at_bank"] == "JOHN SNOW"
    assert data["has_pan_document"] is True
    audit = env["db"].scalar(select(AdminAuditLog).where(AdminAuditLog.action == "kyc.summary.read"))
    assert audit.admin_id == env["admins"]["super_admin"].id
    assert audit.target_id == str(env["host"].id)


def test_other_admin_roles_cannot_read_summary(env):
    env["as_admin"]("support")
    assert env["api"].get(summary_url(env)).status_code == 403
