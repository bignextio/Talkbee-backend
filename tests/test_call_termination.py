"""Call termination schema checks and opt-in PostgreSQL lifecycle tests."""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session

from app.models import Call, Host, User
from app.models.outbox_event import OutboxEvent
from app.schemas.call import CallEndReason, EndCallRequest
from app.services.call_service import _end_call


def test_end_call_request_defaults_to_user_ended():
    assert EndCallRequest().reason is CallEndReason.USER_ENDED


@pytest.mark.parametrize("reason", ["caller_disconnected", "host_disconnected", "connection_failed", "admin_terminated"])
def test_end_call_request_accepts_documented_reasons_for_internal_validation(reason):
    assert EndCallRequest(reason=reason).reason.value == reason


def test_end_call_request_rejects_unknown_reason_and_extra_client_data():
    with pytest.raises(ValidationError):
        EndCallRequest(reason="client_says_disconnected")
    with pytest.raises(ValidationError):
        EndCallRequest(reason="user_ended", duration_seconds=900)


def test_invalid_call_uuid_is_not_found():
    class NoopSession:
        def rollback(self):
            pass

    with pytest.raises(HTTPException) as error:
        _end_call(NoopSession(), "not-a-uuid", None, CallEndReason.USER_ENDED)
    assert error.value.status_code == 404


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(database_url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")
    required = {"connected_at", "termination_requested_at", "termination_completed_at"}
    if not required.issubset({column["name"] for column in inspect(engine).get_columns("calls")}):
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


def make_call(db, *, status="accepted", connected=True):
    caller = User(email=f"end-caller-{uuid4().hex}@example.com")
    host_user = User(email=f"end-host-{uuid4().hex}@example.com")
    db.add_all([caller, host_user])
    db.flush()
    host = Host(user_id=host_user.id)
    db.add(host)
    db.flush()
    call = Call(
        caller_id=caller.id,
        host_id=host.id,
        room_name=f"end-{uuid4().hex}",
        call_type="audio",
        coins_per_minute=10,
        status=status,
        connected_at=datetime.now(timezone.utc) - timedelta(seconds=75) if connected else None,
    )
    db.add(call)
    db.flush()
    return caller, host_user, host, call


@pytest.mark.parametrize("participant", ["caller", "host"])
def test_postgres_participant_can_end_accepted_call_with_connected_duration(db, participant):
    caller, host_user, _host, call = make_call(db)
    user = caller if participant == "caller" else host_user
    result = _end_call(db, call.id, user, CallEndReason.USER_ENDED)
    db.refresh(call)
    assert result[1:3] == ("ended", call.duration_seconds)
    assert 75 <= call.duration_seconds <= 77
    assert call.ended_at is not None and call.ended_at.tzinfo is not None
    assert call.termination_requested_at is not None
    assert db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.aggregate_id == call.id, OutboxEvent.event_type == "call_ended")) == 2
    assert db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.aggregate_id == call.id, OutboxEvent.event_type == "call_cleanup")) == 1


def test_postgres_unconnected_call_ends_with_zero_duration_and_duplicate_is_stable(db):
    caller, _host_user, _host, call = make_call(db, connected=False)
    first = _end_call(db, call.id, caller, CallEndReason.USER_ENDED)
    original_ended_at = first[3]
    duplicate = _end_call(db, call.id, caller, CallEndReason.USER_ENDED)
    assert first[2] == 0
    assert duplicate[2] == 0
    assert duplicate[3] == original_ended_at
    events = db.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == call.id, OutboxEvent.event_type == "call_ended")).all()
    assert len(events) == 2


def test_postgres_rejects_nonparticipant_and_nonaccepted_call(db):
    caller, _host_user, _host, call = make_call(db)
    outsider = User(email=f"end-outsider-{uuid4().hex}@example.com")
    db.add(outsider)
    db.flush()
    with pytest.raises(HTTPException) as error:
        _end_call(db, call.id, outsider, CallEndReason.USER_ENDED)
    assert error.value.status_code == 403

    ringing_caller, _host_user, _host, ringing_call = make_call(db, status="ringing")
    with pytest.raises(HTTPException) as error:
        _end_call(db, ringing_call.id, ringing_caller, CallEndReason.USER_ENDED)
    assert error.value.status_code == 409


def test_postgres_participant_cannot_claim_internal_or_admin_reason(db):
    caller, _host_user, _host, call = make_call(db)
    db.commit()
    for reason in (CallEndReason.CALLER_DISCONNECTED, CallEndReason.ADMIN_TERMINATED):
        with pytest.raises(HTTPException) as error:
            _end_call(db, call.id, caller, reason)
        assert error.value.status_code == 403
