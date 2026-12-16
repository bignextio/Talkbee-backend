
"""Dedicated call suspension tests for BIGNEXT-35."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.models.host import Host
from app.models.user import User
from app.schemas.call import StartCallRequest
from app.services import call_service


# ============================================================
# Shared fixtures
# ============================================================

@pytest.fixture
def environment():
    now = datetime.now(timezone.utc)

    caller = SimpleNamespace(
        id=uuid4(),
        name="Test Caller",
        profile_picture=None,
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host_user = SimpleNamespace(
        id=uuid4(),
        name="Test Host",
        profile_picture=None,
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    host = SimpleNamespace(
        id=uuid4(),
        user_id=host_user.id,
        is_active=True,
        audio_enabled=True,
        video_enabled=True,
        audio_coins_per_minute=10,
        video_coins_per_minute=20,
    )

    wallet = SimpleNamespace(
        balance_coins=100000,
    )

    call = SimpleNamespace(
        id=uuid4(),
        caller_id=caller.id,
        host_id=host.id,
        status="initiated",
        call_type="audio",
        room_name="talkbee_suspension_test",
        coins_per_minute=10,
        created_at=now,
        expires_at=now + timedelta(minutes=10),
        answered_at=None,
        rejected_at=None,
        failure_reason=None,
        termination_requested_at=None,
        caller_reconnect_deadline=None,
        host_reconnect_deadline=None,
    )

    db = MagicMock()

    def get_record(model, key, **kwargs):
        if model is User:
            return {
                caller.id: caller,
                host_user.id: host_user,
            }.get(key)

        if model is Host:
            return host if key == host.id else None

        return None

    db.get.side_effect = get_record

    payload = StartCallRequest(
        host_id=host.id,
        call_type="audio",
    )

    return SimpleNamespace(
        db=db,
        caller=caller,
        host_user=host_user,
        host=host,
        wallet=wallet,
        call=call,
        payload=payload,
    )


def suspend(user):
    user.suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(hours=1)
    )


def expire_suspension(user):
    user.suspended_until = (
        datetime.now(timezone.utc)
        - timedelta(hours=1)
    )


def query_result(value):
    result = MagicMock()
    result.scalar_one.return_value = value
    result.scalar_one_or_none.return_value = value
    return result


def prepare_database(env):
    participants = {
        env.caller.id: env.caller,
        env.host_user.id: env.host_user,
    }

    locked_users = [
        participants[user_id]
        for user_id in sorted(participants, key=str)
    ]

    env.db.scalar.side_effect = [
        env.host_user.id,
        *locked_users,
        None,
    ]

    env.db.execute.side_effect = [
        query_result(env.host),
        query_result(env.wallet),
    ]


def assert_error(error, status_code, message_key):
    assert error.value.status_code == status_code
    assert error.value.message_key == message_key


# ============================================================
# 1. Call initiation suspension tests
# ============================================================

def test_suspended_caller_cannot_start_call(environment):
    env = environment

    suspend(env.caller)
    prepare_database(env)

    with pytest.raises(HTTPException) as error:
        call_service._prepare_call(
            env.db,
            env.caller,
            env.payload,
        )

    assert_error(
        error,
        403,
        "auth.account_suspended",
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()
    env.db.rollback.assert_called_once()


def test_inactive_caller_cannot_start_call(environment):
    env = environment

    env.caller.is_active = False
    prepare_database(env)

    with pytest.raises(HTTPException) as error:
        call_service._prepare_call(
            env.db,
            env.caller,
            env.payload,
        )

    assert_error(
        error,
        401,
        "call.caller_inactive",
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


def test_caller_cannot_call_suspended_host(environment):
    env = environment

    suspend(env.host_user)
    prepare_database(env)

    with pytest.raises(HTTPException) as error:
        call_service._prepare_call(
            env.db,
            env.caller,
            env.payload,
        )

    assert_error(
        error,
        409,
        "call.host_unavailable",
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()
    env.db.rollback.assert_called_once()


def test_caller_cannot_call_inactive_host_account(environment):
    env = environment

    env.host_user.is_active = False
    prepare_database(env)

    with pytest.raises(HTTPException) as error:
        call_service._prepare_call(
            env.db,
            env.caller,
            env.payload,
        )

    assert_error(
        error,
        400,
        "call.host_inactive",
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "participant",
    ["caller", "host_user", "both"],
)
def test_expired_suspension_allows_call_initiation(
    environment,
    participant,
):
    env = environment

    if participant in {"caller", "both"}:
        expire_suspension(env.caller)

    if participant in {"host_user", "both"}:
        expire_suspension(env.host_user)

    prepare_database(env)

    result = call_service._prepare_call(
        env.db,
        env.caller,
        env.payload,
    )

    assert result.status == "initiated"
    assert result.caller_id == env.caller.id
    assert result.host_id == env.host.id

    env.db.commit.assert_called_once()


def test_active_accounts_can_start_call(environment):
    env = environment

    prepare_database(env)

    result = call_service._prepare_call(
        env.db,
        env.caller,
        env.payload,
    )

    assert result.status == "initiated"

    env.db.add.assert_called_once()
    env.db.commit.assert_called_once()


# ============================================================
# 2. Call ringing suspension tests
# ============================================================

@pytest.mark.parametrize(
    "participant,restriction,status_code,message_key",
    [
        (
            "caller",
            "suspended",
            403,
            "auth.account_suspended",
        ),
        (
            "caller",
            "inactive",
            401,
            "call.caller_inactive",
        ),
        (
            "host_user",
            "suspended",
            409,
            "call.host_unavailable",
        ),
        (
            "host_user",
            "inactive",
            409,
            "call.host_unavailable",
        ),
    ],
)
def test_restricted_account_cannot_ring_call(
    environment,
    participant,
    restriction,
    status_code,
    message_key,
):
    env = environment

    account = getattr(env, participant)

    if restriction == "suspended":
        suspend(account)
    else:
        account.is_active = False

    env.db.execute.return_value = query_result(env.call)

    with pytest.raises(HTTPException) as error:
        call_service._ring_call(
            env.db,
            env.call.id,
            env.caller,
        )

    assert_error(
        error,
        status_code,
        message_key,
    )

    assert env.call.status == "initiated"

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()
    env.db.rollback.assert_called_once()


def test_inactive_host_profile_cannot_ring_call(environment):
    env = environment

    env.host.is_active = False

    env.db.execute.return_value = query_result(env.call)

    with pytest.raises(HTTPException) as error:
        call_service._ring_call(
            env.db,
            env.call.id,
            env.caller,
        )

    assert_error(
        error,
        409,
        "call.host_unavailable",
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


def test_expired_suspensions_allow_call_ringing(environment):
    env = environment

    expire_suspension(env.caller)
    expire_suspension(env.host_user)

    env.db.execute.return_value = query_result(env.call)

    result = call_service._ring_call(
        env.db,
        env.call.id,
        env.caller,
    )

    assert result.status == "ringing"

    env.db.add.assert_called_once()
    env.db.commit.assert_called_once()

    event = env.db.add.call_args.args[0]

    assert event.event_type == "incoming_call"
    assert event.aggregate_id == env.call.id
    assert event.payload["status"] == "ringing"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "participant,status_code,message_key",
    [
        ("caller", 403, "auth.account_suspended"),
        ("host_user", 409, "call.host_unavailable"),
    ],
)
async def test_suspension_during_reservation_releases_host(
    environment,
    monkeypatch,
    participant,
    status_code,
    message_key,
):
    env = environment

    monkeypatch.setattr(
        call_service,
        "_prepare_call",
        MagicMock(return_value=env.call),
    )

    env.db.execute.return_value = query_result(env.call)

    presence = MagicMock()

    async def reserve_host(db, host_id, call_id):
        suspend(getattr(env, participant))

    presence.reserve_host = AsyncMock(
        side_effect=reserve_host,
    )

    presence.release_host_reservation = AsyncMock()

    with pytest.raises(HTTPException) as error:
        await call_service.start_call(
            env.db,
            env.caller,
            env.payload,
            presence,
        )

    assert_error(
        error,
        status_code,
        message_key,
    )

    assert env.call.status == "failed"

    presence.reserve_host.assert_awaited_once_with(
        env.db,
        env.host.id,
        env.call.id,
    )

    presence.release_host_reservation.assert_awaited_once_with(
        env.db,
        env.host.id,
        env.call.id,
    )

    env.db.add.assert_not_called()
    env.db.commit.assert_called_once()


# ============================================================
# 3. Host eligibility tests
# ============================================================

def test_suspended_host_is_not_eligible(environment):
    env = environment

    suspend(env.host_user)

    env.db.scalar.return_value = env.host

    with pytest.raises(HTTPException) as error:
        call_service._host_for_user(
            env.db,
            env.host_user.id,
        )

    assert_error(
        error,
        403,
        "auth.account_suspended",
    )


def test_inactive_host_account_is_not_eligible(environment):
    env = environment

    env.host_user.is_active = False

    env.db.scalar.return_value = env.host

    with pytest.raises(HTTPException) as error:
        call_service._host_for_user(
            env.db,
            env.host_user.id,
        )

    assert_error(
        error,
        403,
        "auth.account_inactive",
    )


def test_expired_host_suspension_allows_access(environment):
    env = environment

    expire_suspension(env.host_user)

    env.db.scalar.return_value = env.host

    result = call_service._host_for_user(
        env.db,
        env.host_user.id,
    )

    assert result is env.host


# ============================================================
# 4. Incoming call recovery tests
# ============================================================

@pytest.mark.parametrize(
    "restriction,message_key",
    [
        ("suspended", "auth.account_suspended"),
        ("inactive", "auth.account_inactive"),
    ],
)
def test_restricted_host_cannot_retrieve_incoming_calls(
    environment,
    restriction,
    message_key,
):
    env = environment

    if restriction == "suspended":
        suspend(env.host_user)
    else:
        env.host_user.is_active = False

    env.db.scalar.return_value = env.host

    with pytest.raises(HTTPException) as error:
        call_service._incoming_calls(
            env.db,
            env.host_user.id,
        )

    assert_error(
        error,
        403,
        message_key,
    )

    env.db.execute.assert_not_called()


def test_incoming_query_filters_restricted_callers(environment):
    env = environment

    env.db.scalar.return_value = env.host
    env.db.execute.return_value.all.return_value = []

    result = call_service._incoming_calls(
        env.db,
        env.host_user.id,
    )

    assert result == []

    statement = env.db.execute.call_args.args[0]

    sql = str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )

    sql = " ".join(sql.lower().split())

    where_clause = sql.rsplit(" where ", 1)[-1]

    assert "users.is_active is true" in where_clause
    assert "users.suspended_until is null" in where_clause
    assert "users.suspended_until <=" in where_clause
    assert "calls.status = 'ringing'" in where_clause
    assert "calls.expires_at >" in where_clause
    assert "limit 100" in sql


def test_incoming_calls_preserve_response_structure(environment):
    env = environment

    env.call.status = "ringing"

    expire_suspension(env.host_user)

    env.db.scalar.return_value = env.host

    env.db.execute.return_value.all.return_value = [
        (env.call, env.caller),
    ]

    result = call_service._incoming_calls(
        env.db,
        env.host_user.id,
    )

    assert len(result) == 1
    assert result[0]["call_id"] == env.call.id
    assert result[0]["caller_id"] == env.caller.id
    assert result[0]["caller_name"] == env.caller.name
    assert result[0]["status"] == "ringing"


# ============================================================
# 5. Call acceptance suspension tests
# ============================================================

@pytest.mark.parametrize(
    "participant,restriction,status_code,message_key",
    [
        (
            "host_user",
            "suspended",
            403,
            "auth.account_suspended",
        ),
        (
            "host_user",
            "inactive",
            403,
            "auth.account_inactive",
        ),
        (
            "caller",
            "suspended",
            409,
            "call.not_accepted",
        ),
        (
            "caller",
            "inactive",
            409,
            "call.not_accepted",
        ),
    ],
)
def test_restricted_account_prevents_call_acceptance(
    environment,
    participant,
    restriction,
    status_code,
    message_key,
):
    env = environment

    env.call.status = "ringing"

    account = getattr(env, participant)

    if restriction == "suspended":
        suspend(account)
    else:
        account.is_active = False

    env.db.scalar.return_value = env.host
    env.db.execute.return_value = query_result(env.call)

    with pytest.raises(HTTPException) as error:
        call_service._transition_host_call(
            env.db,
            env.host_user.id,
            env.call.id,
            "accept",
        )

    assert_error(
        error,
        status_code,
        message_key,
    )

    assert env.call.status == "ringing"

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()
    env.db.rollback.assert_called_once()


def test_expired_suspensions_allow_call_acceptance(environment):
    env = environment

    env.call.status = "ringing"

    expire_suspension(env.caller)
    expire_suspension(env.host_user)

    env.db.scalar.return_value = env.host
    env.db.execute.return_value = query_result(env.call)

    result = call_service._transition_host_call(
        env.db,
        env.host_user.id,
        env.call.id,
        "accept",
    )

    assert env.call.status == "accepted"
    assert env.call.answered_at is not None
    assert result[3] == "accepted"

    env.db.commit.assert_called_once()

    event = env.db.add.call_args.args[0]

    assert event.event_type == "call_accepted"


def test_host_recheck_blocks_new_suspension(environment):
    env = environment

    env.call.status = "ringing"

    env.db.scalar.return_value = env.host

    def load_call(statement):
        suspend(env.host_user)
        return query_result(env.call)

    env.db.execute.side_effect = load_call

    with pytest.raises(HTTPException) as error:
        call_service._transition_host_call(
            env.db,
            env.host_user.id,
            env.call.id,
            "accept",
        )

    assert_error(
        error,
        403,
        "auth.account_suspended",
    )

    assert env.call.status == "ringing"

    env.db.commit.assert_not_called()
    env.db.rollback.assert_called_once()


def test_suspended_caller_does_not_prevent_rejection(environment):
    env = environment

    env.call.status = "ringing"

    suspend(env.caller)

    env.db.scalar.return_value = env.host
    env.db.execute.return_value = query_result(env.call)

    result = call_service._transition_host_call(
        env.db,
        env.host_user.id,
        env.call.id,
        "reject",
    )

    assert env.call.status == "rejected"
    assert result[3] == "rejected"

    env.db.commit.assert_called_once()


# ============================================================
# 6. LiveKit participant token suspension tests
# ============================================================

@pytest.mark.parametrize(
    "requester,restricted_account,restriction,status_code,message_key",
    [
        (
            "caller",
            "caller",
            "suspended",
            403,
            "auth.account_suspended",
        ),
        (
            "caller",
            "caller",
            "inactive",
            403,
            "auth.account_inactive",
        ),
        (
            "host_user",
            "host_user",
            "suspended",
            403,
            "auth.account_suspended",
        ),
        (
            "host_user",
            "host_user",
            "inactive",
            403,
            "auth.account_inactive",
        ),
        (
            "caller",
            "host_user",
            "suspended",
            409,
            "call.not_accepted",
        ),
        (
            "caller",
            "host_user",
            "inactive",
            409,
            "call.not_accepted",
        ),
        (
            "host_user",
            "caller",
            "suspended",
            409,
            "call.not_accepted",
        ),
        (
            "host_user",
            "caller",
            "inactive",
            409,
            "call.not_accepted",
        ),
    ],
)
def test_restricted_participant_cannot_obtain_token(
    environment,
    requester,
    restricted_account,
    restriction,
    status_code,
    message_key,
):
    env = environment

    env.call.status = "accepted"

    account = getattr(env, restricted_account)
    requesting_user = getattr(env, requester)

    if restriction == "suspended":
        suspend(account)
    else:
        account.is_active = False

    env.db.scalar.return_value = env.call

    with pytest.raises(HTTPException) as error:
        call_service._participant_for_call(
            env.db,
            env.call.id,
            requesting_user,
        )

    assert_error(
        error,
        status_code,
        message_key,
    )


@pytest.mark.parametrize(
    "requester,expected_role",
    [
        ("caller", "caller"),
        ("host_user", "host"),
    ],
)
@pytest.mark.parametrize(
    "expired",
    [False, True],
)
def test_eligible_participants_can_obtain_token_details(
    environment,
    requester,
    expected_role,
    expired,
):
    env = environment

    env.call.status = "accepted"

    if expired:
        expire_suspension(env.caller)
        expire_suspension(env.host_user)

    requesting_user = getattr(env, requester)

    env.db.scalar.return_value = env.call

    result = call_service._participant_for_call(
        env.db,
        env.call.id,
        requesting_user,
    )

    assert result["role"] == expected_role
    assert result["identity"] == requesting_user.id
    assert result["room_name"] == env.call.room_name
    assert result["call_id"] == env.call.id


@pytest.mark.parametrize(
    "requester",
    ["caller", "host_user"],
)
def test_inactive_host_profile_prevents_token(
    environment,
    requester,
):
    env = environment

    env.call.status = "accepted"
    env.host.is_active = False

    env.db.scalar.return_value = env.call

    with pytest.raises(HTTPException) as error:
        call_service._participant_for_call(
            env.db,
            env.call.id,
            getattr(env, requester),
        )

    assert_error(
        error,
        409,
        "call.not_accepted",
    )


def test_unrelated_user_cannot_obtain_token(environment):
    env = environment

    env.call.status = "accepted"

    outsider = SimpleNamespace(
        id=uuid4(),
        name="Outsider",
        is_active=True,
        suspended_until=None,
        is_deletion_requested=False,
        deleted_at=None,
    )

    env.db.scalar.return_value = env.call

    with pytest.raises(HTTPException) as error:
        call_service._participant_for_call(
            env.db,
            env.call.id,
            outsider,
        )

    assert_error(
        error,
        403,
        "call.not_participant",
    )


def test_termination_requested_prevents_token(environment):
    env = environment

    env.call.status = "accepted"

    env.call.termination_requested_at = datetime.now(
        timezone.utc
    )

    env.db.scalar.return_value = env.call

    with pytest.raises(HTTPException) as error:
        call_service._participant_for_call(
            env.db,
            env.call.id,
            env.caller,
        )

    assert_error(
        error,
        409,
        "call.not_accepted",
    )


@pytest.mark.anyio
async def test_suspended_account_prevents_livekit_signing(
    environment,
):
    env = environment

    env.call.status = "accepted"

    suspend(env.caller)

    env.db.scalar.return_value = env.call

    livekit = MagicMock()

    with pytest.raises(HTTPException) as error:
        await call_service.generate_participant_token(
            env.db,
            env.call.id,
            env.caller,
            livekit,
        )

    assert_error(
        error,
        403,
        "auth.account_suspended",
    )

    livekit.generate_participant_token.assert_not_called()


# Use the asyncio backend for asynchronous service tests.

@pytest.fixture
def anyio_backend():
    return "asyncio"


# ============================================================
# Account deletion eligibility tests
# ============================================================

def set_deletion_state(user, state):
    now = datetime.now(timezone.utc)

    user.is_active = state != "deleted"
    user.is_deletion_requested = state in ("pending", "expired")
    user.deleted_at = now if state == "deleted" else None

    user.deletion_requested_at = now - timedelta(days=1)
    user.scheduled_deletion_at = now + timedelta(days=29)

    if state == "expired":
        user.deletion_requested_at = now - timedelta(days=31)
        user.scheduled_deletion_at = now - timedelta(days=1)

    if state == "recovered":
        user.deletion_requested_at = None
        user.scheduled_deletion_at = None


@pytest.mark.parametrize("state", ["pending", "expired", "deleted"])
@pytest.mark.parametrize("participant", ["caller", "host_user"])
def test_account_deletion_blocks_call_initiation(
    environment, state, participant
):
    env = environment

    set_deletion_state(getattr(env, participant), state)
    prepare_database(env)

    with pytest.raises(HTTPException) as error:
        call_service._prepare_call(
            env.db, env.caller, env.payload
        )

    if participant == "caller":
        if state == "deleted":
            assert_error(error, 401, "call.caller_inactive")
        else:
            assert_error(error, 403, "account_deletion.not_allowed")
    else:
        if state == "deleted":
            assert_error(error, 400, "call.host_inactive")
        else:
            assert_error(error, 409, "call.host_unavailable")

    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("state", ["pending", "expired", "deleted"])
@pytest.mark.parametrize("participant", ["caller", "host_user"])
def test_account_deletion_blocks_call_ringing(
    environment, state, participant
):
    env = environment

    set_deletion_state(getattr(env, participant), state)
    env.db.execute.return_value = query_result(env.call)

    with pytest.raises(HTTPException) as error:
        call_service._ring_call(
            env.db, env.call.id, env.caller
        )

    if participant == "caller":
        if state == "deleted":
            assert_error(error, 401, "call.caller_inactive")
        else:
            assert_error(error, 403, "account_deletion.not_allowed")
    else:
        assert_error(error, 409, "call.host_unavailable")

    assert env.call.status == "initiated"
    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("state", ["pending", "expired", "deleted"])
@pytest.mark.parametrize("participant", ["caller", "host_user"])
def test_account_deletion_blocks_call_acceptance(
    environment, state, participant
):
    env = environment
    env.call.status = "ringing"

    set_deletion_state(getattr(env, participant), state)

    env.db.scalar.return_value = env.host
    env.db.execute.return_value = query_result(env.call)

    with pytest.raises(HTTPException) as error:
        call_service._transition_host_call(
            env.db,
            env.host_user.id,
            env.call.id,
            "accept",
        )

    if participant == "host_user":
        if state == "deleted":
            assert_error(error, 403, "auth.account_inactive")
        else:
            assert_error(error, 403, "account_deletion.not_allowed")
    else:
        assert_error(error, 409, "call.not_accepted")

    assert env.call.status == "ringing"
    env.db.add.assert_not_called()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("state", ["pending", "expired", "deleted"])
@pytest.mark.parametrize("requester", ["caller", "host_user"])
@pytest.mark.parametrize("restricted", ["caller", "host_user"])
def test_account_deletion_blocks_participant_token(
    environment, state, requester, restricted
):
    env = environment
    env.call.status = "accepted"

    set_deletion_state(getattr(env, restricted), state)
    env.db.scalar.return_value = env.call

    with pytest.raises(HTTPException) as error:
        call_service._participant_for_call(
            env.db,
            env.call.id,
            getattr(env, requester),
        )

    if requester == restricted:
        if state == "deleted":
            assert_error(error, 403, "auth.account_inactive")
        else:
            assert_error(error, 403, "account_deletion.not_allowed")
    else:
        assert_error(error, 409, "call.not_accepted")


@pytest.mark.parametrize("state", ["pending", "expired", "deleted"])
def test_account_deletion_blocks_incoming_calls(environment, state):
    env = environment

    set_deletion_state(env.host_user, state)
    env.db.scalar.return_value = env.host

    with pytest.raises(HTTPException) as error:
        call_service._incoming_calls(
            env.db, env.host_user.id
        )

    expected = (
        "auth.account_inactive"
        if state == "deleted"
        else "account_deletion.not_allowed"
    )

    assert_error(error, 403, expected)
    env.db.execute.assert_not_called()


def test_incoming_query_excludes_deletion_accounts(environment):
    env = environment

    env.db.scalar.return_value = env.host
    env.db.execute.return_value.all.return_value = []

    result = call_service._incoming_calls(
        env.db, env.host_user.id
    )

    assert result == []

    statement = env.db.execute.call_args.args[0]

    sql = str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )

    sql = " ".join(sql.lower().split())
    where_clause = sql.rsplit(" where ", 1)[-1]

    assert "users.is_deletion_requested is false" in where_clause
    assert "users.deleted_at is null" in where_clause


@pytest.mark.parametrize("requester", ["caller", "host_user"])
def test_recovered_accounts_can_obtain_participant_details(
    environment, requester
):
    env = environment
    env.call.status = "accepted"

    set_deletion_state(env.caller, "recovered")
    set_deletion_state(env.host_user, "recovered")

    env.db.scalar.return_value = env.call

    result = call_service._participant_for_call(
        env.db,
        env.call.id,
        getattr(env, requester),
    )

    assert result is not None
