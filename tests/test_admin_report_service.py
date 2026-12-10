
"""Tests for administrator report retrieval services."""

from datetime import datetime, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError

from app.core.exceptions import LocalizedHTTPException
from app.models.user_report import ReportReason, ReportStatus
from app.schemas.admin_report import AdminReportFilters
from app.services.admin_report_service import (
    _build_report_filters,
    _build_report_query,
    get_admin_reports,
    get_admin_report_detail,
)


@pytest.fixture
def db():
    """Mock database session."""

    return MagicMock()


@pytest.fixture
def report_row():
    """Example database report result."""

    now = datetime.now(timezone.utc)

    return {
        "id": uuid4(),
        "reporter_id": uuid4(),
        "reporter_name": "Reporter",
        "reporter_profile_picture": None,
        "reporter_is_active": True,
        "reported_user_id": uuid4(),
        "reported_name": "Reported User",
        "reported_profile_picture": None,
        "reported_is_active": True,
        "call_id": uuid4(),
        "reason": "harassment",
        "status": "pending",
        "reviewed_by": None,
        "reviewed_at": None,
        "created_at": now,
        "updated_at": now,
        "description": "Incident description",
        "admin_notes": "Private review notes",
    }


def compile_query(query):
    """Compile a query using the PostgreSQL dialect."""

    return query.compile(
        dialect=postgresql.dialect()
    )


# ---------------------------------------------------------
# Filter tests
# ---------------------------------------------------------


def test_no_report_filters():
    filters = AdminReportFilters()

    conditions = _build_report_filters(filters)

    assert conditions == []


@pytest.mark.parametrize("status", list(ReportStatus))
def test_status_filter(status):
    filters = AdminReportFilters(status=status)

    conditions = _build_report_filters(filters)

    assert len(conditions) == 1

    compiled = compile_query(conditions[0])

    assert "user_reports.status" in str(compiled)
    assert status.value in compiled.params.values()


@pytest.mark.parametrize("reason", list(ReportReason))
def test_reason_filter(reason):
    filters = AdminReportFilters(reason=reason)

    conditions = _build_report_filters(filters)

    assert len(conditions) == 1

    compiled = compile_query(conditions[0])

    assert "user_reports.reason" in str(compiled)
    assert reason.value in compiled.params.values()


def test_reported_user_filter():
    user_id = uuid4()

    filters = AdminReportFilters(
        reported_user_id=user_id
    )

    conditions = _build_report_filters(filters)

    assert len(conditions) == 1

    compiled = compile_query(conditions[0])

    assert "user_reports.reported_user_id" in str(
        compiled
    )
    assert user_id in compiled.params.values()


def test_combined_filters():
    filters = AdminReportFilters(
        status="pending",
        reason="harassment",
        reported_user_id=uuid4(),
    )

    conditions = _build_report_filters(filters)

    assert len(conditions) == 3


# ---------------------------------------------------------
# SQL query tests
# ---------------------------------------------------------


def test_report_query_joins_both_accounts():
    query = _build_report_query()

    sql = str(compile_query(query))

    assert "JOIN users AS reporter" in sql
    assert "JOIN users AS reported" in sql

    assert (
        "reporter.id = user_reports.reporter_id"
        in sql
    )

    assert (
        "reported.id = user_reports.reported_user_id"
        in sql
    )


def test_list_query_excludes_private_details():
    query = _build_report_query()

    sql = str(compile_query(query))

    assert "user_reports.admin_notes" not in sql
    assert "user_reports.description" not in sql


def test_detail_query_includes_private_details():
    query = _build_report_query(
        include_details=True
    )

    sql = str(compile_query(query))

    assert "user_reports.admin_notes" in sql
    assert "user_reports.description" in sql


@pytest.mark.parametrize(
    "field",
    [
        "password_hash",
        "google_id",
        "email",
    ],
)
def test_query_excludes_sensitive_account_fields(field):
    query = _build_report_query(
        include_details=True
    )

    sql = str(compile_query(query))

    assert field not in sql


# ---------------------------------------------------------
# Report listing tests
# ---------------------------------------------------------


def test_empty_admin_report_list(db):
    db.scalar.return_value = 0

    db.execute.return_value.mappings.return_value.all.return_value = []

    items, pagination = get_admin_reports(
        db,
        AdminReportFilters(),
    )

    assert items == []
    assert pagination.page == 1
    assert pagination.limit == 20
    assert pagination.total_count == 0
    assert pagination.total_pages == 0


def test_admin_report_list(db, report_row):
    db.scalar.return_value = 1

    db.execute.return_value.mappings.return_value.all.return_value = [
        report_row
    ]

    items, pagination = get_admin_reports(
        db,
        AdminReportFilters(),
    )

    assert len(items) == 1

    report = items[0]

    assert report.id == report_row["id"]
    assert report.reporter.id == report_row["reporter_id"]

    assert (
        report.reported_user.id
        == report_row["reported_user_id"]
    )

    assert report.status == ReportStatus.PENDING
    assert report.reason == ReportReason.HARASSMENT
    assert pagination.total_count == 1


def test_admin_list_excludes_private_details(
    db,
    report_row,
):
    db.scalar.return_value = 1

    db.execute.return_value.mappings.return_value.all.return_value = [
        report_row
    ]

    items, _ = get_admin_reports(
        db,
        AdminReportFilters(),
    )

    data = items[0].model_dump()

    assert "admin_notes" not in data
    assert "description" not in data


def test_admin_report_pagination(db):
    db.scalar.return_value = 45

    db.execute.return_value.mappings.return_value.all.return_value = []

    _, pagination = get_admin_reports(
        db,
        AdminReportFilters(
            page=2,
            limit=20,
        ),
    )

    assert pagination.page == 2
    assert pagination.limit == 20
    assert pagination.total_count == 45
    assert pagination.total_pages == 3

    query = db.execute.call_args.args[0]

    compiled = compile_query(query)

    assert "LIMIT" in str(compiled)
    assert "OFFSET" in str(compiled)
    assert 20 in compiled.params.values()


def test_page_beyond_available_reports(db):
    db.scalar.return_value = 5

    db.execute.return_value.mappings.return_value.all.return_value = []

    items, pagination = get_admin_reports(
        db,
        AdminReportFilters(
            page=10,
            limit=20,
        ),
    )

    assert items == []
    assert pagination.page == 10
    assert pagination.total_count == 5
    assert pagination.total_pages == 1


def test_admin_report_latest_first(db):
    db.scalar.return_value = 0

    db.execute.return_value.mappings.return_value.all.return_value = []

    get_admin_reports(
        db,
        AdminReportFilters(),
    )

    query = db.execute.call_args.args[0]

    sql = str(compile_query(query))

    assert (
        "ORDER BY user_reports.created_at DESC, "
        "user_reports.id DESC"
    ) in sql


def test_filters_applied_to_count_and_listing(db):
    user_id = uuid4()

    db.scalar.return_value = 0

    db.execute.return_value.mappings.return_value.all.return_value = []

    get_admin_reports(
        db,
        AdminReportFilters(
            status="pending",
            reason="fraud",
            reported_user_id=user_id,
        ),
    )

    count_query = db.scalar.call_args.args[0]
    list_query = db.execute.call_args.args[0]

    for query in [count_query, list_query]:
        compiled = compile_query(query)

        sql = str(compiled)
        params = compiled.params.values()

        assert "WHERE" in sql
        assert "user_reports.status =" in sql
        assert "user_reports.reason =" in sql
        assert "user_reports.reported_user_id =" in sql

        assert "pending" in params
        assert "fraud" in params
        assert user_id in params


def test_admin_listing_does_not_commit(db):
    db.scalar.return_value = 0

    db.execute.return_value.mappings.return_value.all.return_value = []

    get_admin_reports(
        db,
        AdminReportFilters(),
    )

    db.commit.assert_not_called()
    db.flush.assert_not_called()
    db.add.assert_not_called()


# ---------------------------------------------------------
# Report detail tests
# ---------------------------------------------------------


def test_admin_report_detail(db, report_row):
    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    report = get_admin_report_detail(
        db,
        report_row["id"],
    )

    assert report.id == report_row["id"]
    assert report.description == "Incident description"
    assert report.admin_notes == "Private review notes"

    assert report.reporter.name == "Reporter"
    assert report.reported_user.name == "Reported User"


def test_report_detail_not_found(db):
    db.execute.return_value.mappings.return_value.one_or_none.return_value = None

    with pytest.raises(LocalizedHTTPException) as exc:
        get_admin_report_detail(
            db,
            uuid4(),
        )

    assert exc.value.status_code == 404

    assert (
        exc.value.message_key
        == "reports.report_not_found"
    )


def test_report_detail_filters_by_report_id(
    db,
    report_row,
):
    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    get_admin_report_detail(
        db,
        report_row["id"],
    )

    query = db.execute.call_args.args[0]

    compiled = compile_query(query)

    assert "WHERE user_reports.id =" in str(compiled)

    assert (
        report_row["id"]
        in compiled.params.values()
    )


def test_report_detail_without_call(
    db,
    report_row,
):
    report_row["call_id"] = None

    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    report = get_admin_report_detail(
        db,
        report_row["id"],
    )

    assert report.call_id is None


def test_report_detail_inactive_account(
    db,
    report_row,
):
    report_row["reported_is_active"] = False

    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    report = get_admin_report_detail(
        db,
        report_row["id"],
    )

    assert report.reported_user.is_active is False


def test_reviewed_report_detail(db, report_row):
    reviewer_id = uuid4()
    reviewed_at = datetime.now(timezone.utc)

    report_row.update(
        status="resolved",
        reviewed_by=reviewer_id,
        reviewed_at=reviewed_at,
    )

    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    report = get_admin_report_detail(
        db,
        report_row["id"],
    )

    assert report.status == ReportStatus.RESOLVED
    assert report.reviewed_by == reviewer_id
    assert report.reviewed_at == reviewed_at


def test_report_detail_does_not_commit(
    db,
    report_row,
):
    db.execute.return_value.mappings.return_value.one_or_none.return_value = (
        report_row
    )

    get_admin_report_detail(
        db,
        report_row["id"],
    )

    db.commit.assert_not_called()
    db.flush.assert_not_called()
    db.add.assert_not_called()


# ---------------------------------------------------------
# Database failure tests
# ---------------------------------------------------------


def test_admin_report_count_database_failure(db):
    db.scalar.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    with pytest.raises(SQLAlchemyError):
        get_admin_reports(
            db,
            AdminReportFilters(),
        )


def test_admin_report_list_database_failure(db):
    db.scalar.return_value = 1

    db.execute.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    with pytest.raises(SQLAlchemyError):
        get_admin_reports(
            db,
            AdminReportFilters(),
        )


def test_admin_report_detail_database_failure(db):
    db.execute.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    with pytest.raises(SQLAlchemyError):
        get_admin_report_detail(
            db,
            uuid4(),
        )
