from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
import asyncio
import json

import pytest

from app.core.localization import translate
from app.workers import outbox_worker as worker


LANGUAGES = ("en", "ml", "kn", "hi", "ta", "te")

EVENT_TYPE = "call.insufficient_balance"

ENGLISH_MESSAGE = (
    "Your coin balance is insufficient to continue this call."
)

MESSAGE_KEY = "notification.insufficient_balance"


def make_payload(role="caller"):
    host_id = str(uuid4())

    return {
        "target_type": role,
        "target_id": (
            str(uuid4()) if role == "caller" else host_id
        ),
        "host_id": host_id,
        "call_id": str(uuid4()),
        "message": ENGLISH_MESSAGE,
    }


@pytest.fixture
def mock_database(monkeypatch):
    session = MagicMock()
    session_factory = MagicMock()

    session_factory.return_value.__enter__.return_value = session

    monkeypatch.setattr(
        worker,
        "SessionLocal",
        session_factory,
    )

    return session_factory, session


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("role", ("caller", "host"))
def test_recipient_language_lookup(
    language,
    role,
    mock_database,
):
    session_factory, session = mock_database

    session.scalar.return_value = language

    payload = make_payload(role)

    assert worker._get_recipient_language(payload) == language

    session_factory.assert_called_once_with()
    session.scalar.assert_called_once()

    statement = session.scalar.call_args.args[0]
    compiled = statement.compile()
    sql = str(compiled).lower()

    assert "users.preferred_language" in sql

    if role == "caller":
        assert "users.id =" in sql
        expected_id = payload["target_id"]
    else:
        assert "join hosts" in sql
        assert "hosts.user_id = users.id" in sql
        assert "hosts.id =" in sql
        expected_id = payload["host_id"]

    assert expected_id in {
        str(value) for value in compiled.params.values()
    }


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("role", ("caller", "host"))
def test_notification_translation(
    language,
    role,
    mock_database,
):
    _, session = mock_database

    session.scalar.return_value = language

    payload = make_payload(role)
    original = payload.copy()

    result = worker._localize_event_payload(
        EVENT_TYPE,
        payload,
    )

    assert result["message"] == translate(
        MESSAGE_KEY,
        language,
    )

    if language != "en":
        assert result["message"] != ENGLISH_MESSAGE

    assert result == {
        **original,
        "message": translate(MESSAGE_KEY, language),
    }

    assert payload == original
    assert result is not payload


@pytest.mark.parametrize(
    "language",
    (None, "", "fr", "unsupported"),
)
@pytest.mark.parametrize("role", ("caller", "host"))
def test_english_fallback(
    language,
    role,
    mock_database,
):
    _, session = mock_database

    session.scalar.return_value = language

    result = worker._localize_event_payload(
        EVENT_TYPE,
        make_payload(role),
    )

    assert result["message"] == ENGLISH_MESSAGE


@pytest.mark.parametrize("role", ("caller", "host"))
def test_invalid_recipient_id(role, mock_database):
    session_factory, _ = mock_database

    payload = make_payload(role)

    if role == "caller":
        payload["target_id"] = "invalid-uuid"
    else:
        payload["host_id"] = "invalid-uuid"

    assert worker._get_recipient_language(payload) == "en"

    session_factory.assert_not_called()


def test_missing_recipient(mock_database):
    session_factory, _ = mock_database

    assert worker._get_recipient_language({}) == "en"

    session_factory.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    (
        "incoming_call",
        "call_ended",
        "call_cancelled",
        "call_timeout",
        "call_cleanup",
        "presence_updated",
    ),
)
def test_unrelated_events_are_unchanged(
    kind,
    mock_database,
):
    session_factory, _ = mock_database

    payload = make_payload()

    assert worker._localize_event_payload(
        kind,
        payload,
    ) == payload

    session_factory.assert_not_called()


@pytest.mark.parametrize(
    "message",
    ("Unknown notification", "", None),
)
def test_unknown_message_is_preserved(
    message,
    mock_database,
):
    session_factory, _ = mock_database

    payload = make_payload()
    payload["message"] = message

    assert worker._localize_event_payload(
        EVENT_TYPE,
        payload,
    ) == payload

    session_factory.assert_not_called()


def test_missing_message_is_preserved(mock_database):
    session_factory, _ = mock_database

    payload = make_payload()
    del payload["message"]

    assert worker._localize_event_payload(
        EVENT_TYPE,
        payload,
    ) == payload

    session_factory.assert_not_called()


def test_database_failure_is_not_silently_ignored(
    mock_database,
):
    _, session = mock_database

    session.scalar.side_effect = RuntimeError(
        "Database unavailable"
    )

    with pytest.raises(
        RuntimeError,
        match="Database unavailable",
    ):
        worker._localize_event_payload(
            EVENT_TYPE,
            make_payload(),
        )


@pytest.fixture
def mock_worker(monkeypatch):
    redis = MagicMock()
    redis.publish = AsyncMock()

    manager = MagicMock()
    manager.connect = AsyncMock(return_value=redis)
    manager.close = AsyncMock()

    presence = MagicMock()
    presence.publish_host_event = AsyncMock()

    monkeypatch.setattr(
        worker,
        "RedisConnectionManager",
        MagicMock(return_value=manager),
    )

    monkeypatch.setattr(
        worker,
        "PresenceService",
        MagicMock(return_value=presence),
    )

    mark = MagicMock()
    monkeypatch.setattr(worker, "_mark", mark)

    return redis, manager, presence, mark


def test_worker_processes_call_cleanup_with_existing_dispatch(monkeypatch, mock_worker):
    redis, manager, presence, mark = mock_worker
    livekit = MagicMock()
    livekit.aclose = AsyncMock()
    process = AsyncMock()
    event_id, call_id = uuid4(), uuid4()
    monkeypatch.setattr(worker, "LiveKitService", MagicMock(return_value=livekit))
    monkeypatch.setattr(worker, "process_termination_request", process)
    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(side_effect=[
            (event_id, "call_cleanup", {"call_id": str(call_id)}),
            asyncio.CancelledError(),
        ]),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    process.assert_awaited_once_with(call_id, livekit, presence)
    mark.assert_called_once_with(event_id)
    redis.publish.assert_not_awaited()
    presence.publish_host_event.assert_not_awaited()
    livekit.aclose.assert_awaited_once()
    manager.close.assert_awaited_once()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("role", ("caller", "host"))
def test_worker_publishes_localized_notification(
    language,
    role,
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database
    session.scalar.return_value = language

    redis, manager, presence, mark = mock_worker

    event_id = uuid4()
    payload = make_payload(role)
    original = payload.copy()

    claim = MagicMock(
        side_effect=[
            (event_id, EVENT_TYPE, payload),
            asyncio.CancelledError(),
        ]
    )

    monkeypatch.setattr(worker, "_claim", claim)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    expected_data = {
        "call_id": original["call_id"],
        "message": translate(MESSAGE_KEY, language),
        "event_id": str(event_id),
    }

    if role == "caller":
        redis.publish.assert_awaited_once()

        channel, raw_message = (
            redis.publish.call_args.args
        )

        assert channel == (
            f"talkbee:presence:user:"
            f"{original['target_id']}:events"
        )

        assert json.loads(raw_message) == {
            "event": EVENT_TYPE,
            "data": expected_data,
        }

        presence.publish_host_event.assert_not_awaited()

    else:
        presence.publish_host_event.assert_awaited_once_with(
            original["host_id"],
            EVENT_TYPE,
            expected_data,
        )

        redis.publish.assert_not_awaited()

    mark.assert_called_once_with(event_id)
    manager.close.assert_awaited_once()

    assert payload == original


@pytest.mark.parametrize("role", ("caller", "host"))
def test_worker_retries_after_language_lookup_failure(
    role,
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database

    session.scalar.side_effect = RuntimeError(
        "Database unavailable"
    )

    redis, manager, presence, mark = mock_worker

    event_id = uuid4()

    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(
            side_effect=[
                (
                    event_id,
                    EVENT_TYPE,
                    make_payload(role),
                ),
                asyncio.CancelledError(),
            ]
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    mark.assert_called_once_with(
        event_id,
        "Database unavailable",
    )

    redis.publish.assert_not_awaited()
    presence.publish_host_event.assert_not_awaited()
    manager.close.assert_awaited_once()

# ---------------------------------------------------------
# Moderation warning localization
# ---------------------------------------------------------


WARNING_EVENT_TYPE = "moderation.warning"

WARNING_MESSAGE_KEY = "notification.moderation_warning"

WARNING_ENGLISH_MESSAGE = (
    "You have received a warning for violating "
    "Emotalker community guidelines."
)


def make_warning_payload():
    return {
        "target_type": "user",
        "target_id": str(uuid4()),
        "warning_id": str(uuid4()),
        "message": WARNING_ENGLISH_MESSAGE,
        "created_at": "2026-12-09T08:00:00+00:00",
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_warning_recipient_language_lookup(
    language,
    mock_database,
):
    session_factory, session = mock_database

    session.scalar.return_value = language

    payload = make_warning_payload()

    assert worker._get_recipient_language(
        payload
    ) == language

    session_factory.assert_called_once_with()
    session.scalar.assert_called_once()

    statement = session.scalar.call_args.args[0]
    compiled = statement.compile()
    sql = str(compiled).lower()

    assert "users.preferred_language" in sql
    assert "users.id =" in sql
    assert "join hosts" not in sql

    assert payload["target_id"] in {
        str(value)
        for value in compiled.params.values()
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_warning_notification_translation(
    language,
    mock_database,
):
    _, session = mock_database

    session.scalar.return_value = language

    payload = make_warning_payload()
    original = payload.copy()

    result = worker._localize_event_payload(
        WARNING_EVENT_TYPE,
        payload,
    )

    expected_message = translate(
        WARNING_MESSAGE_KEY,
        language,
    )

    assert result["message"] == expected_message
    assert result["message"] != WARNING_MESSAGE_KEY

    if language == "en":
        assert result["message"] == WARNING_ENGLISH_MESSAGE

    else:
        assert result["message"] != WARNING_ENGLISH_MESSAGE

    assert result == {
        **original,
        "message": expected_message,
    }

    # Localization must not modify the original payload.
    assert payload == original
    assert result is not payload


@pytest.mark.parametrize(
    "language",
    (None, "", "fr", "unsupported"),
)
def test_warning_english_fallback(
    language,
    mock_database,
):
    _, session = mock_database

    session.scalar.return_value = language

    result = worker._localize_event_payload(
        WARNING_EVENT_TYPE,
        make_warning_payload(),
    )

    assert result["message"] == WARNING_ENGLISH_MESSAGE


def test_warning_invalid_recipient_id(mock_database):
    session_factory, _ = mock_database

    payload = make_warning_payload()
    payload["target_id"] = "invalid-uuid"

    result = worker._localize_event_payload(
        WARNING_EVENT_TYPE,
        payload,
    )

    assert result["message"] == WARNING_ENGLISH_MESSAGE

    session_factory.assert_not_called()


def test_warning_missing_recipient(mock_database):
    session_factory, _ = mock_database

    payload = make_warning_payload()
    del payload["target_id"]

    result = worker._localize_event_payload(
        WARNING_EVENT_TYPE,
        payload,
    )

    assert result["message"] == WARNING_ENGLISH_MESSAGE

    session_factory.assert_not_called()


def test_warning_language_lookup_failure_propagates(
    mock_database,
):
    _, session = mock_database

    session.scalar.side_effect = RuntimeError(
        "Database unavailable"
    )

    with pytest.raises(
        RuntimeError,
        match="Database unavailable",
    ):
        worker._localize_event_payload(
            WARNING_EVENT_TYPE,
            make_warning_payload(),
        )
# ---------------------------------------------------------
# Moderation warning event routing and retry handling
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_worker_publishes_localized_warning(
    language,
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database
    session.scalar.return_value = language

    redis, manager, presence, mark = mock_worker

    event_id = uuid4()
    payload = make_warning_payload()
    original = payload.copy()

    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(
            side_effect=[
                (
                    event_id,
                    WARNING_EVENT_TYPE,
                    payload,
                ),
                asyncio.CancelledError(),
            ]
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    redis.publish.assert_awaited_once()

    channel, raw_message = redis.publish.call_args.args

    # Only the reported user's channel receives the warning.
    assert channel == (
        f"talkbee:presence:user:"
        f"{original['target_id']}:events"
    )

    # Verify the exact public notification payload.
    assert json.loads(raw_message) == {
        "event": WARNING_EVENT_TYPE,
        "data": {
            "warning_id": original["warning_id"],
            "message": translate(
                WARNING_MESSAGE_KEY,
                language,
            ),
            "created_at": original["created_at"],
            "event_id": str(event_id),
        },
    }

    # Warning notifications must not use host routing.
    presence.publish_host_event.assert_not_awaited()

    # Mark the event as successfully published.
    mark.assert_called_once_with(event_id)

    manager.close.assert_awaited_once()

    # The persisted payload must remain unchanged.
    assert payload == original


def test_worker_retries_warning_after_language_lookup_failure(
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database

    session.scalar.side_effect = RuntimeError(
        "Database unavailable"
    )

    redis, manager, presence, mark = mock_worker

    event_id = uuid4()

    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(
            side_effect=[
                (
                    event_id,
                    WARNING_EVENT_TYPE,
                    make_warning_payload(),
                ),
                asyncio.CancelledError(),
            ]
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    # Failed localization must not publish a notification.
    redis.publish.assert_not_awaited()
    presence.publish_host_event.assert_not_awaited()

    # The event must be marked for retry.
    mark.assert_called_once_with(
        event_id,
        "Database unavailable",
    )

    manager.close.assert_awaited_once()


def test_worker_retries_warning_after_redis_failure(
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database
    session.scalar.return_value = "en"

    redis, manager, presence, mark = mock_worker

    redis.publish.side_effect = RuntimeError(
        "Redis unavailable"
    )

    event_id = uuid4()

    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(
            side_effect=[
                (
                    event_id,
                    WARNING_EVENT_TYPE,
                    make_warning_payload(),
                ),
                asyncio.CancelledError(),
            ]
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    redis.publish.assert_awaited_once()

    presence.publish_host_event.assert_not_awaited()

    # Publication failure must not mark the event as successful.
    mark.assert_called_once_with(
        event_id,
        "Redis unavailable",
    )

    manager.close.assert_awaited_once()


def test_worker_continues_after_warning_delivery_failure(
    monkeypatch,
    mock_database,
    mock_worker,
):
    _, session = mock_database
    session.scalar.return_value = "en"

    redis, manager, presence, mark = mock_worker

    redis.publish.side_effect = [
        RuntimeError("Redis temporarily unavailable"),
        1,
    ]

    first_event_id = uuid4()
    second_event_id = uuid4()

    first_payload = make_warning_payload()
    second_payload = make_warning_payload()

    monkeypatch.setattr(
        worker,
        "_claim",
        MagicMock(
            side_effect=[
                (
                    first_event_id,
                    WARNING_EVENT_TYPE,
                    first_payload,
                ),
                (
                    second_event_id,
                    WARNING_EVENT_TYPE,
                    second_payload,
                ),
                asyncio.CancelledError(),
            ]
        ),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())

    assert redis.publish.await_count == 2

    assert mark.call_count == 2

    assert mark.call_args_list[0].args == (
        first_event_id,
        "Redis temporarily unavailable",
    )

    assert mark.call_args_list[1].args == (
        second_event_id,
    )

    presence.publish_host_event.assert_not_awaited()

    manager.close.assert_awaited_once()
