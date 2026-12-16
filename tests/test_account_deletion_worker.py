
"""Tests for automatic account soft deletion."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import settings
from app.models.user import User
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.wallet_service import (
    get_or_create_wallet,
    change_wallet_balance,
)
from app.services.account_deletion_service import (
    finalize_expired_accounts,
    build_account_deletion_data,
)
from app.schemas.account_deletion import AccountDeletionStatus
from app.workers import account_deletion_worker as worker


def test_worker_does_not_log_failure_details(monkeypatch, caplog):
    monkeypatch.setattr(worker, "_run_cycle", AsyncMock(side_effect=RuntimeError("private-marker")))
    monkeypatch.setattr(worker.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.run())
    assert "Account deletion processing failed" in caplog.text
    assert "private-marker" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.fixture
def db():
    engine = create_engine(settings.database_url)

    if (
        engine.url.host not in ("localhost", "127.0.0.1")
        or engine.url.database not in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}
    ):
        engine.dispose()
        pytest.fail("Only the local account deletion test database is allowed.")

    with engine.connect() as connection:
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
            engine.dispose()


def make_user(db, *, expired=False, pending=True):
    now = datetime.now(timezone.utc)

    requested_at = now - timedelta(
        days=31 if expired else 10
    )

    user = User(
        email=f"deletion-worker-{uuid4().hex}@example.com",
        name="Account Deletion Worker Test",
        google_id=uuid4().hex,
        is_active=True,
        is_deletion_requested=pending,
    )

    if pending:
        user.deletion_requested_at = requested_at
        user.scheduled_deletion_at = (
            requested_at + timedelta(days=30)
        )
        user.deletion_reason = "privacy_concern"
        user.deletion_feedback = "Test feedback"
        user.tokens_invalidated_at = requested_at

    db.add(user)
    db.flush()

    return user


def test_expired_account_is_soft_deleted(db):
    user = make_user(db, expired=True)

    user_id = user.id

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    stored_user = db.get(User, user_id)

    assert stored_user is not None
    assert stored_user.is_active is False
    assert stored_user.is_deletion_requested is False
    assert stored_user.deleted_at is not None

    data = build_account_deletion_data(stored_user)

    assert data.status == AccountDeletionStatus.DELETED
    assert data.can_recover is False


def test_user_profile_data_is_preserved(db):
    user = make_user(db, expired=True)

    original = {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "google_id": user.google_id,
        "profile_picture": user.profile_picture,
        "password_hash": user.password_hash,
        "deletion_reason": user.deletion_reason,
        "deletion_feedback": user.deletion_feedback,
        "deletion_requested_at": user.deletion_requested_at,
        "scheduled_deletion_at": user.scheduled_deletion_at,
    }

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    stored_user = db.get(User, original["id"])

    for field, value in original.items():
        assert getattr(stored_user, field) == value


def test_wallet_balance_is_preserved(db):
    user = make_user(db, expired=True)

    user_id = user.id

    wallet = get_or_create_wallet(db, user_id)

    assert wallet.balance_coins == 0

    wallet_id = wallet.id

    transaction = change_wallet_balance(
        db=db,
        user_id=user_id,
        amount_coins=500,
        transaction_type="credit",
        idempotency_key=f"deletion-test-{uuid4().hex}",
        description="Account deletion wallet preservation test",
    )

    transaction_id = transaction.id

    db.flush()
    db.refresh(wallet)

    assert wallet.balance_coins == 500
    assert transaction.balance_before == 0
    assert transaction.balance_after == 500

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    stored_user = db.get(User, user_id)
    stored_wallet = db.get(Wallet, wallet_id)
    stored_transaction = db.get(
        WalletTransaction,
        transaction_id,
    )

    assert stored_user is not None
    assert stored_user.is_active is False
    assert stored_user.deleted_at is not None

    assert stored_wallet is not None
    assert stored_wallet.balance_coins == 500
    assert stored_wallet.user_id == user_id

    assert stored_transaction is not None
    assert stored_transaction.wallet_id == wallet_id
    assert stored_transaction.user_id == user_id
    assert stored_transaction.amount_coins == 500
    assert stored_transaction.transaction_type == "credit"
    assert stored_transaction.balance_before == 0
    assert stored_transaction.balance_after == 500


def test_pending_account_is_not_deleted_early(db):
    user = make_user(db, expired=False)

    assert finalize_expired_accounts(db) == 0

    assert user.is_active is True
    assert user.is_deletion_requested is True
    assert user.deleted_at is None


def test_active_account_is_not_deleted(db):
    user = make_user(db, pending=False)

    assert finalize_expired_accounts(db) == 0

    assert user.is_active is True
    assert user.deleted_at is None


def test_recovered_account_is_not_deleted(db):
    user = make_user(db, expired=False)

    user.is_deletion_requested = False
    user.deletion_requested_at = None
    user.scheduled_deletion_at = None
    user.deletion_reason = None
    user.deletion_feedback = None

    db.flush()

    assert finalize_expired_accounts(db) == 0

    assert user.is_active is True
    assert user.deleted_at is None


def test_finalization_is_idempotent(db):
    user = make_user(db, expired=True)

    assert finalize_expired_accounts(db) == 1

    deleted_at = user.deleted_at

    assert finalize_expired_accounts(db) == 0
    assert user.deleted_at == deleted_at


def test_batch_limit(db):
    users = [
        make_user(db, expired=True)
        for _ in range(3)
    ]

    assert finalize_expired_accounts(
        db, batch_size=2
    ) == 2

    assert sum(
        user.deleted_at is not None
        for user in users
    ) == 2

    assert finalize_expired_accounts(
        db, batch_size=2
    ) == 1

    assert all(
        user.deleted_at is not None
        for user in users
    )


@pytest.mark.parametrize(
    "batch_size",
    (0, -1, 51, True, 1.5),
)
def test_invalid_batch_size(db, batch_size):
    with pytest.raises(ValueError):
        finalize_expired_accounts(
            db,
            batch_size=batch_size,
        )


def test_worker_commits_successful_batch(monkeypatch):
    session = MagicMock()
    factory = MagicMock()

    factory.return_value.__enter__.return_value = session

    finalize = MagicMock(return_value=3)

    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(
        worker,
        "finalize_expired_accounts",
        finalize,
    )

    assert worker._finalize_batch() == 3

    finalize.assert_called_once_with(
        session,
        batch_size=worker.BATCH_SIZE,
    )

    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_worker_rolls_back_failed_batch(monkeypatch):
    session = MagicMock()
    factory = MagicMock()

    factory.return_value.__enter__.return_value = session

    finalize = MagicMock(
        side_effect=RuntimeError("Database unavailable")
    )

    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(
        worker,
        "finalize_expired_accounts",
        finalize,
    )

    with pytest.raises(RuntimeError):
        worker._finalize_batch()

    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_worker_processes_multiple_batches(monkeypatch):
    finalize = MagicMock(
        side_effect=[50, 50, 20]
    )

    monkeypatch.setattr(
        worker,
        "_finalize_batch",
        finalize,
    )

    assert asyncio.run(worker._run_cycle()) == 120
    assert finalize.call_count == 3


def test_worker_handles_empty_batch(monkeypatch):
    finalize = MagicMock(return_value=0)

    monkeypatch.setattr(
        worker,
        "_finalize_batch",
        finalize,
    )

    assert asyncio.run(worker._run_cycle()) == 0
    finalize.assert_called_once()

# ============================================================
# Account deletion refresh token database tests
# ============================================================

from uuid import UUID

from app.core.security import decode_refresh_token
from app.models.refresh_token import RefreshToken
from app.schemas.account_deletion import AccountDeletionRequest
from app.services.account_deletion_service import (
    request_account_deletion,
)
from app.services.refresh_token_service import (
    register_refresh_token,
    revoke_refresh_token,
    hash_refresh_token,
)


def make_refresh_token(db, user):
    token = register_refresh_token(db, user.id)

    db.flush()

    decoded_user_id, token_id = decode_refresh_token(token)

    assert decoded_user_id == user.id

    record = db.get(RefreshToken, UUID(token_id))

    assert record is not None
    assert record.revoked_at is None
    assert record.token_hash == hash_refresh_token(token)

    return token, record


def test_deletion_request_revokes_refresh_tokens(db):
    user = make_user(db, pending=False)

    _, first = make_refresh_token(db, user)
    _, second = make_refresh_token(db, user)

    first_id = first.id
    second_id = second.id

    request = AccountDeletionRequest(
        reason="privacy_concern",
        feedback="Refresh token revocation test",
        deletion_authorization_token="a" * 43,
    )

    request_account_deletion(
        db,
        user.id,
        request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    db.flush()
    db.expire_all()

    assert db.get(RefreshToken, first_id).revoked_at is not None
    assert db.get(RefreshToken, second_id).revoked_at is not None
    assert user.is_deletion_requested is True


def test_finalization_revokes_remaining_refresh_tokens(db):
    user = make_user(db, expired=True)

    _, first = make_refresh_token(db, user)
    _, second = make_refresh_token(db, user)

    first_id = first.id
    second_id = second.id

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    assert db.get(RefreshToken, first_id).revoked_at is not None
    assert db.get(RefreshToken, second_id).revoked_at is not None
    assert user.is_active is False
    assert user.deleted_at is not None


def test_finalization_preserves_previous_revocation(db):
    user = make_user(db, expired=True)

    token, record = make_refresh_token(db, user)

    token_id = record.id

    assert revoke_refresh_token(
        db,
        token_id,
        token,
    ) is True

    db.flush()
    db.refresh(record)

    original_revoked_at = record.revoked_at

    assert original_revoked_at is not None

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    stored = db.get(RefreshToken, token_id)

    assert stored is not None
    assert stored.revoked_at == original_revoked_at


def test_finalization_does_not_revoke_other_users_tokens(db):
    expired_user = make_user(db, expired=True)
    active_user = make_user(db, pending=False)

    _, expired_token = make_refresh_token(db, expired_user)
    _, active_token = make_refresh_token(db, active_user)

    expired_token_id = expired_token.id
    active_token_id = active_token.id

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    assert db.get(
        RefreshToken,
        expired_token_id,
    ).revoked_at is not None

    assert db.get(
        RefreshToken,
        active_token_id,
    ).revoked_at is None

    assert active_user.is_active is True


def test_finalization_preserves_refresh_token_records(db):
    user = make_user(db, expired=True)

    _, record = make_refresh_token(db, user)

    original = {
        "id": record.id,
        "user_id": record.user_id,
        "token_hash": record.token_hash,
        "expires_at": record.expires_at,
        "created_at": record.created_at,
    }

    assert finalize_expired_accounts(db) == 1

    db.expire_all()

    stored = db.get(RefreshToken, original["id"])

    assert stored is not None
    assert stored.revoked_at is not None

    for field, value in original.items():
        assert getattr(stored, field) == value
