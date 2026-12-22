"""Invoice emails that fail before reaching the provider are retried, not lost."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.core.config import settings
from app.services.email_service import (
    EmailConfigurationError, EmailDisabledError, EmailPermanentDeliveryError, EmailValidationError,
)
from app.services.wallet_invoice_storage_service import StorageUnavailable
from app.workers import wallet_invoice_email_worker as worker

PDF = b"%PDF-1.7\n%%EOF"


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_EMAIL_ENABLED", True)
    outcomes = []
    for name in ("_retry_later", "_unknown", "_fail"):
        monkeypatch.setattr(worker, name, lambda d, t, code, _n=name: outcomes.append((_n, code)))
    db = MagicMock()
    db.__enter__.return_value = db
    db.scalar.return_value = SimpleNamespace(
        invoice_id=uuid4(), document_id=uuid4(), recipient_email="a@example.com", idempotency_key="k",
        object_key="k", sha256="0" * 64, size_bytes=len(PDF), mime_type="application/pdf",
    )
    monkeypatch.setattr(worker, "SessionLocal", lambda: db)
    monkeypatch.setattr(worker, "ArchiveMetadata", lambda *a: SimpleNamespace(sha256="0" * 64))
    monkeypatch.setattr(worker, "build_invoice_presentation", lambda invoice: "presentation")
    monkeypatch.setattr(worker, "render_payment_email", lambda **kw: SimpleNamespace(
        subject="s", text="t", html="h", logo_png=b"", logo_cid="c", attachment_filename="EMT.pdf"))

    def go(*, storage=None, send=None):
        store = MagicMock()
        if storage:
            store.read_verified.side_effect = storage
        else:
            store.read_verified.return_value = PDF
        monkeypatch.setattr(worker, "configured_invoice_storage", lambda: store)
        service = MagicMock()
        if send:
            service.send_email.side_effect = send
        else:
            service.send_email.return_value = "msg_1"
        status = worker.process_claim(uuid4(), uuid4(), email_service=service)
        return status, outcomes, service

    return go


def test_sent(run):
    status, outcomes, _ = run()
    assert status == "accepted" and outcomes == []


@pytest.mark.parametrize("error", [EmailDisabledError("off"), EmailConfigurationError("no key")])
def test_misconfigured_email_is_retried(run, error):
    status, outcomes, _ = run(send=error)
    assert status == "retry_scheduled"
    assert outcomes == [("_retry_later", type(error).__name__.lower())]


def test_pdf_unreadable_is_retried_without_calling_the_provider(run):
    status, outcomes, service = run(storage=StorageUnavailable("disk"))
    assert status == "retry_scheduled" and outcomes == [("_retry_later", "storageunavailable")]
    service.send_email.assert_not_called()


def test_a_send_that_may_have_happened_stays_unknown(run):
    status, outcomes, _ = run(send=TimeoutError("read timed out"))
    assert status == "delivery_unknown" and outcomes == [("_unknown", "timeouterror")]


@pytest.mark.parametrize("error,code", [
    (EmailPermanentDeliveryError("bounced"), "email_permanent_failure"),
    (EmailValidationError("bad address"), "email_invalid_message"),
])
def test_permanent_problems_fail(run, error, code):
    status, outcomes, _ = run(send=error)
    assert status == "failed" and outcomes == [("_fail", code)]


@pytest.mark.parametrize("attempt,seconds", [(1, 60), (2, 300), (3, 900), (4, 3600), (9, 3600)])
def test_retry_waits_longer_each_time(monkeypatch, attempt, seconds):
    row = SimpleNamespace(attempt_count=attempt, status="processing", lease_token=1, lease_expires_at=1,
                          next_retry_at=None, failure_code=None)
    db = MagicMock()
    db.__enter__.return_value = db
    db.scalar.return_value = row
    monkeypatch.setattr(worker, "SessionLocal", lambda: db)
    before = datetime.now(timezone.utc)
    worker._retry_later(uuid4(), uuid4(), "emaildisablederror")
    assert row.status == "retry_scheduled" and row.lease_token is None and row.lease_expires_at is None
    assert timedelta(seconds=seconds - 1) <= row.next_retry_at - before <= timedelta(seconds=seconds + 5)
