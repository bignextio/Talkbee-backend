"""PostgreSQL account deletion concurrency tests."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time
from uuid import uuid4

import pytest

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.database import settings
from app.core.recovery_security import create_recovery_token
from app.api.routes.admin_app_users import _apply_admin_deletion
from app.models.user import User
from app.services import account_deletion_service as service


@pytest.fixture
def sessions():
    engine = create_engine(settings.database_url)

    try:
        if (
            engine.url.host not in ("localhost", "127.0.0.1")
            or engine.url.database not in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}
        ):
            pytest.fail(
                "Only the local account deletion test database is allowed."
            )

        with Session(engine) as first, Session(engine) as second:
            ids = []

            def make_user(*, expired=True):
                now = datetime.now(timezone.utc)

                requested = now - timedelta(
                    days=31 if expired else 29
                )

                user = User(
                    email=f"deletion-concurrency-{uuid4().hex}@example.com",
                    name="Synthetic concurrency test",
                    is_active=True,
                    is_deletion_requested=True,
                    deletion_requested_at=requested,
                    scheduled_deletion_at=requested + timedelta(days=30),
                    deletion_reason="privacy_concern",
                    tokens_invalidated_at=requested,
                )

                first.add(user)
                first.flush()

                uid = user.id
                first.commit()

                ids.append(uid)

                return uid, requested

            try:
                existing = first.scalar(
                    select(User.id)
                    .where(User.is_deletion_requested.is_(True))
                    .limit(1)
                )

                assert existing is None, (
                    "Test database must have no existing "
                    "pending deletion requests."
                )

                first.rollback()

                yield first, second, make_user

            finally:
                first.rollback()
                second.rollback()

                # Remove only synthetic test users and their
                # automatically generated referral codes.
                for uid in ids:
                    user = first.get(User, uid)

                    if user is not None:
                        assert (
                            user.email.startswith("deletion-concurrency-")
                            and user.email.endswith("@example.com")
                            and user.name == "Synthetic concurrency test"
                        ) or (
                            user.email == f"deleted+{uid}@invalid.talkbee"
                            and user.name == "Deleted user"
                        )

                        first.execute(
                            text(
                                "DELETE FROM referral_codes "
                                "WHERE user_id = :uid"
                            ),
                            {"uid": uid},
                        )

                        first.delete(user)

                first.commit()

    finally:
        engine.dispose()


def lock_user(db, uid):
    return db.scalar(
        select(User)
        .where(User.id == uid)
        .with_for_update()
    )


def bounded(db):
    db.execute(text("SET LOCAL lock_timeout = '2s'"))
    db.execute(text("SET LOCAL statement_timeout = '5s'"))


def test_locked_account_skipped_then_retried(sessions):
    first, second, make = sessions

    uid, _ = make()

    lock_user(first, uid)

    bounded(second)

    assert service.finalize_expired_accounts(second) == 0

    second.commit()
    first.rollback()

    assert service.finalize_expired_accounts(second) == 1

    second.commit()

    assert first.get(User, uid).deleted_at is not None


def test_two_workers_do_not_finalize_same_account(sessions):
    first, second, make = sessions

    uid, _ = make()

    assert service.finalize_expired_accounts(first) == 1

    bounded(second)

    assert service.finalize_expired_accounts(second) == 0

    second.commit()
    first.commit()

    assert service.finalize_expired_accounts(second) == 0

    assert second.get(User, uid).is_active is False


def test_finalization_rollback_allows_retry(sessions):
    first, second, make = sessions

    uid, _ = make()

    assert service.finalize_expired_accounts(first) == 1

    first.rollback()

    user = second.get(User, uid)

    assert user.is_active is True
    assert user.is_deletion_requested is True
    assert user.deleted_at is None

    assert service.finalize_expired_accounts(second) == 1

    second.commit()


def test_recovery_wins_before_deadline(sessions, monkeypatch):
    first, second, make = sessions

    uid, requested = make(expired=False)

    token = create_recovery_token(uid, requested)

    service.cancel_account_deletion_with_token(
        first,
        token,
    )

    # Simulate a worker scan after the original deadline
    # while the recovery transaction holds the row lock.
    monkeypatch.setattr(
        service,
        "_utc_now",
        lambda: requested + timedelta(days=31),
    )

    bounded(second)

    assert service.finalize_expired_accounts(second) == 0

    second.commit()
    first.commit()

    assert service.finalize_expired_accounts(second) == 0

    user = second.get(User, uid)

    assert user.is_active is True
    assert user.is_deletion_requested is False
    assert user.deleted_at is None


def test_admin_deletion_serializes_with_concurrent_recovery(sessions):
    """Recovery waiting behind admin deletion must observe terminal state."""

    first, second, make_user = sessions
    uid, requested = make_user(expired=False)
    recovery_token = create_recovery_token(uid, requested)

    _apply_admin_deletion(first, uid)

    second.execute(text("SET LOCAL lock_timeout = '8s'"))
    second.execute(text("SET LOCAL statement_timeout = '10s'"))
    second_pid = second.scalar(text("SELECT pg_backend_pid()"))
    started = Event()

    def recover():
        started.set()
        try:
            service.cancel_account_deletion_with_token(
                second,
                recovery_token,
            )
        except service.AccountAlreadyDeletedError:
            second.rollback()
            return "admin_deletion_won"
        return "recovery_won"

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(recover)
        assert started.wait(timeout=2)

        deadline = time.monotonic() + 5
        blocked_on_lock = False
        while time.monotonic() < deadline:
            wait_event = first.scalar(
                text(
                    "SELECT wait_event_type FROM pg_stat_activity "
                    "WHERE pid = :pid"
                ),
                {"pid": second_pid},
            )
            if wait_event == "Lock":
                blocked_on_lock = True
                break
            time.sleep(0.02)

        assert blocked_on_lock, "Recovery did not wait on the locked user row."
        first.commit()
        assert future.result(timeout=5) == "admin_deletion_won"

    user = first.get(User, uid)
    assert user.deleted_at is not None
    assert user.is_deletion_requested is False
    assert user.is_active is False


def test_recovery_rejected_after_deadline(sessions):
    first, second, make = sessions

    uid, requested = make()

    token = create_recovery_token(uid, requested)

    with pytest.raises(service.AccountRecoveryExpiredError):
        service.cancel_account_deletion_with_token(
            first,
            token,
        )

    first.rollback()

    assert service.finalize_expired_accounts(second) == 1

    second.commit()

    with pytest.raises(service.AccountAlreadyDeletedError):
        service.cancel_account_deletion_with_token(
            first,
            token,
        )
