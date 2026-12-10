
"""Schema validation tests for BIGNEXT-35 moderation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.report_moderation_action import ModerationAction
from app.models.user_report import ReportStatus
from app.schemas.report_moderation import (
    ReportModerationRequest,
    ReportModerationActionData,
    ReportModerationResponse,
)


def future_expiry():
    return datetime.now(timezone.utc) + timedelta(days=7)


# ============================================================
# Valid moderation actions
# ============================================================

@pytest.mark.parametrize(
    "action",
    [
        "dismiss",
        "warning",
        "permanent_deactivation",
        "close",
    ],
)
def test_valid_moderation_action(action):
    request = ReportModerationRequest(
        action=action,
        reason="Administrator reviewed the report",
    )

    assert request.action.value == action
    assert request.suspended_until is None


def test_valid_temporary_suspension():
    expiry = future_expiry()

    request = ReportModerationRequest(
        action="temporary_suspension",
        reason="Repeated harassment",
        suspended_until=expiry,
    )

    assert request.action == ModerationAction.TEMPORARY_SUSPENSION
    assert request.suspended_until == expiry


# ============================================================
# Action validation
# ============================================================

@pytest.mark.parametrize(
    "action",
    [
        "ban",
        "delete",
        "unknown",
        "",
        "WARNING",
        None,
    ],
)
def test_invalid_moderation_action(action):
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action=action,
            reason="Test moderation",
        )


def test_missing_action():
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            reason="Test moderation",
        )


# ============================================================
# Reason validation
# ============================================================

@pytest.mark.parametrize(
    "reason",
    [
        "",
        " ",
        "   ",
        "\t\n",
        None,
        "a" * 5001,
    ],
)
def test_invalid_moderation_reason(reason):
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="warning",
            reason=reason,
        )


def test_missing_reason():
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="warning",
        )


def test_reason_whitespace_is_trimmed():
    request = ReportModerationRequest(
        action="warning",
        reason="  Inappropriate behaviour  ",
    )

    assert request.reason == "Inappropriate behaviour"


def test_maximum_reason_length():
    reason = "a" * 5000

    request = ReportModerationRequest(
        action="warning",
        reason=reason,
    )

    assert len(request.reason) == 5000


def test_minimum_reason_length():
    request = ReportModerationRequest(
        action="warning",
        reason="a",
    )

    assert request.reason == "a"


# ============================================================
# Suspension expiry validation
# ============================================================

def test_temporary_suspension_requires_expiry():
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
        )


def test_temporary_suspension_rejects_null_expiry():
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
            suspended_until=None,
        )


def test_past_suspension_expiry_is_rejected():
    expiry = datetime.now(timezone.utc) - timedelta(days=1)

    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
            suspended_until=expiry,
        )


def test_current_timestamp_is_rejected():
    expiry = datetime.now(timezone.utc)

    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
            suspended_until=expiry,
        )


def test_timezone_naive_expiry_is_rejected():
    expiry = datetime.now() + timedelta(days=7)

    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
            suspended_until=expiry,
        )


def test_invalid_datetime_string_is_rejected():
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action="temporary_suspension",
            reason="Repeated harassment",
            suspended_until="invalid-date",
        )


def test_iso_datetime_string_is_accepted():
    expiry = future_expiry()

    request = ReportModerationRequest(
        action="temporary_suspension",
        reason="Repeated harassment",
        suspended_until=expiry.isoformat(),
    )

    assert request.suspended_until == expiry


def test_timezone_offset_is_normalized_to_utc():
    india_timezone = timezone(
        timedelta(hours=5, minutes=30)
    )

    expiry = datetime.now(
        india_timezone
    ) + timedelta(days=7)

    request = ReportModerationRequest(
        action="temporary_suspension",
        reason="Repeated harassment",
        suspended_until=expiry,
    )

    assert request.suspended_until.tzinfo == timezone.utc
    assert request.suspended_until == expiry.astimezone(
        timezone.utc
    )


@pytest.mark.parametrize(
    "action",
    [
        "dismiss",
        "warning",
        "permanent_deactivation",
        "close",
    ],
)
def test_non_suspension_action_rejects_expiry(action):
    with pytest.raises(ValidationError):
        ReportModerationRequest(
            action=action,
            reason="Administrator reviewed the report",
            suspended_until=future_expiry(),
        )


# ============================================================
# Security and unexpected fields
# ============================================================

@pytest.mark.parametrize(
    "field,value",
    [
        ("admin_id", str(uuid4())),
        ("reported_user_id", str(uuid4())),
        ("report_id", str(uuid4())),
        ("reviewed_by", str(uuid4())),
        ("is_active", False),
        ("role", "admin"),
        ("status", "resolved"),
        ("unknown_field", "unexpected"),
    ],
)
def test_unexpected_fields_are_rejected(field, value):
    payload = {
        "action": "warning",
        "reason": "Administrator reviewed the report",
        field: value,
    }

    with pytest.raises(ValidationError):
        ReportModerationRequest.model_validate(payload)


# ============================================================
# Moderation audit response
# ============================================================

@pytest.fixture
def audit_record():
    return SimpleNamespace(
        id=uuid4(),
        report_id=uuid4(),
        admin_id=uuid4(),
        reported_user_id=uuid4(),
        action="temporary_suspension",
        reason="Repeated harassment",
        previous_status="under_review",
        new_status="resolved",
        previous_is_active=True,
        new_is_active=True,
        previous_suspended_until=None,
        new_suspended_until=future_expiry(),
        created_at=datetime.now(timezone.utc),
    )


def test_audit_schema_accepts_orm_attributes(audit_record):
    result = ReportModerationActionData.model_validate(
        audit_record
    )

    assert result.id == audit_record.id
    assert result.report_id == audit_record.report_id
    assert result.admin_id == audit_record.admin_id

    assert result.reported_user_id == (
        audit_record.reported_user_id
    )

    assert result.action == (
        ModerationAction.TEMPORARY_SUSPENSION
    )

    assert result.previous_status == ReportStatus.UNDER_REVIEW
    assert result.new_status == ReportStatus.RESOLVED


def test_audit_preserves_previous_account_state(audit_record):
    result = ReportModerationActionData.model_validate(
        audit_record
    )

    assert result.previous_is_active is True
    assert result.new_is_active is True

    assert result.previous_suspended_until is None

    assert result.new_suspended_until == (
        audit_record.new_suspended_until
    )


def test_permanent_deactivation_audit(audit_record):
    audit_record.action = "permanent_deactivation"
    audit_record.new_is_active = False
    audit_record.new_suspended_until = None

    result = ReportModerationActionData.model_validate(
        audit_record
    )

    assert result.action == (
        ModerationAction.PERMANENT_DEACTIVATION
    )

    assert result.previous_is_active is True
    assert result.new_is_active is False


def test_moderation_response_structure(audit_record):
    data = ReportModerationActionData.model_validate(
        audit_record
    )

    response = ReportModerationResponse(
        message="Moderation action completed successfully",
        data=data,
    )

    assert response.success is True
    assert response.data.id == audit_record.id


def test_moderation_response_json_serialization(audit_record):
    data = ReportModerationActionData.model_validate(
        audit_record
    )

    response = ReportModerationResponse(
        message="Moderation action completed successfully",
        data=data,
    )

    result = response.model_dump(mode="json")

    assert result["success"] is True

    assert result["data"]["id"] == str(audit_record.id)

    assert result["data"]["action"] == (
        "temporary_suspension"
    )

    assert result["data"]["new_status"] == "resolved"

    assert isinstance(
        result["data"]["created_at"],
        str,
    )
