"""Unit tests for administrator report moderation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.core.exceptions import LocalizedHTTPException
from app.models.outbox_event import OutboxEvent
from app.models.report_moderation_action import (
    ModerationAction,
    ReportModerationAction,
)
from app.schemas.report_moderation import (
    ReportModerationRequest,
)
from app.services import report_moderation_service as service


@pytest.fixture
def env(monkeypatch):
    now = datetime.now(timezone.utc)

    admin = SimpleNamespace(
        id=uuid4(),
        role="admin",
        is_active=True,
        suspended_until=None,
    )

    reported_user = SimpleNamespace(
        id=uuid4(),
        role="user",
        is_active=True,
        suspended_until=None,
        updated_at=now,
    )

    report = SimpleNamespace(
        id=uuid4(),
        reported_user_id=reported_user.id,
        status="under_review",
        admin_notes="Existing investigation notes",
        reviewed_by=None,
        reviewed_at=None,
        updated_at=now,
    )

    host = SimpleNamespace(
        id=uuid4(),
        user_id=reported_user.id,
        is_active=True,
    )

    db = MagicMock()
    db.get.return_value = admin

    db.scalar.side_effect = [
        report,
        reported_user,
        host,
    ]

    def assign_audit_id(record):
        record.id = uuid4()

    db.refresh.side_effect = assign_audit_id

    revoke_tokens = MagicMock(return_value=2)
    terminate_calls = MagicMock(return_value=1)

    monkeypatch.setattr(
        service,
        "revoke_all_refresh_tokens",
        revoke_tokens,
    )

    monkeypatch.setattr(
        service,
        "terminate_calls_for_account",
        terminate_calls,
    )

    return SimpleNamespace(
        db=db,
        admin=admin,
        user=reported_user,
        report=report,
        host=host,
        revoke_tokens=revoke_tokens,
        terminate_calls=terminate_calls,
    )


def perform_action(
    env,
    action,
    suspended_until=None,
):
    payload = ReportModerationRequest(
        action=action,
        reason="Administrator investigation completed",
        suspended_until=suspended_until,
    )

    return service.moderate_report(
        db=env.db,
        report_id=env.report.id,
        admin_id=env.admin.id,
        payload=payload,
    )


def assert_no_restriction(env):
    env.revoke_tokens.assert_not_called()
    env.terminate_calls.assert_not_called()


def assert_no_transaction_control(env):
    env.db.commit.assert_not_called()
    env.db.rollback.assert_not_called()


# ---------------------------------------------------------
# Non-restrictive moderation actions
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "action,expected_status",
    [
        ("dismiss", "dismissed"),
        ("warning", "resolved"),
        ("close", "resolved"),
    ],
)
def test_non_restrictive_actions(
    env,
    action,
    expected_status,
):
    result = perform_action(env, action)

    assert result.action.value == action
    assert result.new_status.value == expected_status

    assert env.report.status == expected_status
    assert env.user.is_active is True
    assert env.user.suspended_until is None
    assert env.host.is_active is True

    assert_no_restriction(env)
    assert_no_transaction_control(env)


@pytest.mark.parametrize(
    "action",
    ["dismiss", "warning", "close"],
)
def test_preserves_existing_suspension(env, action):
    expiry = datetime.now(timezone.utc) + timedelta(days=3)

    env.user.suspended_until = expiry

    result = perform_action(env, action)

    assert env.user.suspended_until == expiry
    assert result.previous_suspended_until == expiry
    assert result.new_suspended_until == expiry

    assert_no_restriction(env)


@pytest.mark.parametrize(
    "action",
    ["dismiss", "warning", "close"],
)
def test_does_not_reactivate_inactive_account(env, action):
    env.user.is_active = False

    result = perform_action(env, action)

    assert env.user.is_active is False
    assert result.previous_is_active is False
    assert result.new_is_active is False

    assert_no_restriction(env)


# ---------------------------------------------------------
# Temporary suspension
# ---------------------------------------------------------


def test_temporary_suspension(env):
    expiry = datetime.now(timezone.utc) + timedelta(days=7)

    result = perform_action(
        env,
        "temporary_suspension",
        expiry,
    )

    assert env.user.is_active is True
    assert env.user.suspended_until == expiry
    assert env.host.is_active is True
    assert env.report.status == "resolved"

    assert result.previous_suspended_until is None
    assert result.new_suspended_until == expiry
    assert result.new_is_active is True

    env.revoke_tokens.assert_called_once()
    env.terminate_calls.assert_called_once()

    assert_no_transaction_control(env)


def test_suspension_revokes_correct_account_tokens(env):
    expiry = datetime.now(timezone.utc) + timedelta(days=1)

    perform_action(env, "temporary_suspension", expiry)

    assert (
        env.revoke_tokens.call_args.kwargs["user_id"]
        == env.user.id
    )

    assert (
        env.revoke_tokens.call_args.kwargs["db"]
        is env.db
    )


def test_suspension_terminates_correct_account_calls(env):
    expiry = datetime.now(timezone.utc) + timedelta(days=1)

    perform_action(env, "temporary_suspension", expiry)

    assert (
        env.terminate_calls.call_args.kwargs["user_id"]
        == env.user.id
    )

    assert (
        env.terminate_calls.call_args.kwargs["db"]
        is env.db
    )


def test_existing_suspension_can_be_extended(env):
    original = datetime.now(timezone.utc) + timedelta(days=2)
    extended = original + timedelta(days=5)

    env.user.suspended_until = original

    result = perform_action(
        env,
        "temporary_suspension",
        extended,
    )

    assert env.user.suspended_until == extended
    assert result.previous_suspended_until == original
    assert result.new_suspended_until == extended


def test_existing_suspension_cannot_be_shortened(env):
    original = datetime.now(timezone.utc) + timedelta(days=7)
    shorter = original - timedelta(days=2)

    env.user.suspended_until = original

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(
            env,
            "temporary_suspension",
            shorter,
        )

    assert error.value.status_code == 409
    assert env.user.suspended_until == original
    assert env.report.status == "under_review"

    env.db.add.assert_not_called()
    assert_no_restriction(env)


def test_inactive_account_cannot_be_temporarily_suspended(env):
    env.user.is_active = False

    expiry = datetime.now(timezone.utc) + timedelta(days=1)

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(
            env,
            "temporary_suspension",
            expiry,
        )

    assert error.value.status_code == 409
    assert env.user.is_active is False

    env.db.add.assert_not_called()
    assert_no_restriction(env)


def test_expired_suspension_can_be_replaced(env):
    original = datetime.now(timezone.utc) - timedelta(days=1)
    expiry = datetime.now(timezone.utc) + timedelta(days=3)

    env.user.suspended_until = original

    result = perform_action(
        env,
        "temporary_suspension",
        expiry,
    )

    assert result.previous_suspended_until == original
    assert result.new_suspended_until == expiry


def test_expiry_rechecked_inside_service(env):
    payload = ReportModerationRequest.model_construct(
        action=ModerationAction.TEMPORARY_SUSPENSION,
        reason="Expired suspension test",
        suspended_until=(
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ),
    )

    with pytest.raises(LocalizedHTTPException) as error:
        service.moderate_report(
            db=env.db,
            report_id=env.report.id,
            admin_id=env.admin.id,
            payload=payload,
        )

    assert error.value.status_code == 422
    assert_no_restriction(env)
    env.db.add.assert_not_called()


# ---------------------------------------------------------
# Permanent deactivation
# ---------------------------------------------------------


def test_permanent_deactivation(env):
    result = perform_action(
        env,
        "permanent_deactivation",
    )

    assert env.user.is_active is False
    assert env.host.is_active is False
    assert env.user.suspended_until is None
    assert env.report.status == "resolved"

    assert result.previous_is_active is True
    assert result.new_is_active is False

    env.revoke_tokens.assert_called_once()
    env.terminate_calls.assert_called_once()

    assert_no_transaction_control(env)


def test_deactivation_without_host_profile(env):
    env.db.scalar.side_effect = [
        env.report,
        env.user,
        None,
    ]

    result = perform_action(
        env,
        "permanent_deactivation",
    )

    assert env.user.is_active is False
    assert result.new_is_active is False

    env.revoke_tokens.assert_called_once()
    env.terminate_calls.assert_called_once()


def test_deactivation_clears_temporary_suspension(env):
    expiry = datetime.now(timezone.utc) + timedelta(days=7)

    env.user.suspended_until = expiry

    result = perform_action(
        env,
        "permanent_deactivation",
    )

    assert env.user.is_active is False
    assert env.user.suspended_until is None

    assert result.previous_suspended_until == expiry
    assert result.new_suspended_until is None


def test_already_inactive_account_remains_inactive(env):
    env.user.is_active = False

    result = perform_action(
        env,
        "permanent_deactivation",
    )

    assert result.previous_is_active is False
    assert result.new_is_active is False

    env.revoke_tokens.assert_called_once()
    env.terminate_calls.assert_called_once()


# ---------------------------------------------------------
# Administrator authorization
# ---------------------------------------------------------


def test_missing_administrator(env):
    env.db.get.return_value = None

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 403
    env.db.scalar.assert_not_called()
    env.db.add.assert_not_called()


def test_regular_user_cannot_moderate(env):
    env.admin.role = "user"

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 403
    env.db.scalar.assert_not_called()


def test_inactive_administrator_cannot_moderate(env):
    env.admin.is_active = False

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 403
    env.db.scalar.assert_not_called()


def test_suspended_administrator_cannot_moderate(env):
    env.admin.suspended_until = (
        datetime.now(timezone.utc) + timedelta(days=1)
    )

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 403
    env.db.scalar.assert_not_called()


def test_expired_admin_suspension_allows_moderation(env):
    env.admin.suspended_until = (
        datetime.now(timezone.utc) - timedelta(days=1)
    )

    result = perform_action(env, "warning")

    assert result.action == ModerationAction.WARNING


@pytest.mark.parametrize(
    "action",
    ["temporary_suspension", "permanent_deactivation"],
)
def test_administrator_cannot_restrict_self(env, action):
    env.user.id = env.admin.id
    env.report.reported_user_id = env.admin.id
    env.user.role = "admin"

    expiry = (
        datetime.now(timezone.utc) + timedelta(days=1)
        if action == "temporary_suspension"
        else None
    )

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, action, expiry)

    assert error.value.status_code == 403
    assert_no_restriction(env)
    env.db.add.assert_not_called()


@pytest.mark.parametrize(
    "action",
    ["temporary_suspension", "permanent_deactivation"],
)
def test_other_administrator_is_protected(env, action):
    env.user.role = "admin"

    expiry = (
        datetime.now(timezone.utc) + timedelta(days=1)
        if action == "temporary_suspension"
        else None
    )

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, action, expiry)

    assert error.value.status_code == 403
    assert_no_restriction(env)
    env.db.add.assert_not_called()


# ---------------------------------------------------------
# Report validation
# ---------------------------------------------------------


def test_report_not_found(env):
    env.db.scalar.side_effect = [None]

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 404
    env.db.add.assert_not_called()


def test_reported_account_not_found(env):
    env.db.scalar.side_effect = [
        env.report,
        None,
    ]

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 404
    env.db.add.assert_not_called()


@pytest.mark.parametrize(
    "status",
    ["pending", "resolved", "dismissed"],
)
def test_moderation_requires_under_review_status(env, status):
    env.report.status = status

    with pytest.raises(LocalizedHTTPException) as error:
        perform_action(env, "warning")

    assert error.value.status_code == 409
    assert env.report.status == status

    assert_no_restriction(env)
    env.db.add.assert_not_called()


# ---------------------------------------------------------
# Audit logging
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        "dismiss",
        "warning",
        "temporary_suspension",
        "permanent_deactivation",
        "close",
    ],
)
def test_all_actions_create_audit_record(env, action):
    expiry = (
        datetime.now(timezone.utc) + timedelta(days=1)
        if action == "temporary_suspension"
        else None
    )

    result = perform_action(env, action, expiry)

    added_objects = [call.args[0] for call in env.db.add.call_args_list]
    audits = [obj for obj in added_objects if isinstance(obj, ReportModerationAction)]
    outbox_events = [obj for obj in added_objects if isinstance(obj, OutboxEvent)]

    assert len(audits) == 1
    audit = audits[0]

    assert audit.report_id == env.report.id
    assert audit.admin_id == env.admin.id
    assert audit.reported_user_id == env.user.id
    assert audit.action == action
    assert audit.previous_status == "under_review"
    assert audit.new_status == env.report.status
    assert audit.reason == (
        "Administrator investigation completed"
    )

    assert result.id == audit.id

    if action == "warning":
        assert env.db.add.call_count == 2
        assert len(outbox_events) == 1
        event = outbox_events[0]

        assert event.event_type == "moderation.warning"
        assert event.aggregate_id == audit.id
        assert event.payload == {
            "target_type": "user",
            "target_id": str(env.user.id),
            "warning_id": str(audit.id),
            "message": (
                "You have received a warning for violating "
                "Emotalker community guidelines."
            ),
            "created_at": audit.created_at.isoformat(),
        }
        assert env.db.flush.call_count == 2
    else:
        env.db.add.assert_called_once()
        assert len(outbox_events) == 0
        env.db.flush.assert_called_once()

    env.db.refresh.assert_called_once_with(audit)

    assert_no_transaction_control(env)


def test_report_reviewer_information_updated(env):
    result = perform_action(env, "warning")

    assert env.report.reviewed_by == env.admin.id
    assert env.report.reviewed_at == result.created_at
    assert env.report.updated_at == result.created_at


def test_existing_admin_notes_are_preserved(env):
    original = env.report.admin_notes

    perform_action(env, "warning")

    assert env.report.admin_notes == original


def test_restriction_uses_consistent_timestamp(env):
    expiry = datetime.now(timezone.utc) + timedelta(days=1)

    result = perform_action(
        env,
        "temporary_suspension",
        expiry,
    )

    assert (
        env.revoke_tokens.call_args.kwargs["now"]
        == result.created_at
    )

    assert (
        env.terminate_calls.call_args.kwargs["now"]
        == result.created_at
    )

    assert env.user.updated_at == result.created_at


# ---------------------------------------------------------
# Transaction ownership and failure handling
# ---------------------------------------------------------


def test_token_revocation_failure_propagates(env):
    env.revoke_tokens.side_effect = RuntimeError(
        "Token revocation failed"
    )

    with pytest.raises(RuntimeError):
        perform_action(
            env,
            "permanent_deactivation",
        )

    env.terminate_calls.assert_not_called()
    env.db.add.assert_not_called()

    assert_no_transaction_control(env)


def test_call_termination_failure_propagates(env):
    env.terminate_calls.side_effect = RuntimeError(
        "Call termination failed"
    )

    with pytest.raises(RuntimeError):
        perform_action(
            env,
            "permanent_deactivation",
        )

    env.revoke_tokens.assert_called_once()
    env.db.add.assert_not_called()

    assert_no_transaction_control(env)


def test_audit_persistence_failure_propagates(env):
    env.db.flush.side_effect = RuntimeError(
        "Audit persistence failed"
    )

    with pytest.raises(RuntimeError):
        perform_action(env, "warning")

    env.db.refresh.assert_not_called()

    assert_no_transaction_control(env)
