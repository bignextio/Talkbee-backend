"""PostgreSQL concurrency tests for call creation and account deletion."""

from unittest.mock import Mock
import os
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException
from app.models.call import Call
from app.models.host import Host
from app.models.user import User
from app.models.wallet import Wallet

from app.schemas.account_deletion import (
    AccountDeletionRequest,
    AccountDeletionStatus,
)
from app.schemas.call import StartCallRequest

from app.services import account_deletion_service as deletion
from app.services.call_service import _prepare_call
from app.services.wallet_service import (
    get_or_create_wallet,
    change_wallet_balance,
)


DATABASE_NAME = "talkbee_account_deletion_concurrency_test"
EMAIL_PREFIX = "deletion-call-race-"


@pytest.fixture
def sessions():
    raw_url = os.getenv(
        "ACCOUNT_DELETION_CONCURRENCY_DATABASE_URL"
    )

    if not raw_url:
        pytest.skip(
            "Dedicated concurrency database URL is not configured."
        )

    url = make_url(raw_url)

    assert url.host in ("localhost", "127.0.0.1")
    assert url.port == 5432
    assert url.database == DATABASE_NAME

    assert make_url(settings.database_url) == url

    assert not settings.SMTP_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED

    engine = create_engine(
        url,
        pool_size=5,
        max_overflow=0,
        connect_args={
            "connect_timeout": 5,
            "options": (
                "-c lock_timeout=10000 "
                "-c statement_timeout=15000"
            ),
        },
    )

    factory = sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

    try:
        with factory() as db:
            assert db.scalar(
                text("SELECT current_database()")
            ) == DATABASE_NAME

            assert db.scalar(
                text("SHOW transaction_isolation")
            ) == "read committed"

            assert db.scalars(
                text("SELECT version_num FROM alembic_version")
            ).all() == ["7d4a0c83e1bf"]

            # Reject unexpected user records in this disposable database.
            for email in db.scalars(select(User.email)):
                assert email.startswith(EMAIL_PREFIX)
                assert email.endswith("@example.test")

        yield factory

    finally:
        engine.dispose()


@pytest.fixture
def participants(sessions):
    with sessions.begin() as db:
        caller = User(
            email=f"{EMAIL_PREFIX}{uuid4().hex}@example.test",
            name="Synthetic concurrency caller",
            is_active=True,
        )

        host_user = User(
            email=f"{EMAIL_PREFIX}{uuid4().hex}@example.test",
            name="Synthetic concurrency host",
            is_active=True,
        )

        db.add_all([caller, host_user])
        db.flush()

        host = Host(
            user_id=host_user.id,
            display_name="Synthetic concurrency host",
            audio_enabled=True,
            video_enabled=False,
            audio_coins_per_minute=10,
            is_active=True,
        )

        db.add(host)
        db.flush()

        get_or_create_wallet(db, caller.id)

        balance = max(
            1000,
            10 * settings.CALL_MINIMUM_INITIAL_BALANCE_MINUTES,
        )

        change_wallet_balance(
            db,
            caller.id,
            balance,
            "credit",
            f"deletion-call-race-{uuid4().hex}",
            description="Synthetic concurrency test funding",
        )

        return {
            "caller_id": caller.id,
            "host_user_id": host_user.id,
            "host_id": host.id,
            "balance": balance,
        }


def lock_user(db, user_id):
    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    assert user is not None
    return user


def backend_pid(db):
    return db.scalar(
        text("SELECT pg_backend_pid()")
    )


def wait_for_blocker(
    sessions,
    blocked_pid,
    blocking_pid,
    future,
):
    deadline = monotonic() + 5

    with sessions() as observer:
        while monotonic() < deadline:
            if future.done():
                pytest.fail(
                    "Competing transaction finished before "
                    "the expected PostgreSQL lock wait."
                )

            blocked = observer.scalar(
                text(
                    "SELECT :blocker = ANY("
                    "pg_blocking_pids(:blocked))"
                ),
                {
                    "blocker": blocking_pid,
                    "blocked": blocked_pid,
                },
            )

            if blocked:
                return

            sleep(0.05)

    pytest.fail(
        "Expected PostgreSQL lock contention was not observed."
    )


def deletion_payload():
    return AccountDeletionRequest(
        reason="privacy_concern",
        feedback="Synthetic concurrency test",
        deletion_authorization_token="a" * 43,
    )


def call_payload(participants):
    return StartCallRequest(
        host_id=participants["host_id"],
        call_type="audio",
    )


def target_user_id(participants, role):
    if role == "caller":
        return participants["caller_id"]

    return participants["host_user_id"]


def assert_wallet_unchanged(db, participants):
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.user_id == participants["caller_id"]
        )
    )

    assert wallet is not None
    assert wallet.balance_coins == participants["balance"]


@pytest.mark.parametrize("role", ["caller", "host"])
def test_call_creation_wins(
    sessions,
    participants,
    role,
):
    target_id = target_user_id(participants, role)
    pid_queue = Queue()

    def competing_deletion():
        with sessions() as db:
            pid_queue.put(backend_pid(db))

            with pytest.raises(
                deletion.AccountDeletionActiveCallError
            ):
                deletion.request_account_deletion(
                    db,
                    target_id,
                    deletion_payload(),
                    otp_service=Mock(spec_set=["consume_authorization"]),
                )

            db.rollback()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions() as winner:
            winner_pid = backend_pid(winner)

            try:
                # Match the production participant locking order.
                for user_id in sorted(
                    (
                        participants["caller_id"],
                        participants["host_user_id"],
                    ),
                    key=str,
                ):
                    lock_user(winner, user_id)

                caller = winner.get(
                    User,
                    participants["caller_id"],
                )

                future = pool.submit(competing_deletion)

                blocked_pid = pid_queue.get(timeout=5)

                wait_for_blocker(
                    sessions,
                    blocked_pid,
                    winner_pid,
                    future,
                )

                call = _prepare_call(
                    winner,
                    caller,
                    call_payload(participants),
                )

                call_id = call.id

            finally:
                winner.rollback()

        future.result(timeout=15)

    with sessions() as db:
        user = db.get(User, target_id)
        call = db.get(Call, call_id)

        assert user.is_active is True
        assert user.is_deletion_requested is False
        assert user.deletion_requested_at is None
        assert user.scheduled_deletion_at is None
        assert user.tokens_invalidated_at is None
        assert user.deleted_at is None

        assert call is not None
        assert call.status == "initiated"
        assert call.coins_charged == 0

        assert_wallet_unchanged(db, participants)


@pytest.mark.parametrize(
    "role,expected_status,expected_key",
    [
        (
            "caller",
            403,
            "account_deletion.not_allowed",
        ),
        (
            "host",
            409,
            "call.host_unavailable",
        ),
    ],
)
def test_account_deletion_wins(
    sessions,
    participants,
    role,
    expected_status,
    expected_key,
):
    target_id = target_user_id(participants, role)
    pid_queue = Queue()

    def competing_call():
        with sessions() as db:
            caller = db.get(
                User,
                participants["caller_id"],
            )

            pid_queue.put(backend_pid(db))

            with pytest.raises(
                LocalizedHTTPException
            ) as exc:
                _prepare_call(
                    db,
                    caller,
                    call_payload(participants),
                )

            assert exc.value.status_code == expected_status
            assert exc.value.message_key == expected_key

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions() as winner:
            winner_pid = backend_pid(winner)

            try:
                lock_user(winner, target_id)

                future = pool.submit(competing_call)

                blocked_pid = pid_queue.get(timeout=5)

                wait_for_blocker(
                    sessions,
                    blocked_pid,
                    winner_pid,
                    future,
                )

                result = deletion.request_account_deletion(
                    winner,
                    target_id,
                    deletion_payload(),
                    otp_service=Mock(spec_set=["consume_authorization"]),
                )

                assert (
                    result.status
                    == AccountDeletionStatus.PENDING_DELETION
                )

                winner.commit()

            finally:
                winner.rollback()

        future.result(timeout=15)

    with sessions() as db:
        user = db.get(User, target_id)

        assert user.is_active is True
        assert user.is_deletion_requested is True
        assert user.deletion_requested_at is not None
        assert user.scheduled_deletion_at is not None
        assert user.tokens_invalidated_at is not None
        assert user.deleted_at is None

        calls = db.scalars(
            select(Call).where(
                Call.caller_id == participants["caller_id"]
            )
        ).all()

        assert calls == []

        assert_wallet_unchanged(db, participants)
