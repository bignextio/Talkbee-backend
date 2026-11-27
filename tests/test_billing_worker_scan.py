"""Verify that the billing worker does not starve calls beyond one page."""
import asyncio
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Call, Host, User
from app.workers import call_billing_worker


def test_postgres_scan_paginates_all_calls_with_identical_creation_time(monkeypatch):
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")

    with engine.connect() as connection:
        transaction = connection.begin()
        sessions = sessionmaker(bind=connection, join_transaction_mode="create_savepoint")
        try:
            with sessions() as db:
                caller = User(email=f"scan-caller-{uuid4().hex}@example.com")
                host_user = User(email=f"scan-host-{uuid4().hex}@example.com")
                db.add_all((caller, host_user))
                db.flush()
                host = Host(user_id=host_user.id)
                db.add(host)
                db.flush()
                timestamp = datetime.now(timezone.utc)
                calls = [
                    Call(
                        caller_id=caller.id,
                        host_id=host.id,
                        room_name=f"scan-{uuid4().hex}",
                        call_type="audio",
                        coins_per_minute=10,
                        status="ended",
                        connected_at=timestamp,
                        created_at=timestamp,
                    )
                    for _ in range(201)
                ]
                db.add_all(calls)
                db.flush()
                expected = {call.id for call in calls}
                db.commit()
            monkeypatch.setattr(call_billing_worker, "SessionLocal", sessions)
            first = call_billing_worker._candidate_calls()
            second = call_billing_worker._candidate_calls(after=first[-1])
            assert len(first) == 200
            assert len(second) == 1
            assert {call_id for _, call_id in first + second} == expected
            assert call_billing_worker._candidate_calls(after=second[-1]) == []
        finally:
            transaction.rollback()
    engine.dispose()


def test_worker_cycle_processes_all_pages_and_retries_pending_cleanup(monkeypatch):
    timestamp = datetime.now(timezone.utc)
    first_id, second_id = uuid4(), uuid4()
    first = (timestamp, first_id)
    second = (timestamp, second_id)
    visited = []
    cleanup = []

    def candidates(after, until):
        assert until >= timestamp
        if after is None:
            return [first]
        if after == first:
            return [second]
        return []

    def process(call_id):
        visited.append(call_id)
        return "termination_pending" if call_id == second_id else "not_due"

    monkeypatch.setattr(call_billing_worker, "_candidate_calls", candidates)
    monkeypatch.setattr(call_billing_worker, "_process_interval", process)
    monkeypatch.setattr(call_billing_worker, "_ensure_cleanup_event", cleanup.append)
    asyncio.run(call_billing_worker._run_cycle())
    assert visited == [first_id, second_id]
    assert cleanup == [second_id]
