"""Opt-in PostgreSQL checks for calls constraints and database triggers.

Set CALLS_TEST_DATABASE_URL to a migrated, disposable database whose name ends
in ``_test``. These checks are skipped when no dedicated test database is set.
"""

import os
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.call_validation import CallValidationError
from app.models import Call, Host, User


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")

    engine = create_engine(database_url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a database ending in _test")
    if "calls" not in inspect(engine).get_table_names():
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must be upgraded to the calls revision")
    yield engine
    engine.dispose()


@pytest.fixture
def db(postgres_engine):
    with postgres_engine.connect() as connection:
        transaction = connection.begin()
        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def make_parties(db):
    caller = User(email=f"call-test-{uuid4().hex}@example.com")
    host_user = User(email=f"host-user-{uuid4().hex}@example.com")
    db.add_all([caller, host_user])
    db.flush()
    host = Host(user_id=host_user.id)
    db.add(host)
    db.flush()
    return caller, host_user, host


def make_call(db, caller, host, *, room_name=None, status=None):
    values = {}
    if status is not None:
        values["status"] = status
    call = Call(
        caller_id=caller.id,
        host_id=host.id,
        room_name=room_name or f"call-{uuid4().hex}",
        call_type="audio",
        coins_per_minute=10,
        **values,
    )
    db.add(call)
    db.flush()
    return call


def test_postgres_call_defaults_uuid_and_timestamps(db):
    caller, _host_user, host = make_parties(db)
    call = make_call(db, caller, host)
    assert call.id is not None
    assert call.status == "initiated"
    assert call.duration_seconds == 0
    assert call.coins_charged == 0
    assert call.host_earnings == Decimal("0.00")
    assert call.created_at is not None
    assert call.updated_at is not None


def test_postgres_room_name_is_unique(db):
    caller, _host_user, host = make_parties(db)
    room_name = f"unique-{uuid4().hex}"
    make_call(db, caller, host, room_name=room_name)
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            make_call(db, caller, host, room_name=room_name)


def test_postgres_party_foreign_keys_and_self_host_trigger(db):
    caller, host_user, host = make_parties(db)
    make_call(db, caller, host)

    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(
                Call(
                    caller_id=uuid4(),
                    host_id=host.id,
                    room_name=f"invalid-caller-{uuid4().hex}",
                    call_type="audio",
                    coins_per_minute=10,
                )
            )
            db.flush()

    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(
                Call(
                    caller_id=caller.id,
                    host_id=uuid4(),
                    room_name=f"invalid-host-{uuid4().hex}",
                    call_type="audio",
                    coins_per_minute=10,
                )
            )
            db.flush()

    # Raw SQL bypasses the ORM before_flush identity guard and must hit the trigger.
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(
                text(
                    "INSERT INTO calls "
                    "(caller_id, host_id, room_name, call_type, coins_per_minute) "
                    "VALUES (:caller_id, :host_id, :room_name, 'audio', 10)"
                ),
                {
                    "caller_id": host_user.id,
                    "host_id": host.id,
                    "room_name": f"self-call-{uuid4().hex}",
                },
            )

    with pytest.raises(CallValidationError, match="own host profile"):
        with db.begin_nested():
            db.add(
                Call(
                    caller_id=host_user.id,
                    host_id=host.id,
                    room_name=f"self-call-orm-{uuid4().hex}",
                    call_type="audio",
                    coins_per_minute=10,
                )
            )
            db.flush()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("call_type", "text"),
        ("status", "unknown"),
        ("duration_seconds", -1),
        ("coins_per_minute", 0),
        ("coins_charged", -1),
        ("host_earnings", Decimal("-0.01")),
    ],
)
def test_postgres_check_constraints_reject_invalid_call_values(db, column, value):
    caller, _host_user, host = make_parties(db)
    valid_values = {
        "caller_id": caller.id,
        "host_id": host.id,
        "room_name": f"invalid-{uuid4().hex}",
        "call_type": "audio",
        "status": "initiated",
        "duration_seconds": 0,
        "coins_per_minute": 10,
        "coins_charged": 0,
        "host_earnings": Decimal("0.00"),
    }
    valid_values[column] = value
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(
                text(
                    "INSERT INTO calls "
                    "(caller_id, host_id, room_name, call_type, status, "
                    "duration_seconds, coins_per_minute, coins_charged, host_earnings) "
                    "VALUES (:caller_id, :host_id, :room_name, :call_type, :status, "
                    ":duration_seconds, :coins_per_minute, :coins_charged, :host_earnings)"
                ),
                valid_values,
            )


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("initiated", "ringing"),
        ("ringing", "accepted"),
        ("accepted", "ended"),
        ("ringing", "rejected"),
        ("ringing", "cancelled"),
        ("ringing", "failed"),
        ("accepted", "failed"),
    ],
)
def test_postgres_allowed_status_transitions(db, start, end):
    caller, _host_user, host = make_parties(db)
    call = make_call(db, caller, host, status=start)
    call.status = end
    db.flush()


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("rejected", "accepted"),
        ("cancelled", "accepted"),
        ("ended", "ringing"),
        ("failed", "accepted"),
        ("accepted", "ringing"),
    ],
)
def test_postgres_direct_sql_cannot_bypass_status_trigger(db, start, end):
    caller, _host_user, host = make_parties(db)
    call = make_call(db, caller, host, status=start)
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(
                text("UPDATE calls SET status = :status WHERE id = :call_id"),
                {"status": end, "call_id": call.id},
            )


def test_postgres_direct_sql_update_refreshes_updated_at(db):
    caller, _host_user, host = make_parties(db)
    call = make_call(db, caller, host)
    db.execute(
        text("UPDATE calls SET updated_at = '2000-01-01' WHERE id = :call_id"),
        {"call_id": call.id},
    )
    updated = db.scalar(
        text("SELECT updated_at FROM calls WHERE id = :call_id"),
        {"call_id": call.id},
    )
    assert updated.year > 2000
