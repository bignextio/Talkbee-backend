
"""Tests for administrator reporting schemas."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.user_report import ReportReason, ReportStatus
from app.schemas.admin_report import (
    AdminReportAccountData,
    AdminReportDetail,
    AdminReportDetailResponse,
    AdminReportFilters,
    AdminReportListItem,
    AdminReportListResponse,
    AdminReportUpdate,
    AdminReportUpdateResponse,
)
from app.schemas.user_report import ReportPagination


# ---------------------------------------------------------
# Report filter tests
# ---------------------------------------------------------


def test_default_admin_report_filters():
    filters = AdminReportFilters()

    assert filters.status is None
    assert filters.reason is None
    assert filters.reported_user_id is None
    assert filters.page == 1
    assert filters.limit == 20


@pytest.mark.parametrize("status", list(ReportStatus))
def test_valid_status_filters(status):
    filters = AdminReportFilters(status=status.value)

    assert filters.status == status


@pytest.mark.parametrize("reason", list(ReportReason))
def test_valid_reason_filters(reason):
    filters = AdminReportFilters(reason=reason.value)

    assert filters.reason == reason


def test_reported_user_filter():
    user_id = uuid4()

    filters = AdminReportFilters(
        reported_user_id=str(user_id)
    )

    assert filters.reported_user_id == user_id


def test_combined_filters():
    user_id = uuid4()

    filters = AdminReportFilters(
        status="pending",
        reason="harassment",
        reported_user_id=user_id,
        page=2,
        limit=50,
    )

    assert filters.status == ReportStatus.PENDING
    assert filters.reason == ReportReason.HARASSMENT
    assert filters.reported_user_id == user_id
    assert filters.page == 2
    assert filters.limit == 50


@pytest.mark.parametrize(
    "payload",
    [
        {"page": 0},
        {"page": -1},
        {"limit": 0},
        {"limit": -1},
        {"limit": 101},
        {"page": "invalid"},
        {"limit": "invalid"},
    ],
)
def test_invalid_filter_pagination(payload):
    with pytest.raises(ValidationError):
        AdminReportFilters(**payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "invalid"},
        {"reason": "invalid"},
        {"reported_user_id": "invalid-uuid"},
        {"unexpected_field": True},
    ],
)
def test_invalid_filter_values(payload):
    with pytest.raises(ValidationError):
        AdminReportFilters(**payload)


def test_maximum_page_size():
    filters = AdminReportFilters(limit=100)

    assert filters.limit == 100


# ---------------------------------------------------------
# Report update tests
# ---------------------------------------------------------


@pytest.mark.parametrize("status", list(ReportStatus))
def test_valid_update_statuses(status):
    update = AdminReportUpdate(status=status.value)

    assert update.status == status


def test_update_admin_notes_only():
    update = AdminReportUpdate(
        admin_notes="Review completed."
    )

    assert update.status is None
    assert update.admin_notes == "Review completed."
    assert update.model_fields_set == {"admin_notes"}


def test_update_status_and_notes():
    update = AdminReportUpdate(
        status="resolved",
        admin_notes="Investigation completed.",
    )

    assert update.status == ReportStatus.RESOLVED
    assert update.admin_notes == "Investigation completed."


def test_admin_notes_whitespace_removed():
    update = AdminReportUpdate(
        admin_notes="   Review started.   "
    )

    assert update.admin_notes == "Review started."


@pytest.mark.parametrize(
    "notes",
    ["", " ", "   ", None],
)
def test_empty_admin_notes_normalized(notes):
    update = AdminReportUpdate(admin_notes=notes)

    assert update.admin_notes is None
    assert "admin_notes" in update.model_fields_set


def test_omitted_admin_notes():
    update = AdminReportUpdate(
        status="under_review"
    )

    assert update.admin_notes is None
    assert "admin_notes" not in update.model_fields_set


def test_maximum_admin_notes_length():
    notes = "a" * 5000

    update = AdminReportUpdate(admin_notes=notes)

    assert len(update.admin_notes) == 5000


def test_admin_notes_exceeds_limit():
    with pytest.raises(ValidationError):
        AdminReportUpdate(
            admin_notes="a" * 5001
        )


def test_empty_update_rejected():
    with pytest.raises(ValidationError):
        AdminReportUpdate()


def test_null_status_rejected():
    with pytest.raises(ValidationError):
        AdminReportUpdate(status=None)


def test_invalid_update_status():
    with pytest.raises(ValidationError):
        AdminReportUpdate(status="invalid")


@pytest.mark.parametrize(
    "field,value",
    [
        ("reviewed_by", str(uuid4())),
        ("reviewed_at", "2026-12-07T12:00:00Z"),
        ("reporter_id", str(uuid4())),
        ("reported_user_id", str(uuid4())),
        ("call_id", str(uuid4())),
        ("reason", "fraud"),
        ("description", "Modified report"),
        ("is_admin", True),
        ("created_at", "2026-12-07T12:00:00Z"),
        ("updated_at", "2026-12-07T12:00:00Z"),
        ("unexpected_field", True),
    ],
)
def test_unauthorized_update_fields(field, value):
    payload = {
        "status": "under_review",
        field: value,
    }

    with pytest.raises(ValidationError):
        AdminReportUpdate(**payload)


# ---------------------------------------------------------
# Admin response schema tests
# ---------------------------------------------------------


@pytest.fixture
def report_data():
    now = datetime.now(timezone.utc)

    return {
        "id": uuid4(),
        "reporter": AdminReportAccountData(
            id=uuid4(),
            name="Reporter",
            is_active=True,
        ),
        "reported_user": AdminReportAccountData(
            id=uuid4(),
            name="Reported User",
            is_active=True,
        ),
        "call_id": uuid4(),
        "reason": ReportReason.HARASSMENT,
        "status": ReportStatus.PENDING,
        "reviewed_by": None,
        "reviewed_at": None,
        "created_at": now,
        "updated_at": now,
    }


def test_admin_report_account_data():
    account = AdminReportAccountData(
        id=uuid4(),
        name="Test User",
        is_active=True,
    )

    assert account.name == "Test User"
    assert account.is_active is True
    assert account.profile_picture is None


def test_inactive_reported_account():
    account = AdminReportAccountData(
        id=uuid4(),
        is_active=False,
    )

    assert account.is_active is False


def test_admin_report_list_item(report_data):
    report = AdminReportListItem(**report_data)

    assert report.status == ReportStatus.PENDING
    assert report.reason == ReportReason.HARASSMENT
    assert report.reporter.name == "Reporter"
    assert report.reported_user.name == "Reported User"


def test_list_item_excludes_private_notes(report_data):
    report = AdminReportListItem(**report_data)

    data = report.model_dump()

    assert "admin_notes" not in data
    assert "description" not in data


def test_admin_report_detail(report_data):
    report = AdminReportDetail(
        **report_data,
        description="Incident details",
        admin_notes="Private review notes",
    )

    assert report.description == "Incident details"
    assert report.admin_notes == "Private review notes"


def test_report_without_call(report_data):
    report_data["call_id"] = None

    report = AdminReportDetail(**report_data)

    assert report.call_id is None


def test_reviewed_report_details(report_data):
    reviewer_id = uuid4()
    reviewed_at = datetime.now(timezone.utc)

    report_data.update(
        status=ReportStatus.RESOLVED,
        reviewed_by=reviewer_id,
        reviewed_at=reviewed_at,
    )

    report = AdminReportDetail(**report_data)

    assert report.status == ReportStatus.RESOLVED
    assert report.reviewed_by == reviewer_id
    assert report.reviewed_at == reviewed_at


def test_admin_report_list_response(report_data):
    response = AdminReportListResponse(
        message="Reports retrieved successfully",
        data=[AdminReportListItem(**report_data)],
        pagination=ReportPagination(
            page=1,
            limit=20,
            total_count=1,
            total_pages=1,
        ),
    )

    assert response.success is True
    assert len(response.data) == 1
    assert response.pagination.total_count == 1


def test_empty_admin_report_list():
    response = AdminReportListResponse(
        message="Reports retrieved successfully",
        data=[],
        pagination=ReportPagination(
            page=1,
            limit=20,
            total_count=0,
            total_pages=0,
        ),
    )

    assert response.success is True
    assert response.data == []
    assert response.pagination.total_pages == 0


def test_admin_report_detail_response(report_data):
    response = AdminReportDetailResponse(
        message="Report retrieved successfully",
        data=AdminReportDetail(**report_data),
    )

    assert response.success is True
    assert response.data.id == report_data["id"]


def test_admin_report_update_response(report_data):
    report_data["status"] = ReportStatus.UNDER_REVIEW

    response = AdminReportUpdateResponse(
        message="Report updated successfully",
        data=AdminReportDetail(
            **report_data,
            admin_notes="Review started",
        ),
    )

    assert response.success is True
    assert response.data.status == ReportStatus.UNDER_REVIEW
    assert response.data.admin_notes == "Review started"
