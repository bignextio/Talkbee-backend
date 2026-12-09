"""PostgreSQL tests for concurrent webhook deduplication and cleanup retries."""
import asyncio
import base64
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from livekit import api
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import sessionmaker

from app.api.routes import livekit_webhooks
from app.models import Call, Host, User
from app.models.referral import ReferralCode
from app.models.outbox_event import OutboxEvent
from app.models.livekit_webhook_event import LiveKitWebhookEvent
from app.services import call_termination_service
from app.workers import call_billing_worker


@pytest.fixture
def call_factory(monkeypatch):
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable database ending in _test")
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(call_billing_worker, "SessionLocal", sessions)
    monkeypatch.setattr(call_termination_service, "SessionLocal", sessions)
    monkeypatch.setattr(livekit_webhooks, "SessionLocal", sessions)
    with sessions.begin() as db:
        caller = User(email=f"cleanup-caller-{uuid4().hex}@example.com")
        host_user = User(email=f"cleanup-host-{uuid4().hex}@example.com")
        db.add_all([caller, host_user])
        db.flush()
        host = Host(user_id=host_user.id)
        db.add(host)
        db.flush()
        call = Call(
            caller_id=caller.id,
            host_id=host.id,
            room_name=f"cleanup-{uuid4().hex}",
            call_type="audio",
            coins_per_minute=10,
            status="accepted",
            connected_at=datetime.now(timezone.utc),
            termination_requested_at=datetime.now(timezone.utc),
            termination_reason="user_ended",
        )
        db.add(call)
        db.flush()
        values = (call.id, call.room_name)
        caller_id, host_id, host_user_id = caller.id, host.id, host_user.id
    try:
        yield sessions, values
    finally:
        try:
            with sessions.begin() as db:
                db.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.aggregate_id == values[0]
                    )
                )
                db.execute(
                    delete(LiveKitWebhookEvent).where(
                        LiveKitWebhookEvent.id.startswith(
                            str(values[0])
                        )
                    )
                )
                db.execute(
                    delete(Call).where(
                        Call.id == values[0]
                    )
                )
                db.execute(
                    delete(Host).where(
                        Host.id == host_id
                    )
                )

                # Remove automatically generated referral codes
                # before deleting the associated test users.
                db.execute(
                    delete(ReferralCode).where(
                        ReferralCode.user_id.in_(
                            (caller_id, host_user_id)
                        )
                    )
                )

                db.execute(
                    delete(User).where(
                        User.id.in_(
                            (caller_id, host_user_id)
                        )
                    )
                )
        finally:
            engine.dispose()

def test_cleanup_backfill_serializes_with_existing_call_lock(call_factory):
    sessions, (call_id, _room) = call_factory
    started = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as db:
            call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())

            def backfill():
                started.set()
                call_billing_worker._ensure_cleanup_event(call_id)

            future = pool.submit(backfill)
            assert started.wait(timeout=5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.3)
            call_termination_service.enqueue_call_cleanup(db, call)
        future.result(timeout=5)

    with sessions() as db:
        count = db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == call_id, OutboxEvent.event_type == "call_cleanup"
        ))
        assert count == 1


def test_concurrent_duplicate_webhook_ids_are_recorded_once(call_factory):
    sessions, (call_id, room) = call_factory
    with sessions() as db:
        identity = str(db.get(Call, call_id).caller_id)
    barrier = Barrier(2)
    event_id = str(call_id)

    def deliver():
        barrier.wait(timeout=5)
        return livekit_webhooks._record_event(
            event_id, "participant_joined", room, identity, datetime.now(timezone.utc)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: deliver(), range(2)))
    assert sorted(result[0] for result in results) == ["duplicate", "recorded"]
    assert any(result[1] == call_id for result in results)


def test_failed_room_cleanup_is_retried_without_duplicate_notifications(call_factory):
    sessions, (call_id, _room) = call_factory
    livekit = type("LiveKit", (), {})()
    livekit.delete_room = AsyncMock(side_effect=[RuntimeError("temporary"), True])
    presence = type("Presence", (), {})()
    presence.release_host_busy = AsyncMock()

    with pytest.raises(RuntimeError, match="temporary"):
        asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.status == "ended"
        assert call.termination_completed_at is None

    assert asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    assert not asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.termination_completed_at is not None
        count = db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == call_id, OutboxEvent.event_type == "call_ended"
        ))
        assert count == 2


def test_close_call_room_does_not_delete_an_active_call_room(call_factory):
    sessions, (call_id, _room) = call_factory
    livekit = type("LiveKit", (), {"delete_room": AsyncMock()})()
    asyncio.run(call_termination_service.close_call_room(call_id, livekit))
    livekit.delete_room.assert_not_awaited()


def test_close_call_room_deletes_only_a_terminal_call_room(call_factory):
    sessions, (call_id, _room) = call_factory
    with sessions.begin() as db:
        db.get(Call, call_id).status = "failed"
    livekit = type("LiveKit", (), {"delete_room": AsyncMock(return_value=True)})()
    asyncio.run(call_termination_service.close_call_room(call_id, livekit))
    livekit.delete_room.assert_awaited_once()


def prepare_reconnect(call_factory):
    sessions, (call_id, room) = call_factory
    with sessions.begin() as db:
        call = db.get(Call, call_id)
        call.termination_requested_at = None
        call.termination_reason = None
        caller_id = str(call.caller_id)
        host_id = str(db.get(Host, call.host_id).user_id)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    def send(suffix, kind, identity=caller_id, at=now, room_sid="room-1", created_ms=None, sid="session-1", joined_ms=None):
        return livekit_webhooks._record_event(
            f"{call_id}-{suffix}", kind, room, identity, at, room_sid,
            created_ms or int((now - timedelta(minutes=5)).timestamp() * 1000),
            sid, joined_ms or int((now - timedelta(seconds=5)).timestamp() * 1000),
        )
    return sessions, call_id, now, caller_id, host_id, send


def test_trusted_participant_leave_keeps_call_active_for_reconnection(call_factory):
    sessions, call_id, now, caller_id, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    result = send("leave", "participant_left")
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.status == "accepted"
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)
        assert result[0] != "termination_requested"
    send("rejoin", "participant_joined", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.caller_reconnect_deadline is None
        assert call.caller_session_sid == "session-2"
        assert call.termination_requested_at is None


def test_older_leave_cannot_end_call_after_newer_join(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join-new", "participant_joined", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    send("leave-old", "participant_left", at=now - timedelta(seconds=1))
    send("join-old", "participant_joined", at=now - timedelta(seconds=2))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.status == "accepted"
        assert call.caller_session_sid == "session-2"
        assert call.caller_reconnect_deadline is None


def test_leave_timestamp_before_current_session_is_ignored(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined", joined_ms=int(now.timestamp() * 1000))
    send("early-leave", "participant_left", at=now - timedelta(seconds=1),
         joined_ms=int(now.timestamp() * 1000))
    with sessions() as db:
        assert db.get(Call, call_id).caller_reconnect_deadline is None


def test_leave_before_join_retains_disconnect_until_new_session(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("leave-first", "participant_left")
    send("old-join", "participant_joined")
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)
    send("new-join", "participant_joined", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    with sessions() as db:
        assert db.get(Call, call_id).caller_reconnect_deadline is None


def test_new_session_leave_before_join_is_not_undone_by_delayed_join(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("old-join", "participant_joined")
    send("old-leave", "participant_left", at=now - timedelta(seconds=1))
    send("new-leave", "participant_left", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    send("new-join-late", "participant_joined", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.caller_session_sid == "session-2"
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)


def test_room_finished_before_join_does_not_revive_closed_room(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("finish-first", "room_finished")
    send("old-join", "participant_joined")
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.livekit_room_finished_at == now
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)
        assert call.host_reconnect_deadline == now + timedelta(seconds=30)


def test_both_disconnected_one_rejoins_other_deadline_remains(call_factory):
    sessions, call_id, now, _, host, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    send("host-join", "participant_joined", host, sid="host-1")
    send("leave", "participant_left")
    send("host-leave", "participant_left", host, sid="host-1")
    send("rejoin", "participant_joined", sid="session-2", joined_ms=int(now.timestamp() * 1000))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.caller_reconnect_deadline is None
        assert call.host_reconnect_deadline == now + timedelta(seconds=30)


def test_both_disconnect_expiry_worker_and_cleanup_retry(call_factory):
    sessions, call_id, now, caller, host, send = prepare_reconnect(call_factory)
    send("caller-join", "participant_joined")
    send("host-join", "participant_joined", host, sid="host-1")
    send("caller-leave", "participant_left")
    send("host-leave", "participant_left", host, at=now + timedelta(seconds=3), sid="host-1")
    send("duplicate-caller-leave", "participant_left", at=now + timedelta(seconds=5))
    with sessions.begin() as db:
        call = db.get(Call, call_id)
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)
        assert call.host_reconnect_deadline == now + timedelta(seconds=33)
        call.caller_reconnect_deadline = now - timedelta(seconds=1)
        deadline = call.caller_reconnect_deadline
    asyncio.run(call_billing_worker._run_cycle())
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.termination_requested_at is not None
        assert call.ended_at == deadline
        assert call.termination_reason == "caller_disconnected"
        assert db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == call_id, OutboxEvent.event_type == "call_cleanup"
        )) == 1
    livekit = type("LiveKit", (), {"delete_room": AsyncMock(side_effect=[RuntimeError("temporary"), True])})()
    presence = type("Presence", (), {"release_host_busy": AsyncMock()})()
    with pytest.raises(RuntimeError):
        asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    assert asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    assert not asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    with sessions() as db:
        assert db.get(Call, call_id).status == "ended"
        assert db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == call_id, OutboxEvent.event_type == "call_ended"
        )) == 2


def test_concurrent_distinct_leave_events_do_not_extend_deadline(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    barrier = Barrier(2)
    def deliver(index):
        barrier.wait(timeout=5)
        return send(f"leave-{index}", "participant_left", at=now)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(deliver, range(2)))
    with sessions() as db:
        assert db.get(Call, call_id).caller_reconnect_deadline == now + timedelta(seconds=30)


def test_concurrent_rejoin_and_old_leave_preserve_new_session(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    barrier = Barrier(2)
    def deliver(kind):
        barrier.wait(timeout=5)
        if kind == "join":
            return send("new-join", "participant_joined", sid="session-2",
                        joined_ms=int(now.timestamp() * 1000))
        return send("old-leave", "participant_left")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(deliver, ("join", "leave")))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.caller_session_sid == "session-2"
        assert call.caller_reconnect_deadline is None


def test_old_room_finished_cannot_end_new_room(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    send("new-room-join", "participant_joined", room_sid="room-2",
         created_ms=int((now - timedelta(seconds=1)).timestamp() * 1000), sid="session-2",
         joined_ms=int(now.timestamp() * 1000))
    send("old-finish", "room_finished", at=now + timedelta(seconds=1))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.status == "accepted"
        assert call.livekit_room_sid == "room-2"
        assert call.caller_reconnect_deadline is None


def test_current_room_finished_starts_grace_and_duplicate_does_not_extend(call_factory):
    sessions, call_id, now, _, host, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    send("host-join", "participant_joined", host, sid="host-1")
    send("finished", "room_finished", at=now)
    send("finished-again", "room_finished", at=now + timedelta(seconds=5))
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.livekit_room_finished_at == now
        assert call.caller_reconnect_deadline == now + timedelta(seconds=30)
        assert call.host_reconnect_deadline == now + timedelta(seconds=30)


def test_rejoin_after_deadline_is_not_revived(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined")
    send("leave", "participant_left")
    with sessions.begin() as db:
        db.get(Call, call_id).caller_reconnect_deadline = now - timedelta(seconds=1)
    result = send("late-rejoin", "participant_joined", sid="session-2",
                  joined_ms=int(now.timestamp() * 1000))
    assert result[0] == "termination_requested"
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.status == "ended"
        assert call.termination_reason == "caller_disconnected"


def test_same_second_room_finish_is_not_allowed_to_undo_new_join(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    send("join", "participant_joined", joined_ms=int(now.timestamp() * 1000) + 1)
    send("ambiguous-finish", "room_finished", at=now)
    with sessions() as db:
        call = db.get(Call, call_id)
        assert call.livekit_room_finished_at is None
        assert call.caller_reconnect_deadline is None


def test_initial_billing_waits_for_both_current_sessions(call_factory):
    sessions, call_id, now, _, host, send = prepare_reconnect(call_factory)
    with sessions.begin() as db:
        call = db.get(Call, call_id)
        call.connected_at = None
        call.caller_joined_at = None
        call.host_joined_at = None
    send("caller-join", "participant_joined")
    send("caller-leave", "participant_left")
    send("host-join", "participant_joined", host, sid="host-1")
    with sessions() as db:
        assert db.get(Call, call_id).connected_at is None
    result = send("caller-rejoin", "participant_joined", sid="session-2",
                  joined_ms=int(now.timestamp() * 1000))
    assert result[0] == "connected"
    with sessions() as db:
        assert db.get(Call, call_id).connected_at == now


def test_before_connection_expiry_is_failed_and_notified(call_factory):
    sessions, call_id, now, _, _, send = prepare_reconnect(call_factory)
    with sessions.begin() as db:
        db.get(Call, call_id).connected_at = None
    send("join", "participant_joined")
    send("leave", "participant_left")
    with sessions.begin() as db:
        db.get(Call, call_id).caller_reconnect_deadline = now - timedelta(seconds=1)
    asyncio.run(call_billing_worker._run_cycle())
    with sessions() as db:
        assert db.get(Call, call_id).status == "failed"
    livekit = type("LiveKit", (), {"delete_room": AsyncMock(return_value=True)})()
    presence = type(
    "Presence",
    (),
    {
        "release_host_reservation": AsyncMock(return_value=True),
        "release_host_busy": AsyncMock(return_value=True),
    },
    )()
    assert asyncio.run(call_termination_service.process_termination_request(call_id, livekit, presence))
    presence.release_host_reservation.assert_awaited_once()
    presence.release_host_busy.assert_awaited_once()
    livekit.delete_room.assert_awaited_once()
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == call_id, OutboxEvent.event_type == "call_ended"
        )) == 2


def test_signed_webhook_parser_drives_reconnect_state(call_factory, monkeypatch):
    sessions, call_id, now, caller, _, _ = prepare_reconnect(call_factory)
    with sessions() as db:
        room = db.get(Call, call_id).room_name
    monkeypatch.setattr(livekit_webhooks.settings, "LIVEKIT_API_KEY", "test-key")
    monkeypatch.setattr(livekit_webhooks.settings, "LIVEKIT_API_SECRET", "test-secret-at-least-32-characters")

    def deliver(kind, suffix):
        body = json.dumps({
            "id": f"{call_id}-{suffix}", "event": kind, "createdAt": int(now.timestamp()),
            "room": {"name": room, "sid": "RM_1", "creationTimeMs": int((now - timedelta(minutes=1)).timestamp() * 1000)},
            "participant": {"identity": caller, "sid": "PA_1", "joinedAtMs": int((now - timedelta(seconds=5)).timestamp() * 1000)},
        })
        digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        token = api.AccessToken("test-key", "test-secret-at-least-32-characters").with_sha256(digest).to_jwt()
        class Request:
            async def body(self):
                return body.encode()
        return asyncio.run(livekit_webhooks.livekit_webhook(Request(), token, object(), object()))

    assert deliver("participant_joined", "signed-join")["success"]
    assert deliver("participant_left", "signed-leave")["success"]
    assert deliver("participant_left", "signed-leave")["duplicate"]
    with sessions() as db:
        assert db.get(Call, call_id).caller_reconnect_deadline == now + timedelta(seconds=30)
