"""Transactional PostgreSQL checks using synthetic, unapproved scopes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    OutboxEvent, WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery,
    WalletInvoiceSequence as Sequence,
)
from app.services.wallet_invoice_numbering_service import (
    NumberingPolicy, allocate_invoice_number,
)
from app.services.wallet_invoice_pdf_service import attachment_filename
from test_user_management_migrations_postgres import migration_db  # noqa: F401
from test_wallet_invoice_intent_postgres import engine  # noqa: F401


ISSUE = datetime(2026, 3, 31, 18, 30, tzinfo=timezone.utc)


@pytest.fixture
def policy(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    return NumberingPolicy(issuer_scope="test-" + uuid4().hex, series="EMT")


@pytest.fixture
def db(engine):
    with Session(engine) as session, session.begin():
        try:
            yield session
        finally:
            session.rollback()


def allocate(db, policy, when=ISSUE):
    return allocate_invoice_number(db, policy, issued_at=when)


def counts(db):
    return tuple(db.scalar(sa.select(sa.func.count()).select_from(model)) for model in (
        WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery, OutboxEvent,
    ))


def test_disabled_before_session_access(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    session = Mock(spec=Session)
    with pytest.raises(RuntimeError, match="disabled"):
        allocate(session, NumberingPolicy(issuer_scope="test", series="EMT"))
    assert not session.mock_calls


def test_transaction_required(engine, policy):
    with Session(engine) as session:
        with pytest.raises(RuntimeError, match="transaction"):
            allocate(session, policy)
        assert not session.in_transaction()


def test_consecutive_non_idempotent_and_no_other_records(db, policy):
    before = counts(db)
    transaction = db.get_transaction()
    a, b = allocate(db, policy), allocate(db, policy)
    assert a.sequence_id == b.sequence_id
    assert (a.counter, b.counter) == (1, 2)
    assert a.period == b.period == "2026-2027"
    assert a.invoice_number == "EMT/26-27/0001"
    assert b.invoice_number == "EMT/26-27/0002"
    assert attachment_filename(a.invoice_number) == "EMT-26-27-0001.pdf"
    with pytest.raises(FrozenInstanceError):
        a.counter = 3
    assert transaction is db.get_transaction() and transaction.is_active
    assert db.get(Sequence, a.sequence_id).last_value == 2
    assert counts(db) == before


def test_independent_scopes(db, policy):
    first = allocate(db, policy)
    issuer = allocate(db, replace(policy, issuer_scope=policy.issuer_scope + "-other"))
    series = allocate(db, replace(policy, series="XYZ"))
    prior = allocate(db, policy, ISSUE.replace(minute=29, second=59, microsecond=999999))
    assert prior.period == "2025-2026"
    assert prior.invoice_number == "EMT/25-26/0001"
    assert first.invoice_number == issuer.invoice_number
    assert series.invoice_number == "XYZ/26-27/0001"
    assert len({v.sequence_id for v in (first, issuer, series, prior)}) == 4
    assert allocate(db, policy).counter == 2


def test_bad_inputs_do_not_initialize_or_increment(db, policy):
    with pytest.raises(ValueError):
        allocate(db, policy, ISSUE.replace(tzinfo=None))
    assert db.scalar(sa.select(Sequence.id).filter_by(issuer_scope=policy.issuer_scope)) is None
    result = allocate(db, policy)
    with pytest.raises(ValueError):
        allocate(db, None)
    with pytest.raises(ValueError):
        allocate(db, policy, None)
    assert db.get(Sequence, result.sequence_id, populate_existing=True).last_value == 1


@pytest.mark.parametrize("series,limit", [("EMT", 999999), ("ABCDE", 9999)])
def test_exhaustion_preserves_last_value(db, policy, series, limit):
    policy = replace(policy, series=series)
    row = Sequence(issuer_scope=policy.issuer_scope, series=series, period="2026-2027",
                   last_value=limit - 1)
    db.add(row)
    db.flush()
    last = allocate(db, policy)
    assert last.counter == limit and len(last.invoice_number) == 16
    for _ in range(2):
        with pytest.raises(OverflowError):
            allocate(db, policy)
        assert not db.dirty and row.last_value == limit
        db.refresh(row)
        assert row.last_value == limit


def test_dirty_sequence_rejected(db, policy):
    first = allocate(db, policy)
    row = db.get(Sequence, first.sequence_id)
    row.last_value = 888
    with pytest.raises(RuntimeError, match="unflushed"):
        allocate(db, policy)
    db.refresh(row)
    assert row.last_value == 1


@pytest.mark.parametrize("change", [
    dict(issuer_scope="other"), dict(series="XYZ"), dict(period="2027-2028"), dict(last_value=0),
])
def test_database_protects_scope_and_decrement(db, policy, change):
    result = allocate(db, policy)
    with pytest.raises(sa.exc.IntegrityError) as error:
        with db.begin_nested():
            db.execute(sa.update(Sequence).where(Sequence.id == result.sequence_id).values(**change))
    assert error.value.orig.sqlstate == "23514"
    assert allocate(db, policy).counter == 2


def test_first_allocation_rollback(engine, policy):
    with Session(engine) as session:
        session.begin()
        result = allocate(session, policy)
        session.rollback()
    with Session(engine) as observer:
        assert observer.get(Sequence, result.sequence_id) is None
        assert allocate(observer, policy).counter == 1


def test_concurrent_commits_and_rollback(migration_db, policy):
    # Only this separate disposable database receives committed test allocations.
    isolated, alembic = migration_db
    alembic("upgrade", "head")
    workers = 6
    ready = Barrier(workers, timeout=20)

    def attempt(_):
        with Session(isolated) as session, session.begin():
            session.execute(sa.text("SET LOCAL lock_timeout = '15s'"))
            pid = session.scalar(sa.text("SELECT pg_backend_pid()"))
            cached = session.scalar(sa.select(Sequence))
            ready.wait()
            result = allocate(session, policy)
            if cached is not None:
                assert cached.last_value == result.counter
            return pid, result

    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for batch in range(2):
            completed = list(pool.map(attempt, range(workers)))
            assert len({pid for pid, _ in completed}) == workers
            assert sorted(r.counter for _, r in completed) == list(
                range(batch * workers + 1, (batch + 1) * workers + 1))
            results.extend(r for _, r in completed)
    assert len({r.invoice_number for r in results}) == 12
    assert len({r.sequence_id for r in results}) == 1

    with Session(isolated) as session:
        session.begin()
        assert allocate(session, policy).counter == 13
        session.rollback()

    with pytest.raises(sa.exc.IntegrityError) as exc:
        with Session(isolated) as session, session.begin():
            allocation = allocate(session, policy)
            assert allocation.counter == 13
            session.execute(sa.update(Sequence).where(Sequence.id == allocation.sequence_id)
                            .values(last_value=0))
    assert exc.value.orig.sqlstate == "23514"

    with Session(isolated) as observer:
        row = observer.scalars(sa.select(Sequence)).one()
        assert row.last_value == 12
        assert counts(observer) == (0, 0, 0, 0)
        assert allocate(observer, policy).counter == 13
