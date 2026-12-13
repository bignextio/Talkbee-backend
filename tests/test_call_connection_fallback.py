"""Billing must start even when LiveKit join webhooks are never delivered."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.call import Call
from app.services import livekit_service as service_module
from app.services.call_connection_service import observe_connection
from app.services.livekit_service import LiveKitService
from app.workers import call_billing_worker

NOW = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
CALLER = uuid4()
HOST_USER = uuid4()
JOINED_CALLER_MS = int((NOW - timedelta(minutes=3)).timestamp() * 1000)
JOINED_HOST_MS = JOINED_CALLER_MS + 4000


def make_call(**overrides):
    values = dict(
        id=uuid4(), caller_id=CALLER, host_id=uuid4(), room_name="room-1",
        call_type="audio", status="accepted", coins_per_minute=10,
    )
    values.update(overrides)
    return Call(**values)


def snapshot(*participants, sid="RM_1", created_ms=JOINED_CALLER_MS - 1000):
    return {"sid": sid, "created_ms": created_ms, "participants": list(participants)}


def person(identity, sid, joined_ms, state=2):
    return {"identity": str(identity), "sid": sid, "joined_ms": joined_ms, "state": state}


BOTH = (person(CALLER, "PA_c", JOINED_CALLER_MS), person(HOST_USER, "PA_h", JOINED_HOST_MS))


def test_both_present_sets_connected_at_from_the_later_join():
    call = make_call()
    assert observe_connection(call, HOST_USER, snapshot(*BOTH), NOW)
    assert call.connected_at == datetime.fromtimestamp(JOINED_HOST_MS / 1000, tz=timezone.utc)
    assert call.livekit_room_sid == "RM_1"
    assert (call.caller_session_sid, call.host_session_sid) == ("PA_c", "PA_h")
    assert call.caller_joined_at is not None and call.host_joined_at is not None


@pytest.mark.parametrize(
    "participants",
    [
        (person(CALLER, "PA_c", JOINED_CALLER_MS),),  # host not there
        (person(CALLER, "PA_c", JOINED_CALLER_MS), person(uuid4(), "PA_x", JOINED_HOST_MS)),  # stranger
        (person(CALLER, "PA_c", JOINED_CALLER_MS), person(HOST_USER, "PA_h", JOINED_HOST_MS, state=0)),  # joining
        (person(CALLER, "PA_c", JOINED_CALLER_MS), person(HOST_USER, "PA_h", JOINED_HOST_MS, state=3)),  # left
    ],
)
def test_not_connected_unless_caller_and_host_are_both_in_the_room(participants):
    call = make_call()
    assert not observe_connection(call, HOST_USER, snapshot(*participants), NOW)
    assert call.connected_at is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "ringing"},
        {"status": "ended"},
        {"connected_at": NOW - timedelta(minutes=1)},
        {"termination_requested_at": NOW},
        {"livekit_room_finished_at": NOW},
        {"livekit_room_sid": "RM_other"},
        {"host_reconnect_deadline": NOW + timedelta(seconds=10)},
    ],
)
def test_leaves_calls_the_webhook_path_owns(overrides):
    call = make_call(**overrides)
    before = call.connected_at
    assert not observe_connection(call, HOST_USER, snapshot(*BOTH), NOW)
    assert call.connected_at == before


def test_never_replaces_a_newer_session_already_recorded():
    call = make_call(caller_session_sid="PA_newer", caller_session_joined_ms=JOINED_CALLER_MS + 60000)
    assert not observe_connection(call, HOST_USER, snapshot(*BOTH), NOW)


def test_ignores_rooms_without_lifecycle_identifiers():
    call = make_call()
    assert not observe_connection(call, HOST_USER, snapshot(*BOTH, sid=""), NOW)
    assert not observe_connection(call, HOST_USER, snapshot(*BOTH, created_ms=0), NOW)
    assert not observe_connection(call, HOST_USER, None, NOW)
    assert not observe_connection(call, None, snapshot(*BOTH), NOW)


def test_worker_checks_unconnected_calls_before_billing(monkeypatch):
    order = []
    call_id = uuid4()
    monkeypatch.setattr(call_billing_worker, "_unconnected_calls", lambda now: [(call_id, "room-1")])
    monkeypatch.setattr(
        call_billing_worker, "_apply_snapshot",
        lambda cid, snap: order.append(("connect", cid, snap["sid"])) or True,
    )
    monkeypatch.setattr(call_billing_worker, "_candidate_calls", lambda after, until: [])
    livekit = SimpleNamespace(room_snapshot=AsyncMock(return_value=snapshot(*BOTH)))
    asyncio.run(call_billing_worker._run_cycle(livekit))
    livekit.room_snapshot.assert_awaited_once_with("room-1")
    assert order == [("connect", call_id, "RM_1")]


def test_worker_survives_livekit_errors_and_missing_rooms(monkeypatch):
    ids = [uuid4(), uuid4()]
    applied = []
    monkeypatch.setattr(call_billing_worker, "_unconnected_calls", lambda now: [(ids[0], "a"), (ids[1], "b")])
    monkeypatch.setattr(call_billing_worker, "_apply_snapshot", lambda cid, snap: applied.append(cid))
    monkeypatch.setattr(call_billing_worker, "_candidate_calls", lambda after, until: [])
    livekit = SimpleNamespace(room_snapshot=AsyncMock(side_effect=[RuntimeError("down"), None]))
    asyncio.run(call_billing_worker._run_cycle(livekit))
    assert applied == []


def test_worker_without_livekit_keeps_webhook_only_billing(monkeypatch):
    monkeypatch.setattr(
        call_billing_worker, "_unconnected_calls",
        lambda now: pytest.fail("must not query without LiveKit"),
    )
    monkeypatch.setattr(call_billing_worker, "_candidate_calls", lambda after, until: [])
    asyncio.run(call_billing_worker._run_cycle(None))


def test_room_snapshot_reads_room_and_participants(monkeypatch):
    service = LiveKitService.__new__(LiveKitService)
    service._client = MagicMock()
    service._client.room.list_rooms = AsyncMock(return_value=SimpleNamespace(rooms=[
        SimpleNamespace(name="room-1", sid="RM_1", creation_time=0, creation_time_ms=1234),
    ]))
    service._client.room.list_participants = AsyncMock(return_value=SimpleNamespace(participants=[
        SimpleNamespace(identity="u1", sid="PA_1", joined_at=5, joined_at_ms=0, state=2),
    ]))
    result = asyncio.run(service.room_snapshot("room-1"))
    assert result == {
        "sid": "RM_1",
        "created_ms": 1234,
        "participants": [{"identity": "u1", "sid": "PA_1", "joined_ms": 5000, "state": 2}],
    }


def test_room_snapshot_is_none_for_a_missing_room():
    service = LiveKitService.__new__(LiveKitService)
    service._client = MagicMock()
    service._client.room.list_rooms = AsyncMock(return_value=SimpleNamespace(rooms=[]))
    assert asyncio.run(service.room_snapshot("gone")) is None
