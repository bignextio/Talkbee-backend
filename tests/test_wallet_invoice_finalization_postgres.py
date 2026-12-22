"""Only isolated PostgreSQL and synthetic internal settlement fixtures."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    OutboxEvent, WalletInvoice, WalletInvoiceDocument as Document, WalletInvoiceSequence as Sequence,
)
from app.models.coin_purchase import CoinPurchase
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services import wallet_invoice_finalization_service as service
from app.services.wallet_invoice_financial_service import calculate_invoice_financials, jsonb_fields
from app.services.wallet_invoice_intent_service import create_wallet_invoice_intent
from app.services.wallet_service import record_locked_wallet_change
from test_user_management_migrations_postgres import migration_db  # noqa: F401
from test_wallet_invoice_financial import terms
from test_wallet_invoice_finalization import trusted
from test_wallet_invoice_intent_postgres import engine, issue_event, paid_purchase  # noqa: F401


finalize = service.finalize_wallet_invoice


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session
        session.rollback()


def intent(db, offer=False):
    purchase = paid_purchase(db, bonus=5, offer=offer)
    return create_wallet_invoice_intent(db, purchase)


def rows(db, model):
    return db.execute(sa.select(model.__table__).order_by(model.id)).all()


def empty(db):
    assert not rows(db, Sequence) and not rows(db, Document)


def test_disabled_without_lock(db, monkeypatch):
    invoice = intent(db)
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    def forbidden(*args, **kwargs):
        pytest.fail("Disabled issuance attempted SQL")
    connection = db.connection()
    sa.event.listen(connection, "before_cursor_execute", forbidden)
    try:
        assert finalize(db, invoice.id).outcome == service.Outcome.DISABLED
    finally:
        sa.event.remove(connection, "before_cursor_execute", forbidden)
    empty(db)


def test_unhealthy_transaction(db):
    invoice = intent(db)
    identity = invoice.id
    db.add(Document(invoice_id=identity, status="invalid"))
    with pytest.raises(sa.exc.IntegrityError):
        db.flush()
    with pytest.raises(service.InvalidInvocation, match="transaction"):
        finalize(db, identity)


def test_unflushed_changes(db):
    invoice = intent(db)
    data = trusted(invoice)
    invoice.payment_reference = "pay_modified"
    with pytest.raises(service.InvalidInvocation, match="unflushed"):
        finalize(db, invoice.id, data)
    assert invoice in db.dirty
    db.refresh(invoice)
    empty(db)


@pytest.mark.parametrize("inter,offer", [(False, False), (True, True)])
def test_issue_and_replay(db, inter, offer):
    invoice = intent(db, offer)
    data = trusted(invoice, inter=inter)
    wallet = Wallet(user_id=invoice.user_id, balance_coins=0)
    db.add(wallet)
    db.flush()
    record_locked_wallet_change(db, wallet, invoice.total_credited_coins, "purchase", str(uuid4()))
    event = issue_event(db, invoice)
    event.attempts, event.delivery_failures = 3, 1
    event.available_at += timedelta(minutes=5)
    db.add(OutboxEvent(aggregate_id=uuid4(), event_type="call_cleanup", payload={}))
    db.flush()
    unchanged = (CoinPurchase, Wallet, WalletTransaction, OutboxEvent)
    before = [rows(db, m) for m in unchanged]
    transaction = db.get_transaction()
    result = finalize(db, invoice.id, data)
    assert transaction is db.get_transaction() and transaction.is_active
    assert result.outcome == service.Outcome.ISSUED
    db.expire_all()
    assert invoice.status == "issued" and invoice.invoice_number.endswith("/0001")
    assert invoice.issued_at == data.issued_at and invoice.template_version == "v1"
    assert invoice.financial_policy_version == "test.v1"
    assert invoice.paid_amount == invoice.total_amount == Decimal("49.25")
    assert invoice.original_amount == (Decimal("100.00") if offer else None)
    assert (invoice.purchased_coins, invoice.package_bonus_coins, invoice.offer_bonus_coins,
            invoice.total_credited_coins) == (100, 5, 20 if offer else 0, 125 if offer else 105)
    inputs = service.FinancialInputs(
        purchase=service.PurchaseFinancials(
            currency="INR", package_description="Synthetic package", purchased_coins=100,
            package_bonus_coins=5, offer_bonus_coins=20 if offer else 0,
            total_credited_coins=125 if offer else 105, original_amount=invoice.original_amount,
            paid_amount=Decimal("49.25")),
        policy=data.policy, buyer=data.buyer, place_of_supply=data.place_of_supply,
    )
    expected = calculate_invoice_financials(inputs)
    for field, value in jsonb_fields(expected).items():
        assert getattr(invoice, field) == value
    assert invoice.taxable_amount + invoice.total_tax == Decimal("49.25")
    assert invoice.total_tax == expected.total_tax
    document = db.get(Document, result.document_id)
    assert document.status == "pending" and document.template_version == "v1"
    assert document.invoice_id == invoice.id and document.attempt_count == 0
    assert all(getattr(document, f) is None for f in (
        "object_key", "sha256", "size_bytes", "mime_type", "renderer_version", "generated_at"))
    history = rows(db, WalletInvoice)
    for current in (None, replace(data, buyer=None, policy=None, template_version="future")):
        replay = finalize(db, invoice.id, current)
        assert replay == replace(result, outcome=service.Outcome.ALREADY_ISSUED)
    assert history == rows(db, WalletInvoice)
    assert [rows(db, m) for m in unchanged] == before
    assert len(rows(db, Document)) == 1 and db.get(Sequence, invoice.sequence_id).last_value == 1


@pytest.mark.parametrize("problem", [
    "buyer", "place_of_supply", "policy", "package_description", "numbering", "registration",
    "unsupported", "zero", "template", "invalid_email",
])
def test_review_requires_resolution(db, problem):
    invoice = intent(db)
    valid = trusted(invoice)
    data = trusted(invoice)
    if problem == "unsupported":
        data.policy["regime"] = "export"
    elif problem == "zero":
        policy = terms("0")["policy"]
        data = replace(data, policy=dict(policy, regime="zero_rate_arithmetic"))
    elif problem == "template":
        data = replace(data, template_version="v2")
    elif problem == "invalid_email":
        data.buyer["email"] = "sensitive-marker"
    else:
        data = replace(data, **{problem: None})
    result = finalize(db, invoice.id, data)
    assert "sensitive-marker" not in repr(result)
    assert result.outcome == service.Outcome.REVIEW_REQUIRED and result.reason
    db.refresh(invoice)
    assert invoice.status == "review_required" and invoice.invoice_number is None
    assert finalize(db, invoice.id, valid).reason == "resolution_required"
    assert finalize(db, invoice.id, data, resolve_review=True).outcome == service.Outcome.REVIEW_REQUIRED
    empty(db)
    assert finalize(db, invoice.id, valid, resolve_review=True).outcome == service.Outcome.ISSUED


@pytest.mark.parametrize("problem", [
    "payment", "amount", "coins", "original", "failed", "refunded", "order", "provider",
    "missing", "payload", "aggregate", "key", "duplicate", "document", "partial",
])
def test_reject_corruption(db, problem):
    invoice = intent(db)
    data = trusted(invoice)
    purchase = db.get(CoinPurchase, invoice.purchase_id)
    event = issue_event(db, invoice)
    if problem == "payment":
        invoice.payment_reference = "pay_private"
    elif problem == "amount":
        invoice.paid_amount = invoice.total_amount = Decimal("49")
    elif problem == "coins":
        invoice.purchased_coins, invoice.package_bonus_coins = 101, 4
    elif problem == "original":
        invoice.original_amount = Decimal("100")
    elif problem == "failed":
        invoice.status = "failed"
    elif problem == "refunded":
        purchase.payment_status = "refunded"
    elif problem == "order":
        purchase.provider_order_id = None
    elif problem == "provider":
        purchase.payment_provider = "other"
    elif problem == "missing":
        db.delete(event)
    elif problem == "payload":
        event.payload = {"invoice_id": str(invoice.id), "email": "private"}
    elif problem == "aggregate":
        event.aggregate_id = uuid4()
    elif problem == "key":
        event.deduplication_key = None
    elif problem == "duplicate":
        db.add(OutboxEvent(aggregate_id=invoice.id, event_type=event.event_type, payload=event.payload))
    elif problem == "document":
        db.add(Document(invoice_id=invoice.id))
    else:
        invoice.tax_snapshot = {"partial": True}
    db.flush()
    with pytest.raises(service.IntegrityConflict) as exc:
        finalize(db, invoice.id, data)
    assert "private" not in str(exc.value)
    assert not rows(db, Sequence)


@pytest.mark.parametrize("change", [
    dict(user_id=uuid4()), dict(purchase_id=uuid4()),
    dict(registration=service.IssuerRegistration("wrong", "27ABCDE1234F1Z5")),
    dict(issued_at=datetime(2001, 1, 1, tzinfo=timezone.utc)), dict(issued_at=datetime.now()),
])
def test_invalid_request_before_allocation(db, change):
    invoice = intent(db)
    with pytest.raises((service.IntegrityConflict, service.InvalidInvocation)):
        finalize(db, invoice.id, replace(trusted(invoice), **change))
    assert invoice.status == "pending"
    empty(db)


def test_stale_identity_map(db):
    invoice = intent(db)
    data = trusted(invoice)
    db.execute(sa.update(WalletInvoice).where(WalletInvoice.id == invoice.id)
               .values(status="review_required").execution_options(synchronize_session=False))
    assert invoice.status == "pending"
    assert finalize(db, invoice.id, data).reason == "resolution_required"
    assert invoice.status == "review_required"
    empty(db)


@pytest.mark.parametrize("damage", ["delete", "version", "artifact"])
def test_document_conflict(db, damage):
    invoice = intent(db)
    result = finalize(db, invoice.id, trusted(invoice))
    document = db.get(Document, result.document_id)
    if damage == "delete":
        db.delete(document)
    elif damage == "version":
        document.template_version = "v2"
    else:
        document.size_bytes = 100
    db.flush()
    with pytest.raises(service.IntegrityConflict):
        finalize(db, invoice.id)
    assert db.get(Sequence, invoice.sequence_id).last_value == 1


def test_issued_immutable(db):
    invoice = intent(db)
    finalize(db, invoice.id, trusted(invoice))
    for statement in (sa.update(WalletInvoice).values(template_version="other"), sa.delete(WalletInvoice)):
        with pytest.raises(sa.exc.IntegrityError) as error, db.begin_nested():
            db.execute(statement.where(WalletInvoice.id == invoice.id))
        assert error.value.orig.sqlstate == "23514"


def test_unexpected_error_is_not_review(db, monkeypatch):
    invoice = intent(db)
    def broken(*args):
        raise RuntimeError("private-marker")
    monkeypatch.setattr(service, "calculate_invoice_financials", broken)
    with pytest.raises(service.FinalizationError, match="unexpected") as error:
        finalize(db, invoice.id, trusted(invoice))
    assert error.value.__context__ is None and invoice.status == "pending"
    empty(db)


def test_concurrency_and_atomic_failures(migration_db, monkeypatch):
    isolated, alembic = migration_db
    alembic("upgrade", "head")
    with Session(isolated) as session, session.begin():
        invoices = [intent(session) for _ in range(6)]
        requests = [(inv.id, trusted(inv)) for inv in invoices]

    def race(batch):
        barrier = Barrier(len(batch), timeout=15)
        def worker(request):
            with Session(isolated) as session, session.begin():
                session.execute(sa.text("SET LOCAL statement_timeout = '20s'"))
                session.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
                pid = session.scalar(sa.text("SELECT pg_backend_pid()"))
                cached = session.get(WalletInvoice, request[0])
                assert cached.status == "pending"
                barrier.wait()
                return pid, finalize(session, *request)
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            futures = [pool.submit(worker, item) for item in batch]
            results = [future.result(timeout=40) for future in futures]
        assert len({pid for pid, result in results}) == len(batch)
        return [result for pid, result in results]

    same = race([requests[0]] * 4)
    assert [r.outcome for r in same].count(service.Outcome.ISSUED) == 1
    assert [r.outcome for r in same].count(service.Outcome.ALREADY_ISSUED) == 3
    assert len({r.document_id for r in same}) == len({r.invoice_number for r in same}) == 1
    different = race(requests[1:5])
    assert sorted(int(r.invoice_number.split("/")[-1]) for r in different) == [2, 3, 4, 5]

    target = requests[-1]
    real = service.allocate_invoice_number
    def fail_allocation(*args, **kwargs):
        raise OverflowError("private-marker")
    def after_allocation(*args, **kwargs):
        assert real(*args, **kwargs).counter == 6
        raise RuntimeError("private-marker")
    def after_invoice(mapper, connection, doc):
        assert connection.scalar(sa.select(WalletInvoice.status).filter_by(id=target[0])) == "issued"
        raise RuntimeError("private-marker")
    def invalid_document(mapper, connection, doc):
        doc.status = "private-marker"

    for failure, expected in [(fail_allocation, service.AllocationFailure),
                              (after_allocation, service.FinalizationError),
                              (after_invoice, service.FinalizationError),
                              (invalid_document, service.PersistenceFailure)]:
        with monkeypatch.context() as patch:
            listener = failure in (after_invoice, invalid_document)
            if listener:
                sa.event.listen(Document, "before_insert", failure)
            else:
                patch.setattr(service, "allocate_invoice_number", failure)
            try:
                with pytest.raises(expected) as error:
                    with Session(isolated) as session, session.begin():
                        finalize(session, *target)
                assert "private-marker" not in str(error.value)
            finally:
                if listener:
                    sa.event.remove(Document, "before_insert", failure)
        with Session(isolated) as observer:
            assert observer.get(WalletInvoice, target[0]).status == "pending"
            assert observer.scalars(sa.select(Sequence)).one().last_value == 5
            assert len(rows(observer, Document)) == 5

    with Session(isolated) as session, session.begin():
        assert finalize(session, *target).invoice_number.endswith("/0006")
    with Session(isolated) as observer:
        invoices = rows(observer, WalletInvoice)
        assert len({i.invoice_number for i in invoices}) == len({i.purchase_id for i in invoices}) == 6
        assert len({d.invoice_id for d in rows(observer, Document) if d.status == "pending"}) == 6
        assert observer.scalars(sa.select(Sequence)).one().last_value == 6
        assert all(e.published_at is None and e.attempts == 0 for e in rows(observer, OutboxEvent))
