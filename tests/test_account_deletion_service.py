"""Tests for account deletion and recovery business logic."""

from unittest.mock import Mock
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.database import settings
from app.core.recovery_security import create_recovery_token
from app.services import account_deletion_service as service
from app.models.user import User
from app.schemas.account_deletion import (
    AccountDeletionRequest,
    AccountDeletionStatus,
)
from app.services.account_deletion_service import (
    ACCOUNT_RECOVERY_DAYS,
    AccountAlreadyDeletedError,
    AccountDeletionNotAllowedError,
    AccountDeletionNotRequestedError,
    AccountDeletionUserNotFoundError,
    AccountRecoveryExpiredError,
    cancel_account_deletion_with_token,
    InvalidRecoveryTokenError,
    StaleGoogleTokenError,
    get_account_recovery_status,
    get_account_deletion_status,
    request_account_deletion,
)


@pytest.fixture
def db():
    """Use only the isolated local account deletion database."""

    database_url = make_url(settings.database_url)

    if (
        database_url.host not in ("localhost", "127.0.0.1")
        or database_url.database
        not in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}
    ):
        pytest.fail(
            "Unsafe database configuration. "
            "Use the local account deletion test database."
        )

    engine = create_engine(settings.database_url)

    connection = engine.connect()
    transaction = connection.begin()

    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
    )

    try:
        yield session
    finally:
        session.close()

        if transaction.is_active:
            transaction.rollback()

        connection.close()
        engine.dispose()


@pytest.fixture
def user(db):
    """Create an isolated test user."""

    test_user = User(
        email=f"deletion-{uuid.uuid4()}@example.com",
        name="Account Deletion Test",
        is_active=True,
    )

    db.add(test_user)
    db.flush()

    return test_user


@pytest.fixture
def deletion_request():
    """Return a valid deletion request."""

    return AccountDeletionRequest(
        reason="insufficient_coins",
        feedback="Testing account deletion.",
        deletion_authorization_token="a" * 43,
    )


def test_default_account_status(db, user):
    """New accounts must not be pending deletion."""

    result = get_account_deletion_status(db, user.id)

    assert result.status == AccountDeletionStatus.ACTIVE
    assert result.is_deletion_requested is False
    assert result.scheduled_deletion_at is None
    assert result.can_recover is False


def test_request_account_deletion(
    db, user, deletion_request
):
    """A valid request must schedule account deletion."""

    result = request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    assert result.is_deletion_requested is True
    assert result.status == (
        AccountDeletionStatus.PENDING_DELETION
    )
    assert result.can_recover is True
    assert result.days_remaining == 30

    assert user.deletion_reason == "insufficient_coins"
    assert user.deletion_feedback == (
        "Testing account deletion."
    )
    assert user.tokens_invalidated_at is not None

    # Administrative account status remains unchanged.
    assert user.is_active is True


def test_exact_30_day_recovery_period(
    db, user, deletion_request
):
    """The deadline must be exactly 30 days later."""

    result = request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    duration = (
        result.scheduled_deletion_at
        - result.deletion_requested_at
    )

    assert duration == timedelta(
        days=ACCOUNT_RECOVERY_DAYS
    )


def test_duplicate_request_preserves_deadline(
    db, user, deletion_request
):
    """Repeated requests must not extend the deadline."""

    first_result = request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    second_result = request_account_deletion(
        db,
        user.id,
        AccountDeletionRequest(
            reason="privacy_concern",
            deletion_authorization_token="a" * 43,
        ),
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    assert (
        first_result.scheduled_deletion_at
        == second_result.scheduled_deletion_at
    )

    assert (
        first_result.deletion_requested_at
        == second_result.deletion_requested_at
    )

    assert user.deletion_reason == "insufficient_coins"


def test_cancel_account_deletion(
    db, user, deletion_request
):
    """Users must be able to recover before the deadline."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    result = cancel_account_deletion_with_token(db, _token(user))

    assert result.is_deletion_requested is False
    assert result.requires_login is True

    assert user.is_deletion_requested is False
    assert user.deletion_requested_at is None
    assert user.scheduled_deletion_at is None
    assert user.deletion_reason is None
    assert user.deletion_feedback is None
    assert user.is_active is True


def test_blocked_user_can_recover_without_removing_block(
    db, user, deletion_request
):
    """Recovery cancels deletion but preserves administrative blocking."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )
    blocked_at = datetime.now(timezone.utc)
    user.blocked_at = blocked_at
    db.flush()

    result = cancel_account_deletion_with_token(db, _token(user))

    assert result.requires_login is True
    assert user.is_deletion_requested is False
    assert user.blocked_at == blocked_at
    assert user.is_active is True


def test_recovery_preserves_token_invalidation(
    db, user, deletion_request
):
    """Recovery must preserve the invalidation timestamp."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    invalidated_at = user.tokens_invalidated_at

    cancel_account_deletion_with_token(db, _token(user))

    assert invalidated_at is not None
    assert user.tokens_invalidated_at == invalidated_at


def test_expired_recovery_is_rejected(
    db, user, deletion_request
):
    """Recovery must fail after the 30-day deadline."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    now = datetime.now(timezone.utc)

    user.deletion_requested_at = now - timedelta(days=31)
    user.scheduled_deletion_at = now - timedelta(days=1)

    db.flush()

    with pytest.raises(AccountRecoveryExpiredError):
        cancel_account_deletion_with_token(db, _token(user))

    assert user.is_deletion_requested is True


def test_expired_account_status(
    db, user, deletion_request
):
    """Expired accounts must not be recoverable."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    now = datetime.now(timezone.utc)

    user.deletion_requested_at = now - timedelta(days=31)
    user.scheduled_deletion_at = now - timedelta(days=1)

    db.flush()

    result = get_account_deletion_status(db, user.id)

    assert result.status == (
        AccountDeletionStatus.RECOVERY_EXPIRED
    )
    assert result.days_remaining == 0
    assert result.can_recover is False


def test_cancel_without_deletion_request(db, user):
    """Recovery requires an existing deletion request."""

    with pytest.raises(AccountDeletionNotRequestedError):
        cancel_account_deletion_with_token(db, _token(user))


def test_inactive_user_cannot_request_deletion(
    db, user, deletion_request
):
    """Enforce the current inactive-account policy."""

    user.is_active = False
    db.flush()

    with pytest.raises(AccountDeletionNotAllowedError):
        request_account_deletion(
            db,
            user.id,
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )


def test_suspended_user_cannot_request_deletion(
    db, user, deletion_request
):
    """Enforce the current suspension policy."""

    user.suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(days=7)
    )

    db.flush()

    with pytest.raises(AccountDeletionNotAllowedError):
        request_account_deletion(
            db,
            user.id,
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )


def test_suspended_user_cannot_recover(
    db, user, deletion_request
):
    """Recovery must not bypass administrative suspension."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(days=7)
    )

    user.suspended_until = suspended_until
    db.flush()

    with pytest.raises(AccountDeletionNotAllowedError):
        cancel_account_deletion_with_token(db, _token(user))

    assert user.suspended_until == suspended_until
    assert user.is_deletion_requested is True


def test_deleted_account_cannot_recover(db, user):
    """Finalized accounts cannot be recovered."""

    user.is_active = False
    user.deleted_at = datetime.now(timezone.utc)

    db.flush()

    with pytest.raises(AccountAlreadyDeletedError):
        cancel_account_deletion_with_token(db, _token(user))


def test_deleted_account_cannot_request_deletion(
    db, user, deletion_request
):
    """Finalized accounts cannot start another request."""

    user.is_active = False
    user.deleted_at = datetime.now(timezone.utc)

    db.flush()

    with pytest.raises(AccountAlreadyDeletedError):
        request_account_deletion(
            db,
            user.id,
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )


def test_nonexistent_user(db, deletion_request):
    """Unknown users must be rejected."""

    with pytest.raises(AccountDeletionUserNotFoundError):
        request_account_deletion(
            db,
            uuid.uuid4(),
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )


def test_remaining_recovery_days(
    db, user, deletion_request
):
    """Remaining recovery days must be calculated correctly."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    now = datetime.now(timezone.utc)

    user.deletion_requested_at = now - timedelta(days=20)
    user.scheduled_deletion_at = now + timedelta(days=10)

    db.flush()

    result = get_account_deletion_status(db, user.id)

    assert result.days_remaining == 10
    assert result.can_recover is True


def test_expired_request_cannot_extend_deadline(
    db, user, deletion_request
):
    """Expired requests must not start a new recovery period."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    now = datetime.now(timezone.utc)

    user.deletion_requested_at = now - timedelta(days=31)
    user.scheduled_deletion_at = now - timedelta(days=1)

    db.flush()

    original_deadline = user.scheduled_deletion_at

    with pytest.raises(AccountRecoveryExpiredError):
        request_account_deletion(
            db,
            user.id,
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )

    assert user.scheduled_deletion_at == original_deadline


def test_new_request_after_successful_recovery(
    db, user, deletion_request
):
    """Recovered users can request deletion again."""

    request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    cancel_account_deletion_with_token(db, _token(user))

    result = request_account_deletion(
        db,
        user.id,
        AccountDeletionRequest(
            reason="privacy_concern",
            deletion_authorization_token="a" * 43,
        ),
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    assert result.is_deletion_requested is True
    assert result.days_remaining == 30
    assert user.deletion_reason == "privacy_concern"


def _token(user):
    # For negative state tests, deliberately sign a synthetic request timestamp.
    return create_recovery_token(
        user.id, user.deletion_requested_at or datetime.now(timezone.utc)
    )


def test_missing_recovery_token(db, user, deletion_request):
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    with pytest.raises(InvalidRecoveryTokenError):
        cancel_account_deletion_with_token(db, "")
    assert user.is_deletion_requested


def test_recovery_token_replay(db, user, deletion_request):
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    token = _token(user)
    cancel_account_deletion_with_token(db, token)
    with pytest.raises(AccountDeletionNotRequestedError):
        cancel_account_deletion_with_token(db, token)


def test_old_token_cannot_cancel_new_request(db, user, deletion_request, monkeypatch):
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    token = _token(user)
    first = user.deletion_requested_at
    cancel_account_deletion_with_token(db, token)
    monkeypatch.setattr(service, "_utc_now", lambda: first + timedelta(seconds=1))
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    with pytest.raises(InvalidRecoveryTokenError):
        cancel_account_deletion_with_token(db, token)
    assert user.is_deletion_requested


def test_token_expires_during_lock_wait(db, user, deletion_request, monkeypatch):
    import jwt
    from unittest.mock import Mock
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    token = _token(user)
    claims = service.decode_recovery_token(token)
    decoder = Mock(side_effect=[claims, jwt.ExpiredSignatureError("expired")])
    monkeypatch.setattr(service, "decode_recovery_token", decoder)
    with pytest.raises(InvalidRecoveryTokenError):
        cancel_account_deletion_with_token(db, token)
    assert decoder.call_count == 2
    assert user.is_deletion_requested


def test_stale_google_token(db, user, deletion_request):
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    with pytest.raises(StaleGoogleTokenError):
        get_account_recovery_status(db, user.id, google_issued_at=int(user.deletion_requested_at.timestamp()))


def test_fresh_google_token(db, user, deletion_request):
    request_account_deletion(db, user.id, deletion_request, otp_service=Mock(spec_set=["consume_authorization"]))
    user.deletion_requested_at -= timedelta(seconds=10)
    user.scheduled_deletion_at -= timedelta(seconds=10)
    db.flush()
    result = get_account_recovery_status(db, user.id, google_issued_at=int(datetime.now(timezone.utc).timestamp()))
    assert result.recovery_token
    assert result.recovery_token_expires_in == 300
    assert cancel_account_deletion_with_token(db, result.recovery_token).requires_login


# ============================================================
# PostgreSQL active-call account deletion protection
# ============================================================


@pytest.fixture
def deletion_call_factory(db, user):
    """Create synthetic calls inside the rollback-only test transaction."""

    from app.models.call import Call
    from app.models.host import Host

    def make(status, role):
        other_user = User(
            email=f"deletion-call-{uuid.uuid4()}@example.com",
            name="Synthetic call participant",
            is_active=True,
        )

        db.add(other_user)
        db.flush()

        if role == "caller":
            caller = user
            host_user = other_user

        elif role == "host":
            caller = other_user
            host_user = user

        else:
            raise AssertionError(f"Unexpected role: {role}")

        host = Host(
            user_id=host_user.id,
            display_name="Synthetic deletion test host",
            audio_enabled=True,
            video_enabled=False,
            audio_coins_per_minute=10,
            is_active=True,
        )

        db.add(host)
        db.flush()

        now = datetime.now(timezone.utc)

        call = Call(
            caller_id=caller.id,
            host_id=host.id,
            room_name=f"deletion-test-{uuid.uuid4().hex}",
            call_type="audio",
            status=status,
            coins_per_minute=10,
            coins_charged=0,
            host_earnings_coins=0,
            platform_revenue_coins=0,
            duration_seconds=0,
            started_at=now,
        )

        if status in ("initiated", "ringing"):
            call.expires_at = now + timedelta(minutes=1)

        if status in ("accepted", "ended"):
            call.answered_at = now

        if status == "ended":
            call.ended_at = now
            call.billing_reconciled_at = now

        if status == "rejected":
            call.rejected_at = now

        db.add(call)
        db.flush()

        return call, other_user

    return make


@pytest.mark.parametrize("role", ["caller", "host"])
@pytest.mark.parametrize(
    "status",
    ["initiated", "ringing", "accepted"],
)
def test_postgres_active_call_blocks_deletion(
    db,
    user,
    deletion_request,
    deletion_call_factory,
    role,
    status,
    monkeypatch,
):
    from unittest.mock import Mock

    call, _ = deletion_call_factory(status, role)

    revoke_tokens = Mock()
    queue_notifications = Mock()

    monkeypatch.setattr(
        service,
        "revoke_all_refresh_tokens",
        revoke_tokens,
    )

    monkeypatch.setattr(
        service,
        "queue_deletion_request_notifications",
        queue_notifications,
    )

    fields = (
        "is_active",
        "is_deletion_requested",
        "deletion_requested_at",
        "scheduled_deletion_at",
        "deletion_reason",
        "deletion_feedback",
        "deleted_at",
        "tokens_invalidated_at",
        "updated_at",
    )

    before = {
        field: getattr(user, field)
        for field in fields
    }

    with pytest.raises(service.AccountDeletionActiveCallError):
        request_account_deletion(
            db,
            user.id,
            deletion_request,
            otp_service=Mock(spec_set=["consume_authorization"]),
        )

    db.flush()
    db.refresh(user)
    db.refresh(call)

    after = {
        field: getattr(user, field)
        for field in fields
    }

    assert after == before
    assert user.is_active is True
    assert user.is_deletion_requested is False
    assert call.status == status
    assert call.coins_charged == 0

    revoke_tokens.assert_not_called()
    queue_notifications.assert_not_called()


@pytest.mark.parametrize("role", ["caller", "host"])
@pytest.mark.parametrize(
    "status",
    ["ended", "rejected", "cancelled", "failed"],
)
def test_postgres_terminal_call_allows_deletion(
    db,
    user,
    deletion_request,
    deletion_call_factory,
    role,
    status,
):
    call, _ = deletion_call_factory(status, role)

    result = request_account_deletion(
        db,
        user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    assert result.status == AccountDeletionStatus.PENDING_DELETION
    assert result.is_deletion_requested is True
    assert result.days_remaining == 30

    db.refresh(call)

    assert call.status == status
    assert call.coins_charged == 0


@pytest.mark.parametrize(
    "status",
    ["initiated", "ringing", "accepted"],
)
def test_postgres_unrelated_call_allows_deletion(
    db,
    deletion_request,
    deletion_call_factory,
    status,
):
    call, _ = deletion_call_factory(status, "caller")

    unrelated_user = User(
        email=f"deletion-unrelated-{uuid.uuid4()}@example.com",
        name="Unrelated synthetic user",
        is_active=True,
    )

    db.add(unrelated_user)
    db.flush()

    result = request_account_deletion(
        db,
        unrelated_user.id,
        deletion_request,
        otp_service=Mock(spec_set=["consume_authorization"]),
    )

    assert result.status == AccountDeletionStatus.PENDING_DELETION
    assert result.is_deletion_requested is True

    db.refresh(call)

    assert call.status == status
    assert call.coins_charged == 0
