"""PostgreSQL integration tests for BIGNEXT-35."""

import hashlib
import os
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.localization import translate
from app.models.call import Call
from app.models.outbox_event import OutboxEvent
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_report import UserReport
from app.schemas.user_report import ReportCreate
from app.services.report_service import create_report, get_my_reports
from app.services.warning_service import get_my_warnings
from app.workers import outbox_worker


# --------------------------------------------------
# PostgreSQL test fixture
# --------------------------------------------------


@pytest.fixture
def db():
    database_url = os.getenv("CALLS_TEST_DATABASE_URL")

    if not database_url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")

    url = make_url(database_url)

    allowed_test_databases = {
        "talkbee_reporting_test",
        "talkbee_bignext35_regression_test",
    }

    if (
        url.get_backend_name() != "postgresql"
        or url.database not in allowed_test_databases
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.query
    ):
        pytest.fail(
            "CALLS_TEST_DATABASE_URL must point to an approved "
            "local reporting test database."
        )

    engine = create_engine(url)

    try:
        with engine.connect() as connection:
            database_name = connection.execute(
                text("SELECT current_database()")
            ).scalar()

            if (
                database_name not in allowed_test_databases
                or database_name != url.database
            ):
                pytest.fail(
                    "Integration tests must use the configured "
                    "approved local test database."
                )

            connection.rollback()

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

    finally:
        engine.dispose()


# --------------------------------------------------
# Database connection
# --------------------------------------------------


def test_database_connection(db):
    result = db.execute(text("SELECT 1")).scalar()

    assert result == 1


# --------------------------------------------------
# Report persistence
# --------------------------------------------------


def test_report_persistence(db):
    reporter = User(
        email=f"reporter-{uuid4().hex}@example.com",
        name="Test Reporter",
        role="user",
        is_active=True,
    )

    reported = User(
        email=f"reported-{uuid4().hex}@example.com",
        name="Test Reported User",
        role="user",
        is_active=True,
    )

    db.add_all([reporter, reported])
    db.flush()

    payload = ReportCreate(
        reported_user_id=reported.id,
        reason="harassment",
        description="PostgreSQL integration test",
    )

    report = create_report(
        db,
        reporter.id,
        payload,
    )

    report_id = report.id

    db.commit()
    db.expire_all()

    saved = db.get(UserReport, report_id)

    assert saved is not None
    assert saved.reporter_id == reporter.id
    assert saved.reported_user_id == reported.id
    assert saved.reason == "harassment"
    assert saved.description == "PostgreSQL integration test"
    assert saved.status == "pending"
    assert saved.call_id is None
    assert saved.admin_notes is None
    assert saved.reviewed_by is None
    assert saved.reviewed_at is None
    assert saved.created_at is not None
    assert saved.updated_at is not None


# --------------------------------------------------
# Administrator moderation imports
# --------------------------------------------------

from app.core.exceptions import LocalizedHTTPException
from app.models.report_moderation_action import (
    ReportModerationAction,
)
from app.schemas.admin_report import AdminReportUpdate
from app.schemas.report_moderation import (
    ReportModerationRequest,
)
from app.services.admin_report_service import (
    update_admin_report,
)
from app.services.report_moderation_service import (
    moderate_report,
)


# --------------------------------------------------
# Shared integration test helpers
# --------------------------------------------------


def make_user(db, role="user"):
    user = User(
        email=f"report-test-{uuid4().hex}@example.com",
        name="Reporting Integration Test User",
        role=role,
        is_active=True,
    )

    db.add(user)
    db.flush()

    return user


@pytest.fixture
def parties(db):
    reporter = make_user(db)
    reported = make_user(db)
    admin = make_user(db, role="admin")

    return reporter, reported, admin


def make_report(db, reporter, reported):
    return create_report(
        db,
        reporter.id,
        ReportCreate(
            reported_user_id=reported.id,
            reason="harassment",
            description="Integration test report",
        ),
    )


def review_report(db, report, admin):
    return update_admin_report(
        db,
        report.id,
        admin.id,
        AdminReportUpdate(
            status="under_review",
            admin_notes="Investigation started",
        ),
    )


def apply_action(
    db,
    report,
    admin,
    action,
    **kwargs,
):
    return moderate_report(
        db,
        report.id,
        admin.id,
        ReportModerationRequest(
            action=action,
            reason="Confirmed policy violation",
            **kwargs,
        ),
    )


# --------------------------------------------------
# Administrator review persistence
# --------------------------------------------------


def test_admin_review_persistence(db, parties):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)

    report_id = report.id

    review_report(db, report, admin)

    db.commit()
    db.expire_all()

    saved = db.get(UserReport, report_id)

    assert saved.status == "under_review"
    assert saved.admin_notes == "Investigation started"
    assert saved.reviewed_by == admin.id
    assert saved.reviewed_at is not None

    audit = db.execute(
        select(ReportModerationAction).where(
            ReportModerationAction.report_id == report_id,
            ReportModerationAction.action == "review_update",
        )
    ).scalar_one()

    assert audit.admin_id == admin.id
    assert audit.reported_user_id == reported.id
    assert audit.previous_status == "pending"
    assert audit.new_status == "under_review"
    assert audit.previous_admin_notes is None
    assert audit.new_admin_notes == "Investigation started"


def test_regular_user_cannot_moderate(db, parties):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)

    review_report(db, report, admin)

    with pytest.raises(LocalizedHTTPException) as exc:
        apply_action(
            db,
            report,
            reporter,
            "warning",
        )

    assert exc.value.status_code == 403


def test_pending_report_cannot_be_moderated(db, parties):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)

    with pytest.raises(LocalizedHTTPException) as exc:
        apply_action(
            db,
            report,
            admin,
            "warning",
        )

    assert exc.value.status_code == 409


# --------------------------------------------------
# Nonrestrictive moderation actions
# --------------------------------------------------


@pytest.mark.parametrize(
    "action,expected_status",
    [
        ("dismiss", "dismissed"),
        ("warning", "resolved"),
        ("close", "resolved"),
    ],
)
def test_nonrestrictive_moderation(
    db,
    parties,
    action,
    expected_status,
):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)

    review_report(db, report, admin)

    result = apply_action(
        db,
        report,
        admin,
        action,
    )

    report_id = report.id
    audit_id = result.id

    db.commit()
    db.expire_all()

    saved_report = db.get(UserReport, report_id)

    audit = db.get(
        ReportModerationAction,
        audit_id,
    )

    assert saved_report.status == expected_status
    assert audit.action == action
    assert audit.previous_status == "under_review"
    assert audit.new_status == expected_status
    assert audit.previous_is_active is True
    assert audit.new_is_active is True

    assert reported.is_active is True
    assert reported.suspended_until is None



# --------------------------------------------------
# Account suspension and permanent deactivation
# --------------------------------------------------

from app.core.account_status import is_account_suspended
from app.models.host import Host


def test_temporary_suspension_persistence(db, parties):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    expiry = datetime.now(timezone.utc) + timedelta(days=1)

    result = apply_action(
        db,
        report,
        admin,
        "temporary_suspension",
        suspended_until=expiry,
    )

    reported_id = reported.id
    report_id = report.id
    audit_id = result.id

    db.commit()
    db.expire_all()

    saved = db.get(User, reported_id)
    saved_report = db.get(UserReport, report_id)
    audit = db.get(ReportModerationAction, audit_id)

    assert saved.is_active is True
    assert saved.suspended_until == expiry
    assert is_account_suspended(saved) is True

    assert saved_report.status == "resolved"

    assert audit.action == "temporary_suspension"
    assert audit.previous_is_active is True
    assert audit.new_is_active is True
    assert audit.previous_suspended_until is None
    assert audit.new_suspended_until == expiry


def test_expired_suspension(db, parties):
    reporter, reported, admin = parties

    reported.suspended_until = (
        datetime.now(timezone.utc) - timedelta(days=1)
    )

    reported_id = reported.id

    db.commit()
    db.expire_all()

    saved = db.get(User, reported_id)

    assert saved.is_active is True
    assert saved.suspended_until is not None
    assert is_account_suspended(saved) is False


def test_permanent_deactivation(db, parties):
    reporter, reported, admin = parties

    reported.suspended_until = (
        datetime.now(timezone.utc) + timedelta(days=1)
    )

    db.flush()

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    result = apply_action(
        db,
        report,
        admin,
        "permanent_deactivation",
    )

    reported_id = reported.id
    report_id = report.id
    audit_id = result.id

    db.commit()
    db.expire_all()

    saved = db.get(User, reported_id)
    saved_report = db.get(UserReport, report_id)
    audit = db.get(ReportModerationAction, audit_id)

    assert saved.is_active is False
    assert saved.suspended_until is None

    assert saved_report.status == "resolved"

    assert audit.action == "permanent_deactivation"
    assert audit.previous_is_active is True
    assert audit.new_is_active is False
    assert audit.previous_suspended_until is not None
    assert audit.new_suspended_until is None


def test_permanent_deactivation_disables_host(db, parties):
    reporter, reported, admin = parties

    host = Host(
        user_id=reported.id,
        is_active=True,
    )

    db.add(host)
    db.flush()

    host_id = host.id
    reported_id = reported.id

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    apply_action(
        db,
        report,
        admin,
        "permanent_deactivation",
    )

    db.commit()
    db.expire_all()

    saved_user = db.get(User, reported_id)
    saved_host = db.get(Host, host_id)

    assert saved_user.is_active is False
    assert saved_host.is_active is False


def test_moderation_rollback(db, parties):
    reporter, reported, admin = parties

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    report_id = report.id
    reported_id = reported.id

    db.commit()

    result = apply_action(
        db,
        report,
        admin,
        "permanent_deactivation",
    )

    audit_id = result.id

    assert db.get(User, reported_id).is_active is False

    assert db.get(
        ReportModerationAction,
        audit_id,
    ) is not None

    db.rollback()
    db.expire_all()

    saved_user = db.get(User, reported_id)
    saved_report = db.get(UserReport, report_id)

    assert saved_user.is_active is True
    assert saved_user.suspended_until is None

    assert saved_report.status == "under_review"

    assert db.get(
        ReportModerationAction,
        audit_id,
    ) is None



# --------------------------------------------------
# Refresh token revocation integration tests
# --------------------------------------------------

def make_refresh_token(db, user):
    token = RefreshToken(
        id=uuid4(),
        user_id=user.id,
        token_hash=hashlib.sha256(
            uuid4().hex.encode()
        ).hexdigest(),
        expires_at=(
            datetime.now(timezone.utc)
            + timedelta(days=7)
        ),
    )

    db.add(token)
    db.flush()

    return token


@pytest.mark.parametrize(
    "action",
    [
        "temporary_suspension",
        "permanent_deactivation",
    ],
)
def test_restrictive_action_revokes_refresh_tokens(
    db,
    parties,
    action,
):
    reporter, reported, admin = parties

    first = make_refresh_token(db, reported)
    second = make_refresh_token(db, reported)
    unrelated = make_refresh_token(db, reporter)

    first_id = first.id
    second_id = second.id
    unrelated_id = unrelated.id

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    kwargs = {}

    if action == "temporary_suspension":
        kwargs["suspended_until"] = (
            datetime.now(timezone.utc)
            + timedelta(days=1)
        )

    apply_action(
        db,
        report,
        admin,
        action,
        **kwargs,
    )

    db.commit()
    db.expire_all()

    assert db.get(
        RefreshToken,
        first_id,
    ).revoked_at is not None

    assert db.get(
        RefreshToken,
        second_id,
    ).revoked_at is not None

    assert db.get(
        RefreshToken,
        unrelated_id,
    ).revoked_at is None


@pytest.mark.parametrize(
    "action",
    [
        "dismiss",
        "warning",
        "close",
    ],
)
def test_nonrestrictive_action_preserves_tokens(
    db,
    parties,
    action,
):
    reporter, reported, admin = parties

    token = make_refresh_token(db, reported)

    token_id = token.id

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    apply_action(
        db,
        report,
        admin,
        action,
    )

    db.commit()
    db.expire_all()

    saved = db.get(
        RefreshToken,
        token_id,
    )

    assert saved is not None
    assert saved.revoked_at is None


def test_token_revocation_rollback(db, parties):
    reporter, reported, admin = parties

    token = make_refresh_token(db, reported)

    token_id = token.id
    reported_id = reported.id

    report = make_report(db, reporter, reported)
    review_report(db, report, admin)

    report_id = report.id

    db.commit()

    result = apply_action(
        db,
        report,
        admin,
        "permanent_deactivation",
    )

    audit_id = result.id

    db.expire_all()

    assert db.get(
        RefreshToken,
        token_id,
    ).revoked_at is not None

    assert db.get(
        User,
        reported_id,
    ).is_active is False

    db.rollback()
    db.expire_all()

    assert db.get(
        RefreshToken,
        token_id,
    ).revoked_at is None

    assert db.get(
        User,
        reported_id,
    ).is_active is True

    assert db.get(
        UserReport,
        report_id,
    ).status == "under_review"

    assert db.get(
        ReportModerationAction,
        audit_id,
    ) is None



@pytest.mark.parametrize(
    "field,value,constraint",
    [
        ("reason", "invalid", "ck_user_reports_valid_reason"),
        ("status", "invalid", "ck_user_reports_valid_status"),
        ("reported_user_id", "self", "ck_user_reports_no_self_report"),
        ("reporter_id", "missing", "fk_user_reports_reporter_id_users"),
        ("reported_user_id", "missing", "fk_user_reports_reported_user_id_users"),
        ("call_id", "missing", "fk_user_reports_call_id_calls"),
    ],
)
def test_report_database_constraints(db, parties, field, value, constraint):
    reporter, reported, _ = parties
    values = {
        "reporter_id": reporter.id,
        "reported_user_id": reported.id,
        "reason": "harassment",
        "status": "pending",
    }
    values[field] = {"self": reporter.id, "missing": uuid4()}.get(value, value)
    with pytest.raises(IntegrityError) as exc, db.begin_nested():
        db.execute(insert(UserReport.__table__).values(**values))
    assert exc.value.orig.diag.constraint_name == constraint


@pytest.mark.parametrize(
    "field,value,constraint",
    [
        ("action", "invalid", "ck_report_moderation_valid_action"),
        ("previous_status", "invalid", "ck_report_moderation_previous_status"),
        ("new_status", "pending", "ck_report_moderation_new_status"),
        ("reason", "   ", "ck_report_moderation_reason_required"),
        ("new_is_active", None, "ck_report_moderation_account_state"),
        ("report_id", "missing", "fk_report_moderation_report"),
        ("admin_id", "missing", "fk_report_moderation_admin"),
        ("reported_user_id", "missing", "fk_report_moderation_reported_user"),
    ],
)
def test_moderation_database_constraints(db, parties, field, value, constraint):
    reporter, reported, admin = parties
    report = make_report(db, reporter, reported)
    values = {
        "report_id": report.id,
        "admin_id": admin.id,
        "reported_user_id": reported.id,
        "action": "warning",
        "reason": "Confirmed policy violation",
        "previous_status": "under_review",
        "new_status": "resolved",
        "previous_is_active": True,
        "new_is_active": True,
    }
    values[field] = uuid4() if value == "missing" else value
    with pytest.raises(IntegrityError) as exc, db.begin_nested():
        db.execute(insert(ReportModerationAction.__table__).values(**values))
    assert exc.value.orig.diag.constraint_name == constraint


def test_user_role_database_constraint(db):
    with pytest.raises(IntegrityError) as exc, db.begin_nested():
        make_user(db, role="invalid")
    assert exc.value.orig.diag.constraint_name == "ck_users_valid_role"


def make_call(db, caller, host_user, status):
    host = db.scalar(select(Host).where(Host.user_id == host_user.id))
    if host is None:
        host = Host(user_id=host_user.id)
        db.add(host)
        db.flush()
    call = Call(
        caller_id=caller.id,
        host_id=host.id,
        room_name=f"reporting-{uuid4().hex}",
        call_type="audio",
        status=status,
        coins_per_minute=10,
    )
    db.add(call)
    db.flush()
    return call


def get_call_cleanup(db, call_id):
    return db.scalars(
        select(OutboxEvent).where(
            OutboxEvent.event_type == "call_cleanup",
            OutboxEvent.aggregate_id == call_id,
        )
    ).one_or_none()


@pytest.mark.parametrize("status", ["initiated", "ringing", "accepted"])
@pytest.mark.parametrize("reported_is_host", [False, True])
def test_restrictive_moderation_requests_call_cleanup(db, parties, status, reported_is_host):
    reporter, reported, admin = parties
    caller, host_user = (reporter, reported) if reported_is_host else (reported, reporter)
    call_id = make_call(db, caller, host_user, status).id
    report = make_report(db, reporter, reported)
    review_report(db, report, admin)
    if reported_is_host:
        apply_action(db, report, admin, "permanent_deactivation")
    else:
        apply_action(
            db, report, admin, "temporary_suspension",
            suspended_until=datetime.now(timezone.utc) + timedelta(days=1),
        )
    db.commit()

    call = db.get(Call, call_id)
    assert call.termination_requested_at is not None
    assert call.termination_reason == "system_terminated"
    assert call.termination_completed_at is None
    if status == "accepted":
        assert call.status == "accepted"
        assert call.ended_at is None
    else:
        assert call.status == "failed"
        assert call.failure_reason == "system_terminated"
        assert call.ended_at == call.termination_requested_at
        assert call.duration_seconds == 0
    assert call.coins_charged == 0
    cleanup = get_call_cleanup(db, call_id)
    assert cleanup is not None
    assert cleanup.payload == {"call_id": str(call_id)}
    assert cleanup.published_at is None


def test_restrictive_moderation_preserves_unrelated_and_terminal_calls(db, parties):
    reporter, reported, admin = parties
    unrelated_id = make_call(db, reporter, make_user(db), "accepted").id
    terminal_id = make_call(db, reported, reporter, "ended").id
    report = make_report(db, reporter, reported)
    review_report(db, report, admin)
    apply_action(db, report, admin, "permanent_deactivation")
    db.commit()

    for call_id, status in [(unrelated_id, "accepted"), (terminal_id, "ended")]:
        call = db.get(Call, call_id)
        assert call.status == status
        assert call.termination_requested_at is None
        assert call.termination_reason is None
        assert get_call_cleanup(db, call_id) is None


def test_restrictive_moderation_rolls_back_call_and_cleanup(db, parties):
    reporter, reported, admin = parties
    call_id = make_call(db, reporter, reported, "ringing").id
    report = make_report(db, reporter, reported)
    review_report(db, report, admin)
    db.commit()
    apply_action(db, report, admin, "permanent_deactivation")

    assert db.get(Call, call_id).status == "failed"
    assert get_call_cleanup(db, call_id) is not None
    db.rollback()

    saved = db.get(Call, call_id)
    assert saved.status == "ringing"
    assert saved.termination_requested_at is None
    assert saved.termination_reason is None
    assert saved.ended_at is None
    assert saved.failure_reason is None
    assert get_call_cleanup(db, call_id) is None


def test_report_history_paginates_only_owned_reports(db, parties):
    reporter, reported, admin = parties
    older = make_report(db, reporter, reported)
    newer = make_report(db, reporter, reported)
    now = datetime.now(timezone.utc)
    older.created_at = now - timedelta(seconds=1)
    newer.created_at = now
    expected_ids = [newer.id, older.id]
    make_report(db, admin, reported)
    review_report(db, newer, admin)
    db.commit()

    for page, report_id in enumerate(expected_ids, start=1):
        items, pagination = get_my_reports(db, reporter.id, page=page, limit=1)
        assert [item.id for item in items] == [report_id]
        assert pagination.total_count == pagination.total_pages == 2
        assert "admin_notes" not in items[0].model_dump()
        assert "reviewed_by" not in items[0].model_dump()
    items, pagination = get_my_reports(db, reporter.id, page=3, limit=1)
    assert items == []
    assert pagination.total_count == 2


@pytest.mark.parametrize("host_reports", [False, True])
def test_call_participant_can_report_the_other_account(db, parties, host_reports):
    caller, host_user, outsider = parties
    call_id = make_call(db, caller, host_user, "ended").id
    reporter, reported = (host_user, caller) if host_reports else (caller, host_user)
    payload = ReportCreate(reported_user_id=reported.id, call_id=call_id, reason="spam")
    report_id = create_report(db, reporter.id, payload).id
    db.commit()

    saved = db.get(UserReport, report_id)
    assert (saved.reporter_id, saved.reported_user_id, saved.call_id) == (
        reporter.id, reported.id, call_id,
    )
    with pytest.raises(LocalizedHTTPException) as exc:
        create_report(db, outsider.id, payload)
    assert exc.value.status_code == 404


def issue_test_warning(db, reporter, reported, admin):
    report = make_report(db, reporter, reported)

    review_report(db, report, admin)

    warning = apply_action(
        db,
        report,
        admin,
        "warning",
    )

    return report, warning


def get_warning_outbox_event(db, warning_id):
    return db.execute(
        select(OutboxEvent).where(
            OutboxEvent.event_type == "moderation.warning",
            OutboxEvent.aggregate_id == warning_id,
        )
    ).scalar_one_or_none()


# --------------------------------------------------
# Warning persistence
# --------------------------------------------------


def test_warning_audit_persistence(db, parties):
    reporter, reported, admin = parties

    report, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id
    report_id = report.id
    reported_id = reported.id
    admin_id = admin.id

    db.commit()
    db.expire_all()

    saved = db.get(
        ReportModerationAction,
        warning_id,
    )

    assert saved is not None
    assert saved.action == "warning"
    assert saved.report_id == report_id
    assert saved.reported_user_id == reported_id
    assert saved.admin_id == admin_id
    assert saved.previous_status == "under_review"
    assert saved.new_status == "resolved"

    assert reported.is_active is True
    assert reported.suspended_until is None

    saved_report = db.get(UserReport, report_id)

    assert saved_report.status == "resolved"


# --------------------------------------------------
# Warning outbox persistence
# --------------------------------------------------


def test_warning_outbox_persistence(db, parties):
    reporter, reported, admin = parties

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id
    reported_id = reported.id

    db.commit()
    db.expire_all()

    event = get_warning_outbox_event(
        db,
        warning_id,
    )

    assert event is not None
    assert event.event_type == "moderation.warning"
    assert event.aggregate_id == warning_id

    assert event.attempts == 0
    assert event.published_at is None
    assert event.last_error is None
    assert event.available_at is not None

    assert event.payload["target_type"] == "user"

    assert event.payload["target_id"] == str(
        reported_id
    )

    assert event.payload["warning_id"] == str(
        warning_id
    )

    assert event.payload["message"] == translate(
        "notification.moderation_warning",
        "en",
    )

    assert event.payload["created_at"] is not None


def test_warning_outbox_excludes_private_information(
    db,
    parties,
):
    reporter, reported, admin = parties

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    event = get_warning_outbox_event(
        db,
        warning.id,
    )

    assert event is not None

    assert set(event.payload.keys()) == {
        "target_type",
        "target_id",
        "warning_id",
        "message",
        "created_at",
    }

    assert str(reporter.id) not in str(event.payload)
    assert str(admin.id) not in str(event.payload)

    assert "Confirmed policy violation" not in str(
        event.payload
    )

    assert "Investigation started" not in str(
        event.payload
    )


# --------------------------------------------------
# Atomic transaction and rollback
# --------------------------------------------------


def test_warning_and_outbox_rollback(db, parties):
    reporter, reported, admin = parties

    report = make_report(
        db, reporter, reported
    )

    review_report(db, report, admin)

    report_id = report.id
    reported_id = reported.id

    # Preserve the initial report and review inside
    # the fixture's outer test transaction.
    db.commit()

    warning = apply_action(
        db,
        report,
        admin,
        "warning",
    )

    warning_id = warning.id

    assert db.get(
        ReportModerationAction,
        warning_id,
    ) is not None

    assert get_warning_outbox_event(
        db,
        warning_id,
    ) is not None

    # Roll back both the warning and its notification.
    db.rollback()
    db.expire_all()

    assert db.get(
        ReportModerationAction,
        warning_id,
    ) is None

    assert get_warning_outbox_event(
        db,
        warning_id,
    ) is None

    saved_report = db.get(
        UserReport,
        report_id,
    )

    assert saved_report.status == "under_review"

    warnings, total = get_my_warnings(
        db,
        reported_id,
    )

    assert warnings == []
    assert total == 0


# --------------------------------------------------
# Warning retrieval and account isolation
# --------------------------------------------------


def test_warning_retrieval_from_postgres(db, parties):
    reporter, reported, admin = parties

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id
    reported_id = reported.id

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported_id,
    )

    assert total == 1
    assert len(warnings) == 1
    assert warnings[0].id == warning_id

    assert warnings[0].message == translate(
        "notification.moderation_warning",
        "en",
    )


def test_warning_account_isolation(db, parties):
    reporter, reported, admin = parties

    unrelated = make_user(db)

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert total == 1
    assert warnings[0].id == warning_id

    for account in (
        reporter,
        admin,
        unrelated,
    ):
        warnings, total = get_my_warnings(
            db,
            account.id,
        )

        assert warnings == []
        assert total == 0


# --------------------------------------------------
# Moderation action filtering
# --------------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        "dismiss",
        "close",
        "temporary_suspension",
        "permanent_deactivation",
    ],
)
def test_nonwarning_actions_excluded_from_warnings(
    db,
    parties,
    action,
):
    reporter, reported, admin = parties

    report = make_report(
        db, reporter, reported
    )

    review_report(db, report, admin)

    kwargs = {}

    if action == "temporary_suspension":
        kwargs["suspended_until"] = (
            datetime.now(timezone.utc)
            + timedelta(days=1)
        )

    result = apply_action(
        db,
        report,
        admin,
        action,
        **kwargs,
    )

    action_id = result.id

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert warnings == []
    assert total == 0

    assert get_warning_outbox_event(
        db,
        action_id,
    ) is None


def test_warning_retrieval_excludes_review_updates(
    db,
    parties,
):
    reporter, reported, admin = parties

    report = make_report(
        db, reporter, reported
    )

    review_report(db, report, admin)

    db.commit()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert warnings == []
    assert total == 0


# --------------------------------------------------
# Multiple warnings and sorting
# --------------------------------------------------


def test_multiple_warnings_for_same_account(
    db,
    parties,
):
    reporter, reported, admin = parties

    issued_ids = set()

    for _ in range(3):
        _, warning = issue_test_warning(
            db, reporter, reported, admin
        )

        issued_ids.add(warning.id)

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert total == 3
    assert len(warnings) == 3

    assert {
        warning.id
        for warning in warnings
    } == issued_ids

    for warning_id in issued_ids:
        assert get_warning_outbox_event(
            db,
            warning_id,
        ) is not None


def test_postgres_warning_sorting(db, parties):
    reporter, reported, admin = parties

    now = datetime.now(timezone.utc)

    expected_ids = []

    for index in range(3):
        _, warning = issue_test_warning(
            db, reporter, reported, admin
        )

        saved = db.get(
            ReportModerationAction,
            warning.id,
        )

        saved.created_at = (
            now + timedelta(seconds=index)
        )

        expected_ids.append(warning.id)

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert total == 3

    assert [
        warning.id
        for warning in warnings
    ] == list(reversed(expected_ids))


# --------------------------------------------------
# Actual PostgreSQL pagination
# --------------------------------------------------


def test_postgres_warning_pagination(db, parties):
    reporter, reported, admin = parties

    issued_ids = set()

    for _ in range(5):
        _, warning = issue_test_warning(
            db, reporter, reported, admin
        )

        issued_ids.add(warning.id)

    db.commit()
    db.expire_all()

    first, total_first = get_my_warnings(
        db,
        reported.id,
        page=1,
        limit=2,
    )

    second, total_second = get_my_warnings(
        db,
        reported.id,
        page=2,
        limit=2,
    )

    third, total_third = get_my_warnings(
        db,
        reported.id,
        page=3,
        limit=2,
    )

    fourth, total_fourth = get_my_warnings(
        db,
        reported.id,
        page=4,
        limit=2,
    )

    assert total_first == 5
    assert total_second == 5
    assert total_third == 5
    assert total_fourth == 5

    assert len(first) == 2
    assert len(second) == 2
    assert len(third) == 1
    assert fourth == []

    retrieved_ids = [
        warning.id
        for warning in first + second + third
    ]

    assert len(retrieved_ids) == 5
    assert len(set(retrieved_ids)) == 5
    assert set(retrieved_ids) == issued_ids


# --------------------------------------------------
# Localization using PostgreSQL records
# --------------------------------------------------


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "hi", "kn", "ta", "te"],
)
def test_postgres_warning_localization(
    db,
    parties,
    language,
    monkeypatch,
):
    reporter, reported, admin = parties
    reported.preferred_language = language

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
        language=language,
    )

    assert total == 1
    assert warnings[0].id == warning_id

    assert warnings[0].message == translate(
        "notification.moderation_warning",
        language,
    )

    assert (
        warnings[0].message
        != "notification.moderation_warning"
    )

    if language != "en":
        assert warnings[0].message != translate(
            "notification.moderation_warning",
            "en",
        )

    event = get_warning_outbox_event(db, warning_id)
    assert event is not None
    monkeypatch.setattr(outbox_worker, "SessionLocal", lambda: nullcontext(db))
    localized = outbox_worker._localize_event_payload(event.event_type, event.payload)
    assert localized == {**event.payload, "message": warnings[0].message}


# --------------------------------------------------
# Public response privacy
# --------------------------------------------------


def test_postgres_warning_response_privacy(
    db,
    parties,
):
    reporter, reported, admin = parties

    _, warning = issue_test_warning(
        db, reporter, reported, admin
    )

    warning_id = warning.id

    db.commit()
    db.expire_all()

    warnings, total = get_my_warnings(
        db,
        reported.id,
    )

    assert total == 1

    response = warnings[0].model_dump()

    assert set(response.keys()) == {
        "id",
        "message",
        "created_at",
    }

    assert response["id"] == warning_id

    assert str(reporter.id) not in str(response)
    assert str(admin.id) not in str(response)

    assert "Confirmed policy violation" not in str(
        response
    )

    assert "Investigation started" not in str(
        response
    )
