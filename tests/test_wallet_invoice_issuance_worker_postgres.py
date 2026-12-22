"""Synthetic rollback fixtures plus an independently migrated database for lock races."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.models import OutboxEvent, WalletInvoice, WalletInvoiceDocument, WalletInvoiceSequence
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services import wallet_invoice_finalization_service as service
from app.services.wallet_service import record_locked_wallet_change
from app.workers import wallet_invoice_issuance_worker as worker
from app.workers.wallet_invoice_issuance_worker import Status
from test_user_management_migrations_postgres import migration_db  # noqa: F401
from test_wallet_invoice_finalization import trusted
from test_wallet_invoice_finalization_postgres import intent, rows
from test_wallet_invoice_intent_postgres import issue_event
from test_wallet_invoice_outbox_postgres import email, generic, insert, queue  # noqa: F401


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(worker.settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)


@pytest.fixture
def sessions(queue, monkeypatch):
    monkeypatch.setattr(worker, "SessionLocal", queue)
    return queue


def seed(factory):
    with factory() as db, db.begin():
        invoice = intent(db)
        return invoice.id, issue_event(db, invoice).id, trusted(invoice)


def expire(factory, identity):
    with factory() as db, db.begin():
        event = db.get(OutboxEvent, identity)
        event.available_at = worker._now(db) - timedelta(seconds=1)
        return event.available_at


def pending(factory, invoice_id, event_id):
    with factory() as db:
        assert db.get(WalletInvoice, invoice_id).status == "pending"
        assert db.get(OutboxEvent, event_id).published_at is None
        assert not rows(db, WalletInvoiceSequence)
        assert not rows(db, WalletInvoiceDocument)


def issued(factory, invoice_id, event_id):
    with factory() as db:
        invoice = db.get(WalletInvoice, invoice_id)
        assert invoice.status == "issued" and invoice.invoice_number.endswith("/0001")
        assert db.get(OutboxEvent, event_id).published_at
        assert db.scalars(sa.select(WalletInvoiceSequence)).one().last_value == 1
        doc = db.scalars(sa.select(WalletInvoiceDocument)).one()
        assert doc.invoice_id == invoice_id and doc.status == "pending"


def forbidden(*args):
    pytest.fail("unexpected resolution or allocation")


def test_mixed_batch(sessions):
    kind = worker.WALLET_INVOICE_ISSUE_EVENT
    others = [insert(sessions, key) for key in (
        "call_cleanup", "account.deletion.email", "reporting.warning", "wallet.invoice.issue.more",
        "wallet.invoice.issue ", "wallet.invoice.unknown")]
    others.append(insert(sessions, kind, -600))
    done = insert(sessions, kind)
    batch = sorted(insert(sessions, kind) for _ in range(3))
    with sessions() as db, db.begin():
        db.get(OutboxEvent, done).published_at = worker._now(db)
        db.execute(sa.update(OutboxEvent).where(OutboxEvent.id.in_(batch))
                   .values(available_at=worker._now(db) - timedelta(minutes=2)))
        db.flush()
        before = [r for r in rows(db, OutboxEvent) if r.id not in batch]
    assert [c.event_id for c in worker.claim_batch(2)] == batch[:2]
    assert worker.claim_batch()[0].event_id == batch[2]
    assert not worker.claim_batch()
    with sessions() as db:
        assert [r for r in rows(db, OutboxEvent) if r.id not in batch] == before


def test_atomic_issue_and_duplicate(sessions):
    invoice, event, data = seed(sessions)
    with sessions() as db, db.begin():
        inv = db.get(WalletInvoice, invoice)
        wallet = Wallet(user_id=inv.user_id, balance_coins=0)
        db.add(wallet)
        db.flush()
        record_locked_wallet_change(db, wallet, inv.total_credited_coins, "purchase", str(uuid4()))
        db.flush()
        before = rows(db, Wallet), rows(db, WalletTransaction)
    assert generic._claim() is None and email._claim() is None
    claim, = worker.claim_batch()
    assert worker.process_claim(claim, lambda _: data).status == Status.ISSUED
    assert worker.process_claim(claim, forbidden).status == Status.STALE
    assert not worker.claim_batch()
    issued(sessions, invoice, event)
    with sessions() as db:
        assert before == (rows(db, Wallet), rows(db, WalletTransaction))


@pytest.mark.parametrize("historical", ["issued", "review_required", "pending"])
def test_review_or_replay(sessions, historical, monkeypatch):
    invoice, event, data = seed(sessions)
    with sessions() as db, db.begin():
        if historical == "issued":
            service.finalize_wallet_invoice(db, invoice, data)
        elif historical == "review_required":
            db.get(WalletInvoice, invoice).status = historical
    monkeypatch.setattr(service, "allocate_invoice_number", forbidden)
    result, = worker.run_once((lambda _: None) if historical == "pending" else forbidden)
    if historical == "issued":
        assert result.status == Status.ALREADY_ISSUED
        issued(sessions, invoice, event)
    else:
        assert result.status == Status.REVIEW_REQUIRED
        with sessions() as db:
            assert db.get(OutboxEvent, event).published_at
            assert db.get(WalletInvoice, invoice).status == "review_required"
            assert not rows(db, WalletInvoiceSequence) and not rows(db, WalletInvoiceDocument)
    assert not worker.claim_batch()


@pytest.mark.parametrize("problem", ["payload", "key", "conflict"])
def test_integrity_hold(sessions, problem):
    invoice, event, data = seed(sessions)
    with sessions() as db, db.begin():
        row = db.get(OutboxEvent, event)
        if problem == "payload":
            row.payload = {"invoice_id": str(uuid4())}
        elif problem == "key":
            row.deduplication_key = "invalid"
        else:
            db.add(OutboxEvent(event_type=row.event_type, aggregate_id=invoice,
                               payload=row.payload, available_at=worker._now(db) + timedelta(days=1)))
        original = row.payload, row.deduplication_key
    result, = worker.run_once(lambda _: data)
    assert result.status == Status.HELD and result.code == "invoice_hold_integrity"
    expire(sessions, event)
    assert not worker.claim_batch()
    pending(sessions, invoice, event)
    with sessions() as db:
        row = db.get(OutboxEvent, event)
        assert (row.payload, row.deduplication_key) == original and row.last_error == result.code


def test_forced_failure_backoff_and_exhaustion(sessions, monkeypatch):
    invoice, event, data = seed(sessions)
    def fail(db, claim):
        assert rows(db, WalletInvoiceDocument)
        raise sa.exc.OperationalError("private", {}, RuntimeError("private"))
    monkeypatch.setattr(worker, "_acknowledge", fail)
    for n in range(1, 6):
        claim, = worker.claim_batch()
        result = worker.process_claim(claim, lambda _: data)
        assert result.status == (Status.RETRY if n < 5 else Status.HELD)
        assert worker.process_claim(claim, forbidden).status == Status.STALE
        pending(sessions, invoice, event)
        assert not worker.claim_batch()
        with sessions() as db:
            row = db.get(OutboxEvent, event)
            assert row.delivery_failures == n and row.last_error == result.code
            if n < 5:
                delay = (row.available_at - worker._now(db)).total_seconds()
                assert 15 * 2 ** (n - 1) - 5 < delay <= 15 * 2 ** (n - 1)
            else:
                assert row.last_error == "invoice_hold_exhausted"
        expire(sessions, event)
    assert not worker.claim_batch()


class Crash(BaseException):
    pass


@pytest.mark.parametrize("point", ["resolution", "allocation", "before_ack", "after_ack"])
def test_restart(sessions, monkeypatch, point):
    invoice, event, data = seed(sessions)
    old, = worker.claim_batch()
    def die(*args, **kwargs):
        raise Crash()
    with monkeypatch.context() as patch:
        if point == "allocation":
            allocate = service.allocate_invoice_number
            def crash(*args, **kwargs):
                allocate(*args, **kwargs)
                die()
            patch.setattr(service, "allocate_invoice_number", crash)
        elif point in ("before_ack", "after_ack"):
            ack = worker._acknowledge
            def crash(db, claim):
                if point == "after_ack":
                    ack(db, claim)
                die()
            patch.setattr(worker, "_acknowledge", crash)
        with pytest.raises(Crash):
            worker.process_claim(old, die if point == "resolution" else lambda _: data)
    pending(sessions, invoice, event)
    assert not worker.claim_batch()
    past = expire(sessions, event)
    assert worker.process_claim(replace(old, lease_until=past), forbidden).status == Status.STALE
    new, = worker.claim_batch()
    assert new.attempt == old.attempt + 1
    assert worker.process_claim(old, forbidden).status == Status.STALE
    assert worker.process_claim(new, lambda _: data).status == Status.ISSUED
    issued(sessions, invoice, event)


def test_expiry_at_ack_rolls_back(sessions, monkeypatch):
    invoice, event, data = seed(sessions)
    ack = worker._acknowledge
    def expired(db, claim):
        past = worker._now(db) - timedelta(seconds=1)
        db.execute(sa.update(OutboxEvent).where(OutboxEvent.id == event).values(available_at=past))
        ack(db, replace(claim, lease_until=past))
    monkeypatch.setattr(worker, "_acknowledge", expired)
    result, = worker.run_once(lambda _: data)
    assert result.status == Status.STALE
    pending(sessions, invoice, event)


def test_abandonment_cap(sessions):
    invoice, event, _ = seed(sessions)
    for attempt in range(worker.MAX_CLAIMS):
        assert worker.claim_batch()[0].attempt == attempt + 1
        expire(sessions, event)
    assert not worker.claim_batch()
    pending(sessions, invoice, event)


def test_disabled_mid_claim(sessions, monkeypatch):
    invoice, event, data = seed(sessions)
    def disable(identity):
        assert identity.invoice_id == invoice
        monkeypatch.setattr(worker.settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
        return data
    assert worker.run_once(disable)[0].status == Status.DISABLED
    pending(sessions, invoice, event)
    monkeypatch.setattr(worker.settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    expire(sessions, event)
    assert worker.run_once(lambda _: data)[0].status == Status.ISSUED


def test_independent_claims_and_stale_completion(migration_db, monkeypatch):
    engine, migrate = migration_db
    migrate("upgrade", "head")
    @sa.event.listens_for(engine, "begin")
    def bounded(connection):
        connection.exec_driver_sql("SET LOCAL lock_timeout = '4s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
    factory = sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    invoice, event, data = seed(factory)
    with factory.begin() as lock:
        lock.get(OutboxEvent, event, with_for_update=True)
        assert not worker.claim_batch()
    barrier = Barrier(2, timeout=10)
    def compete():
        barrier.wait()
        return worker.claim_batch()
    started, release = Event(), Event()
    def pause(identity):
        started.set()
        assert release.wait(12)
        return data
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        old, = [c for f in futures for c in f.result(timeout=15)]
        with monkeypatch.context() as patch:
            patch.setattr(service, "allocate_invoice_number", forbidden)
            future = pool.submit(worker.process_claim, old, pause)
            try:
                assert started.wait(10)
                expire(factory, event)
                new, = worker.claim_batch()
                assert worker._record_failure(old, worker._RETRY).status == Status.STALE
            finally:
                release.set()
            assert future.result(timeout=15).status == Status.STALE
    pending(factory, invoice, event)
    assert worker.process_claim(new, lambda _: data).status == Status.ISSUED
    issued(factory, invoice, event)
