"""Call history validation and opt-in PostgreSQL query tests."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.models import Call, Host, User, Wallet
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models.host_earning import HostEarning
from app.models.wallet_transaction import WalletTransaction
from app.services.call_history_service import _display_status, get_active_calls, get_call_details, get_call_history


@pytest.mark.parametrize(("status", "failure", "expected"), [
    ("ended", None, "completed"),
    ("failed", "no_answer", "missed"),
    ("failed", "host_unavailable", "failed"),
    ("rejected", "host_rejected", "rejected"),
    ("cancelled", None, "cancelled"),
])
def test_call_display_classification_uses_persisted_status(status, failure, expected):
    assert _display_status(SimpleNamespace(status=status, failure_reason=failure)) == expected


def test_history_service_rejects_invalid_date_ranges_and_naive_datetimes():
    user = SimpleNamespace(id=uuid4())
    with pytest.raises(HTTPException) as error:
        get_call_history(None, user, start_date=datetime(2026, 1, 2, tzinfo=timezone.utc), end_date=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        get_call_history(None, user, start_date=datetime(2026, 1, 1))
    assert error.value.status_code == 422


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(database_url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")
    required = {"calls", "hosts", "users", "wallet_transactions", "host_earnings"}
    if not required.issubset(inspect(engine).get_table_names()):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must be upgraded through the billing revision")
    yield engine
    engine.dispose()


@pytest.fixture
def db(postgres_engine):
    with postgres_engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def make_parties(db):
    caller = User(email=f"history-caller-{uuid4().hex}@example.com", name="Caller", profile_picture="https://example.com/caller.jpg")
    host_user = User(email=f"history-host-{uuid4().hex}@example.com", name="Host account")
    db.add_all([caller, host_user])
    db.flush()
    host = Host(user_id=host_user.id, display_name="Host display", profile_picture="https://example.com/host.jpg", is_active=True, audio_enabled=True)
    db.add(host)
    db.flush()
    return caller, host_user, host


def make_call(db, caller, host, *, status="ended", call_type="audio", created_at=None, failure_reason=None):
    call = Call(
        caller_id=caller.id, host_id=host.id, room_name=f"history-{uuid4().hex}",
        call_type=call_type, status=status, coins_per_minute=10,
        coins_charged=20 if status == "ended" else 0,
        host_earnings_coins=10 if status == "ended" else 0,
        platform_revenue_coins=10 if status == "ended" else 0,
        duration_seconds=120 if status == "ended" else 0,
        failure_reason=failure_reason,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(call)
    db.flush()
    return call


def test_postgres_history_is_scoped_role_aware_paginated_and_filterable(db):
    caller, _host_user, host = make_parties(db)
    now = datetime.now(timezone.utc)
    older = make_call(db, caller, host, created_at=now - timedelta(days=1))
    newer = make_call(db, caller, host, call_type="video", created_at=now)
    missed = make_call(db, caller, host, status="failed", failure_reason="no_answer", created_at=now - timedelta(hours=1))
    outsider, _other_host_user, _other_host = make_parties(db)

    page = get_call_history(db, caller, page=1, limit=1)
    assert page["data"]["pagination"] == {"page": 1, "limit": 1, "total": 3, "total_pages": 3, "has_next": True, "has_previous": False}
    item = page["data"]["items"][0]
    assert item.id == newer.id
    assert item.participant.model_dump() == {"id": host.user_id, "name": "Host display", "profile_image": "https://example.com/host.jpg", "role": "host"}
    assert item.coins_charged == 20 and item.host_earnings_coins is None

    host_page = get_call_history(db, host.user, status="ended", call_type="audio")
    assert [entry.id for entry in host_page["data"]["items"]] == [older.id]
    host_item = host_page["data"]["items"][0]
    assert host_item.participant.id == caller.id and host_item.participant.role == "caller"
    assert host_item.host_earnings_coins == 10 and host_item.coins_charged is None

    assert get_call_history(db, outsider)["data"]["pagination"]["total"] == 0
    missed_page = get_call_history(db, caller, status="missed")
    assert missed_page["data"]["items"][0].id == missed.id
    assert missed_page["data"]["items"][0].display_status == "missed"
    assert get_call_history(db, caller, start_date=now - timedelta(minutes=30))["data"]["pagination"]["total"] == 1


def test_postgres_details_are_private_and_return_only_viewers_ledger(db):
    caller, host_user, host = make_parties(db)
    call = make_call(db, caller, host)
    wallet = Wallet(user_id=caller.id, balance_coins=0)
    db.add(wallet)
    db.flush()
    db.add(WalletTransaction(
        wallet_id=wallet.id, user_id=caller.id, call_id=call.id,
        transaction_type="debit", amount_coins=10, balance_before=100,
        balance_after=90, idempotency_key=f"history-{uuid4().hex}",
    ))
    db.add(HostEarning(host_id=host.id, call_id=call.id, billing_interval=0, coins_earned=5, status="pending"))
    db.flush()

    caller_details = get_call_details(db, caller, call.id)["data"]
    assert caller_details.coins_charged == 20 and caller_details.host_earnings_coins is None
    assert [txn.transaction_type for txn in caller_details.financial_transactions] == ["debit"]
    assert caller_details.participant.id == host_user.id

    host_details = get_call_details(db, host_user, call.id)["data"]
    assert host_details.host_earnings_coins == 10 and host_details.coins_charged is None
    assert [(txn.transaction_type, txn.amount_coins) for txn in host_details.financial_transactions] == [("earning", 5)]
    assert host_details.participant.id == caller.id

    outsider, _other_host_user, _other_host = make_parties(db)
    with pytest.raises(HTTPException) as error:
        get_call_details(db, outsider, call.id)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        get_call_details(db, caller, uuid4())
    assert error.value.status_code == 404


def test_postgres_active_calls_are_scoped_for_both_participants_even_if_host_inactive(db):
    caller, host_user, host = make_parties(db)
    active = make_call(db, caller, host, status="accepted")
    make_call(db, caller, host, status="ended")
    other_caller, other_host_user, other_host = make_parties(db)
    make_call(db, other_caller, other_host, status="ringing")
    host.is_active = False
    db.flush()

    caller_items = get_active_calls(db, caller)["data"]
    host_items = get_active_calls(db, host_user)["data"]
    assert [item.id for item in caller_items] == [active.id]
    assert [item.id for item in host_items] == [active.id]
    assert caller_items[0].participant.role == "host"
    assert host_items[0].participant.role == "caller"
    assert caller_items[0].host_earnings_coins is None
    assert host_items[0].coins_charged is None
    assert get_active_calls(db, other_host_user)["data"][0].id != active.id
    outsider = User(email=f"active-outsider-{uuid4().hex}@example.com")
    db.add(outsider)
    db.flush()
    assert get_active_calls(db, outsider)["data"] == []


def test_postgres_active_calls_endpoint_is_authenticated_and_scoped(db):
    caller, host_user, host = make_parties(db)
    call = make_call(db, caller, host, status="accepted")
    outsider, _other_host_user, _other_host = make_parties(db)
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        assert client.get("/api/v1/calls/active").status_code == 401
        for user, role in ((caller, "host"), (host_user, "caller")):
            app.dependency_overrides[get_current_user] = lambda user=user: user
            response = client.get("/api/v1/calls/active")
            assert response.status_code == 200
            assert [item["id"] for item in response.json()["data"]] == [str(call.id)]
            assert response.json()["data"][0]["participant"]["role"] == role
        app.dependency_overrides[get_current_user] = lambda: outsider
        assert client.get("/api/v1/calls/active").json()["data"] == []
    finally:
        app.dependency_overrides.clear()
