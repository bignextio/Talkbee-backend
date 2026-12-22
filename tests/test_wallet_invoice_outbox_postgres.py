"""Exercise the actual worker claims inside a rollback-only PostgreSQL transaction."""

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.outbox_event import OutboxEvent
from app.services.wallet_invoice_events import invoice_issue_deduplication_key, validate_invoice_event
from app.workers import account_deletion_email_worker as email
from app.workers import outbox_worker as generic


@pytest.fixture
def queue(monkeypatch):
    source = os.getenv("CALLS_TEST_DATABASE_URL")
    if not source:
        pytest.skip("Requires a disposable local PostgreSQL outbox test database")
    url = make_url(source)
    if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1"
            or url.database != "talkbee_email_worker_test" or url.query):
        pytest.fail("Expected the isolated email worker database without URL options")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                assert connection.scalar(text("SELECT current_database()")) == url.database
                assert connection.scalar(select(OutboxEvent.id).limit(1)) is None

                def factory():
                    return Session(bind=connection, join_transaction_mode="create_savepoint")

                monkeypatch.setattr(generic, "SessionLocal", factory)
                monkeypatch.setattr(email, "SessionLocal", factory)
                yield factory
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def insert(queue, kind, age=60):
    identity = uuid4()
    event_id = uuid4()
    fields = dict(event_type=kind, aggregate_id=identity, payload={})
    if kind == "wallet.invoice.issue":
        fields.update(payload={"invoice_id": str(identity)},
                      deduplication_key=invoice_issue_deduplication_key(identity))
        validate_invoice_event(**fields)
    with queue() as db:
        db.add(OutboxEvent(id=event_id, available_at=datetime.now(timezone.utc)
                           - timedelta(seconds=age), **fields))
        db.commit()
    return event_id


@pytest.mark.parametrize("kind", ["wallet.invoice.issue", "wallet.invoice.future.send", "wallet.invoice."])
def test_reserved_namespace_is_untouched(queue, monkeypatch, kind):
    # Fail on any feature gate lookup, independent of its value. Never enable a flag.
    original = type(settings).__getattribute__

    def no_gate_lookup(self, name):
        if name.startswith("WALLET_INVOICE_"):
            pytest.fail("Worker isolation cannot depend on invoice gates")
        return original(self, name)

    monkeypatch.setattr(type(settings), "__getattribute__", no_gate_lookup)
    identity = insert(queue, kind)
    with queue() as db:
        due = db.get(OutboxEvent, identity).available_at
    assert generic._claim() is None
    assert email._claim() is None
    generic._mark(identity)
    generic._mark(identity, "misrouted")
    with queue() as db:
        row = db.get(OutboxEvent, identity)
        assert row.published_at is None and row.last_error is None
        assert row.attempts == row.delivery_failures == 0
        assert row.available_at == due


@pytest.mark.parametrize("kind", [
    "call.insufficient_balance", "call_cleanup", "moderation.warning",
    "wallet.invoice", "wallet.invoices.issue", "wallet.invoiceXissue",
    "other.wallet.invoice.issue", "accountXdeletion.email.request",
])
def test_mixed_queue_keeps_unrelated_events_eligible(queue, kind):
    insert(queue, "wallet.invoice.issue", age=180)
    deletion_id = insert(queue, "account_deletion.email.request", age=120)
    eligible_id = insert(queue, kind)
    assert generic._claim() == (eligible_id, kind, {})
    assert generic._claim() is None
    assert email._claim().event_id == deletion_id
    assert email._claim() is None
    generic._mark(eligible_id)
    with queue() as db:
        assert db.get(OutboxEvent, eligible_id).published_at is not None
