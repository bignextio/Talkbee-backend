
"""Tests for administrator report updates and status transitions."""

from datetime import datetime, timezone
from itertools import product
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import LocalizedHTTPException
from app.models.user_report import ReportStatus
from app.schemas.admin_report import AdminReportUpdate
from app.services import admin_report_service


@pytest.fixture
def db():
    return MagicMock()


@pytest.fixture
def report():
    now = datetime.now(timezone.utc)

    return SimpleNamespace(
        id=uuid4(),
        reported_user_id=uuid4(),
        status="pending",
        admin_notes=None,
        reviewed_by=None,
        reviewed_at=None,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def reviewer_id():
    return uuid4()


@pytest.fixture
def detail_service(monkeypatch):
    mock = MagicMock()

    monkeypatch.setattr(
        admin_report_service,
        "get_admin_report_detail",
        mock,
    )

    return mock


@pytest.fixture
def update_report(
    db,
    report,
    reviewer_id,
    detail_service,
):
    db.execute.return_value.scalar_one_or_none.return_value = report

    def execute(payload):
        return admin_report_service.update_admin_report(
            db=db,
            report_id=report.id,
            reviewer_id=reviewer_id,
            payload=payload,
        )

    return execute


# ---------------------------------------------------------
# Status transition tests
# ---------------------------------------------------------


VALID_TRANSITIONS = {
    (ReportStatus.PENDING, ReportStatus.UNDER_REVIEW),
    (ReportStatus.UNDER_REVIEW, ReportStatus.RESOLVED),
    (ReportStatus.UNDER_REVIEW, ReportStatus.DISMISSED),
}


@pytest.mark.parametrize(
    "current_status,new_status",
    list(product(ReportStatus, repeat=2)),
)
def test_all_status_transitions(
    current_status,
    new_status,
):
    allowed = (
        current_status == new_status
        or (current_status, new_status)
        in VALID_TRANSITIONS
    )

    if allowed:
        admin_report_service.validate_report_status_transition(
            current_status,
            new_status,
        )
    else:
        with pytest.raises(LocalizedHTTPException) as exc:
            admin_report_service.validate_report_status_transition(
                current_status,
                new_status,
            )

        assert exc.value.status_code == 409
        assert (
            exc.value.message_key
            == "reports.invalid_status_transition"
        )


# ---------------------------------------------------------
# Successful report updates
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "current_status,new_status",
    [
        ("pending", "under_review"),
        ("under_review", "resolved"),
        ("under_review", "dismissed"),
    ],
)
def test_successful_status_update(
    db,
    report,
    reviewer_id,
    update_report,
    current_status,
    new_status,
):
    report.status = current_status

    update_report(
        AdminReportUpdate(status=new_status)
    )

    assert report.status == new_status
    assert report.reviewed_by == reviewer_id
    assert report.reviewed_at is not None
    assert report.updated_at == report.reviewed_at

    db.flush.assert_called_once()
    db.commit.assert_not_called()


def test_update_admin_notes_only(
    db,
    report,
    reviewer_id,
    update_report,
):
    update_report(
        AdminReportUpdate(
            admin_notes="Investigation started."
        )
    )

    assert report.status == "pending"
    assert report.admin_notes == "Investigation started."
    assert report.reviewed_by == reviewer_id
    assert report.reviewed_at is not None

    db.flush.assert_called_once()


def test_update_status_and_notes(
    db,
    report,
    update_report,
):
    update_report(
        AdminReportUpdate(
            status="under_review",
            admin_notes="Review started.",
        )
    )

    assert report.status == "under_review"
    assert report.admin_notes == "Review started."

    db.flush.assert_called_once()


def test_replace_existing_admin_notes(
    report,
    update_report,
):
    report.admin_notes = "Old notes"

    update_report(
        AdminReportUpdate(
            admin_notes="Updated notes"
        )
    )

    assert report.admin_notes == "Updated notes"


def test_omitted_notes_are_preserved(
    report,
    update_report,
):
    report.admin_notes = "Existing notes"

    update_report(
        AdminReportUpdate(
            status="under_review"
        )
    )

    assert report.admin_notes == "Existing notes"


@pytest.mark.parametrize(
    "notes",
    [None, "", "   "],
)
def test_clear_admin_notes(
    db,
    report,
    update_report,
    notes,
):
    report.admin_notes = "Existing notes"

    update_report(
        AdminReportUpdate(admin_notes=notes)
    )

    assert report.admin_notes is None

    db.flush.assert_called_once()


@pytest.mark.parametrize(
    "status",
    ["resolved", "dismissed"],
)
def test_update_notes_on_closed_report(
    report,
    update_report,
    status,
):
    report.status = status

    update_report(
        AdminReportUpdate(
            admin_notes="Additional review information"
        )
    )

    assert report.status == status
    assert (
        report.admin_notes
        == "Additional review information"
    )


# ---------------------------------------------------------
# No-change update tests
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    list(ReportStatus),
)
def test_same_status_preserves_metadata(
    db,
    report,
    update_report,
    status,
):
    report.status = status.value
    report.reviewed_by = uuid4()
    report.reviewed_at = datetime.now(timezone.utc)

    original_reviewer = report.reviewed_by
    original_reviewed_at = report.reviewed_at
    original_updated_at = report.updated_at

    update_report(
        AdminReportUpdate(status=status)
    )

    assert report.reviewed_by == original_reviewer
    assert report.reviewed_at == original_reviewed_at
    assert report.updated_at == original_updated_at

    db.flush.assert_not_called()


def test_same_notes_preserve_metadata(
    db,
    report,
    update_report,
):
    report.admin_notes = "Existing notes"
    original_updated_at = report.updated_at

    update_report(
        AdminReportUpdate(
            admin_notes="Existing notes"
        )
    )

    assert report.reviewed_by is None
    assert report.reviewed_at is None
    assert report.updated_at == original_updated_at

    db.flush.assert_not_called()


def test_clearing_already_empty_notes(
    db,
    report,
    update_report,
):
    update_report(
        AdminReportUpdate(admin_notes=None)
    )

    assert report.admin_notes is None
    assert report.reviewed_by is None

    db.flush.assert_not_called()


# ---------------------------------------------------------
# Error handling tests
# ---------------------------------------------------------


def test_report_not_found(
    db,
    update_report,
    detail_service,
):
    db.execute.return_value.scalar_one_or_none.return_value = None

    with pytest.raises(LocalizedHTTPException) as exc:
        update_report(
            AdminReportUpdate(
                status="under_review"
            )
        )

    assert exc.value.status_code == 404
    assert (
        exc.value.message_key
        == "reports.report_not_found"
    )

    db.flush.assert_not_called()
    detail_service.assert_not_called()


@pytest.mark.parametrize(
    "current_status,new_status",
    [
        ("pending", "resolved"),
        ("pending", "dismissed"),
        ("under_review", "pending"),
        ("resolved", "pending"),
        ("resolved", "under_review"),
        ("resolved", "dismissed"),
        ("dismissed", "pending"),
        ("dismissed", "under_review"),
        ("dismissed", "resolved"),
    ],
)
def test_invalid_transition_does_not_modify_report(
    db,
    report,
    update_report,
    detail_service,
    current_status,
    new_status,
):
    report.status = current_status
    report.admin_notes = "Original notes"

    original_updated_at = report.updated_at

    with pytest.raises(LocalizedHTTPException) as exc:
        update_report(
            AdminReportUpdate(
                status=new_status,
                admin_notes="New notes",
            )
        )

    assert exc.value.status_code == 409
    assert report.status == current_status
    assert report.admin_notes == "Original notes"
    assert report.reviewed_by is None
    assert report.reviewed_at is None
    assert report.updated_at == original_updated_at

    db.flush.assert_not_called()
    detail_service.assert_not_called()


def test_database_query_failure(
    db,
    update_report,
    detail_service,
):
    db.execute.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    with pytest.raises(SQLAlchemyError):
        update_report(
            AdminReportUpdate(
                status="under_review"
            )
        )

    db.flush.assert_not_called()
    db.commit.assert_not_called()
    detail_service.assert_not_called()


def test_database_flush_failure(
    db,
    update_report,
    detail_service,
):
    db.flush.side_effect = SQLAlchemyError(
        "Database update failed"
    )

    with pytest.raises(SQLAlchemyError):
        update_report(
            AdminReportUpdate(
                status="under_review"
            )
        )

    db.commit.assert_not_called()
    detail_service.assert_not_called()


def test_detail_retrieval_failure(
    db,
    update_report,
    detail_service,
):
    detail_service.side_effect = SQLAlchemyError(
        "Unable to retrieve updated report"
    )

    with pytest.raises(SQLAlchemyError):
        update_report(
            AdminReportUpdate(
                status="under_review"
            )
        )

    db.flush.assert_called_once()
    db.commit.assert_not_called()


# ---------------------------------------------------------
# Row locking and transaction tests
# ---------------------------------------------------------


def test_update_query_locks_target_report(
    db,
    report,
    update_report,
):
    update_report(
        AdminReportUpdate(
            status="under_review"
        )
    )

    query = db.execute.call_args.args[0]

    compiled = query.compile(
        dialect=postgresql.dialect()
    )

    sql = str(compiled)

    assert "FOR UPDATE" in sql
    assert "WHERE user_reports.id =" in sql
    assert report.id in compiled.params.values()

    assert (
        query.get_execution_options().get(
            "populate_existing"
        )
        is True
    )


def test_update_returns_report_detail(
    db,
    report,
    update_report,
    detail_service,
):
    result = update_report(
        AdminReportUpdate(
            status="under_review"
        )
    )

    detail_service.assert_called_once_with(
        db=db,
        report_id=report.id,
    )

    assert result is detail_service.return_value


def test_service_does_not_manage_transaction(
    db,
    update_report,
):
    update_report(
        AdminReportUpdate(
            status="under_review"
        )
    )

    db.flush.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
    db.close.assert_not_called()


def test_review_timestamp_is_timezone_aware(
    report,
    update_report,
):
    before = datetime.now(timezone.utc)

    update_report(
        AdminReportUpdate(
            status="under_review"
        )
    )

    after = datetime.now(timezone.utc)

    assert report.reviewed_at.tzinfo is not None
    assert before <= report.reviewed_at <= after
    assert report.updated_at == report.reviewed_at


# ---------------------------------------------------------
# Administrator review audit tests
# ---------------------------------------------------------


def test_status_update_creates_audit_record(
    db,
    report,
    reviewer_id,
    update_report,
):
    update_report(
        AdminReportUpdate(status="under_review")
    )

    db.add.assert_called_once()

    audit = db.add.call_args.args[0]

    assert audit.action == "review_update"
    assert audit.report_id == report.id
    assert audit.admin_id == reviewer_id
    assert audit.reported_user_id == report.reported_user_id
    assert audit.previous_status == "pending"
    assert audit.new_status == "under_review"
    assert audit.created_at == report.reviewed_at

    db.commit.assert_not_called()


def test_notes_update_creates_audit_record(
    db,
    report,
    update_report,
):
    report.admin_notes = "Original notes"

    update_report(
        AdminReportUpdate(admin_notes="Updated notes")
    )

    audit = db.add.call_args.args[0]

    assert audit.previous_admin_notes == "Original notes"
    assert audit.new_admin_notes == "Updated notes"
    assert audit.previous_status == "pending"
    assert audit.new_status == "pending"


def test_status_and_notes_create_one_audit_record(
    db,
    report,
    update_report,
):
    update_report(
        AdminReportUpdate(
            status="under_review",
            admin_notes="Review started",
        )
    )

    db.add.assert_called_once()

    audit = db.add.call_args.args[0]

    assert audit.previous_status == "pending"
    assert audit.new_status == "under_review"
    assert audit.previous_admin_notes is None
    assert audit.new_admin_notes == "Review started"


def test_cleared_notes_preserved_in_audit(
    db,
    report,
    update_report,
):
    report.admin_notes = "Previous investigation notes"

    update_report(
        AdminReportUpdate(admin_notes=None)
    )

    audit = db.add.call_args.args[0]

    assert audit.previous_admin_notes == (
        "Previous investigation notes"
    )
    assert audit.new_admin_notes is None


def test_review_audit_does_not_record_account_restrictions(
    db,
    update_report,
):
    update_report(
        AdminReportUpdate(status="under_review")
    )

    audit = db.add.call_args.args[0]

    assert audit.previous_is_active is None
    assert audit.new_is_active is None
    assert audit.previous_suspended_until is None
    assert audit.new_suspended_until is None


@pytest.mark.parametrize(
    "status",
    ["resolved", "dismissed"],
)
def test_terminal_status_update_is_audited(
    db,
    report,
    update_report,
    status,
):
    report.status = "under_review"

    update_report(
        AdminReportUpdate(status=status)
    )

    audit = db.add.call_args.args[0]

    assert audit.action == "review_update"
    assert audit.previous_status == "under_review"
    assert audit.new_status == status


def test_unchanged_status_does_not_create_audit(
    db,
    update_report,
):
    update_report(
        AdminReportUpdate(status="pending")
    )

    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_unchanged_notes_do_not_create_audit(
    db,
    report,
    update_report,
):
    report.admin_notes = "Existing notes"

    update_report(
        AdminReportUpdate(admin_notes="Existing notes")
    )

    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_invalid_transition_does_not_create_audit(
    db,
    update_report,
):
    with pytest.raises(LocalizedHTTPException):
        update_report(
            AdminReportUpdate(status="resolved")
        )

    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_audit_insert_failure_propagates(
    db,
    update_report,
):
    db.add.side_effect = SQLAlchemyError(
        "Audit insert failed"
    )

    with pytest.raises(SQLAlchemyError):
        update_report(
            AdminReportUpdate(status="under_review")
        )

    db.commit.assert_not_called()
