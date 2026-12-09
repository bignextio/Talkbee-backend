"""Tests for user and host reporting schemas."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.user_report import ReportReason, ReportStatus
from app.schemas.user_report import (
    ReportCreate,
    ReportCreateResponse,
    ReportListItem,
)


@pytest.fixture
def valid_payload():
    return {
        "reported_user_id": str(uuid4()),
        "reason": "harassment",
    }


@pytest.mark.parametrize(
    "reason",
    [reason.value for reason in ReportReason],
)
def test_all_valid_report_reasons(valid_payload, reason):
    valid_payload["reason"] = reason

    report = ReportCreate(**valid_payload)

    assert report.reason.value == reason


def test_report_without_call(valid_payload):
    report = ReportCreate(**valid_payload)

    assert report.call_id is None
    assert report.description is None


def test_report_with_call(valid_payload):
    call_id = uuid4()
    valid_payload["call_id"] = str(call_id)

    report = ReportCreate(**valid_payload)

    assert report.call_id == call_id


def test_description_whitespace_removed(valid_payload):
    valid_payload["description"] = "  Abusive behaviour  "

    report = ReportCreate(**valid_payload)

    assert report.description == "Abusive behaviour"


@pytest.mark.parametrize("description", ["", " ", "   ", None])
def test_empty_description_normalized(
    valid_payload,
    description,
):
    valid_payload["description"] = description

    report = ReportCreate(**valid_payload)

    assert report.description is None


def test_maximum_description_length(valid_payload):
    valid_payload["description"] = "a" * 5000

    report = ReportCreate(**valid_payload)

    assert len(report.description) == 5000


def test_description_exceeds_limit(valid_payload):
    valid_payload["description"] = "a" * 5001

    with pytest.raises(ValidationError):
        ReportCreate(**valid_payload)


@pytest.mark.parametrize(
    "reason",
    ["invalid_reason", "", "HARASSMENT", "unknown", None],
)
def test_invalid_report_reason(valid_payload, reason):
    valid_payload["reason"] = reason

    with pytest.raises(ValidationError):
        ReportCreate(**valid_payload)


@pytest.mark.parametrize(
    "field",
    ["reported_user_id", "call_id"],
)
def test_invalid_uuid(valid_payload, field):
    valid_payload[field] = "invalid-uuid"

    with pytest.raises(ValidationError):
        ReportCreate(**valid_payload)


@pytest.mark.parametrize(
    "field",
    ["reported_user_id", "reason"],
)
def test_missing_required_field(valid_payload, field):
    valid_payload.pop(field)

    with pytest.raises(ValidationError):
        ReportCreate(**valid_payload)


@pytest.mark.parametrize(
    "field,value",
    [
        ("reporter_id", str(uuid4())),
        ("status", "resolved"),
        ("admin_notes", "Unauthorized admin notes"),
        ("reviewed_by", str(uuid4())),
        ("reviewed_at", "2026-12-03T12:00:00Z"),
        ("is_admin", True),
        ("unexpected_field", "unexpected"),
    ],
)
def test_unauthorized_extra_fields(
    valid_payload,
    field,
    value,
):
    valid_payload[field] = value

    with pytest.raises(ValidationError):
        ReportCreate(**valid_payload)


def test_report_creation_response():
    report_id = uuid4()

    response = ReportCreateResponse(
        message="Report submitted successfully",
        data={
            "id": report_id,
            "status": "pending",
            "created_at": datetime.now(timezone.utc),
        },
    )

    assert response.success is True
    assert response.data.id == report_id
    assert response.data.status == ReportStatus.PENDING


@pytest.mark.parametrize(
    "status",
    [status.value for status in ReportStatus],
)
def test_report_list_supported_statuses(status):
    now = datetime.now(timezone.utc)

    report = ReportListItem(
        id=uuid4(),
        reported_user={
            "id": uuid4(),
            "name": "Test User",
        },
        reason="spam",
        status=status,
        created_at=now,
        updated_at=now,
    )

    assert report.status.value == status


def test_user_response_excludes_admin_information():
    now = datetime.now(timezone.utc)

    report = ReportListItem(
        id=uuid4(),
        reported_user={
            "id": uuid4(),
            "name": "Test User",
        },
        reason="harassment",
        status="under_review",
        created_at=now,
        updated_at=now,
        admin_notes="Confidential investigation",
        reviewed_by=uuid4(),
        reviewed_at=now,
        reporter_id=uuid4(),
    )

    data = report.model_dump()

    assert "admin_notes" not in data
    assert "reviewed_by" not in data
    assert "reviewed_at" not in data
    assert "reporter_id" not in data