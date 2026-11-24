"""Opt-in transactional billing checks on a migrated disposable PostgreSQL DB."""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.models import Call, Host, User, Wallet
from app.models.host_earning import HostEarning
from app.models.wallet_transaction import WalletTransaction
from app.services import billing_service


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")
    required = {"wallets", "wallet_transactions", "host_earnings"}
    if not required.issubset(inspect(engine).get_table_names()):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must be upgraded through the billing revision")
    yield engine
    engine.dispose()


@pytest.fixture
def db(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            outer.rollback()


def make_connected_call(db, *, rate=10, balance=100):
    caller = User(email=f"billing-{uuid4().hex}@example.com")
    host_user = User(email=f"billing-host-{uuid4().hex}@example.com")
    db.add_all([caller, host_user])
    db.flush()
    host = Host(user_id=host_user.id)
    db.add(host)
    db.flush()
    wallet = Wallet(user_id=caller.id, balance_coins=balance)
    db.add(wallet)
    connected_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    call = Call(
        caller_id=caller.id,
        host_id=host.id,
        room_name=f"billing-{uuid4().hex}",
        call_type="audio",
        status="accepted",
        coins_per_minute=rate,
        connected_at=connected_at,
        caller_joined_at=connected_at,
        host_joined_at=connected_at,
    )
    db.add(call)
    db.flush()
    return caller, host, wallet, call, connected_at


@pytest.mark.parametrize(("rate", "charged", "host_coins", "platform_coins"), [(10, 10, 5, 5), (9, 9, 4, 5), (11, 11, 5, 6)])
def test_postgres_billing_interval_commits_wallet_ledger_and_split(db, rate, charged, host_coins, platform_coins):
    _caller, _host, wallet, call, connected_at = make_connected_call(db, rate=rate)
    now = connected_at + timedelta(seconds=59)
    result = billing_service.process_next_billing_interval(db, call.id, now)
    assert result == "billed"
    db.refresh(wallet)
    db.refresh(call)
    assert wallet.balance_coins == 100 - charged
    assert call.coins_charged == charged
    assert call.host_earnings_coins == host_coins
    assert call.platform_revenue_coins == platform_coins
    transaction = db.scalar(select(WalletTransaction).where(WalletTransaction.call_id == call.id))
    earning = db.scalar(select(HostEarning).where(HostEarning.call_id == call.id))
    assert transaction.idempotency_key == f"call:{call.id}:billing_interval:0"
    assert (transaction.balance_before, transaction.balance_after) == (100, 100 - charged)
    assert (earning.billing_interval, earning.coins_earned, earning.status) == (0, host_coins, "pending")


def test_postgres_second_interval_is_not_billed_before_its_start(db):
    _caller, _host, wallet, call, connected_at = make_connected_call(db, rate=10)
    assert billing_service.process_next_billing_interval(db, call.id, connected_at) == "billed"
    assert billing_service.process_next_billing_interval(db, call.id, connected_at + timedelta(seconds=59)) == "not_due"
    db.refresh(wallet)
    assert wallet.balance_coins == 90
    assert len(db.scalars(select(WalletTransaction).where(WalletTransaction.call_id == call.id)).all()) == 1


def test_postgres_insufficient_balance_requests_termination_without_debit(db):
    _caller, _host, wallet, call, connected_at = make_connected_call(db, rate=10, balance=0)
    result = billing_service.process_next_billing_interval(db, call.id, connected_at)
    assert result == "insufficient_balance"
    db.refresh(wallet)
    db.refresh(call)
    assert wallet.balance_coins == 0
    assert call.termination_reason == "insufficient_balance"
    assert call.termination_requested_at is not None
    assert db.scalar(select(WalletTransaction.id).where(WalletTransaction.call_id == call.id)) is None
