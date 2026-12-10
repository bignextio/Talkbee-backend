"""Unit tests for user and host reporting services."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.models.user import User
from app.models.user_report import UserReport
from app.schemas.user_report import ReportCreate
from app.services.report_service import (
    create_report,
    get_my_reports,
    validate_reported_user,
    validate_call_participants,
)


@pytest.fixture
def db():
    return MagicMock(spec=Session)


@pytest.fixture
def reporter_id():
    return uuid4()


@pytest.fixture
def reported_user_id():
    return uuid4()


@pytest.fixture
def call_id():
    return uuid4()


@pytest.fixture
def payload(reported_user_id):
    return ReportCreate(
        reported_user_id=reported_user_id,
        reason="harassment",
        description="Test report",
    )


# --------------------------------------------------
# Reported account validation
# --------------------------------------------------


def test_reported_user_exists(db, reported_user_id):
    user = SimpleNamespace(
        id=reported_user_id,
        is_active=True,
    )
    db.get.return_value = user

    result = validate_reported_user(db, reported_user_id)

    assert result is user
    db.get.assert_called_once_with(User, reported_user_id)


def test_reported_user_not_found(db, reported_user_id):
    db.get.return_value = None

    with pytest.raises(LocalizedHTTPException) as exc:
        validate_reported_user(db, reported_user_id)

    assert exc.value.status_code == 404
    assert exc.value.message_key == (
        "reports.reported_user_not_found"
    )


def test_inactive_reported_user_allowed(
    db,
    reported_user_id,
):
    user = SimpleNamespace(
        id=reported_user_id,
        is_active=False,
    )
    db.get.return_value = user

    result = validate_reported_user(db, reported_user_id)

    assert result is user


# --------------------------------------------------
# Call participant validation
# --------------------------------------------------


def test_caller_can_report_host(
    db,
    reporter_id,
    reported_user_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = (
        reporter_id,
        reported_user_id,
    )

    validate_call_participants(
        db,
        call_id,
        reporter_id,
        reported_user_id,
    )


def test_host_can_report_caller(
    db,
    reporter_id,
    reported_user_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = (
        reported_user_id,
        reporter_id,
    )

    validate_call_participants(
        db,
        call_id,
        reporter_id,
        reported_user_id,
    )


def test_call_not_found(
    db,
    reporter_id,
    reported_user_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = None

    with pytest.raises(LocalizedHTTPException) as exc:
        validate_call_participants(
            db,
            call_id,
            reporter_id,
            reported_user_id,
        )

    assert exc.value.status_code == 404
    assert exc.value.message_key == "reports.call_not_found"


def test_unrelated_reporter_cannot_reference_call(
    db,
    reporter_id,
    reported_user_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = (
        uuid4(),
        reported_user_id,
    )

    with pytest.raises(LocalizedHTTPException) as exc:
        validate_call_participants(
            db,
            call_id,
            reporter_id,
            reported_user_id,
        )

    assert exc.value.status_code == 404
    assert exc.value.message_key == "reports.call_not_found"


def test_reported_account_not_call_participant(
    db,
    reporter_id,
    reported_user_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = (
        reporter_id,
        uuid4(),
    )

    with pytest.raises(LocalizedHTTPException) as exc:
        validate_call_participants(
            db,
            call_id,
            reporter_id,
            reported_user_id,
        )

    assert exc.value.status_code == 403
    assert exc.value.message_key == (
        "reports.invalid_call_participants"
    )


def test_same_call_participant_rejected(
    db,
    reporter_id,
    call_id,
):
    db.execute.return_value.one_or_none.return_value = (
        reporter_id,
        uuid4(),
    )

    with pytest.raises(LocalizedHTTPException) as exc:
        validate_call_participants(
            db,
            call_id,
            reporter_id,
            reporter_id,
        )

    assert exc.value.status_code == 403


# --------------------------------------------------
# Report creation
# --------------------------------------------------


def test_create_report_without_call(
    db,
    reporter_id,
    reported_user_id,
    payload,
):
    db.get.return_value = SimpleNamespace(
        id=reported_user_id,
    )

    report = create_report(db, reporter_id, payload)

    assert isinstance(report, UserReport)
    assert report.reporter_id == reporter_id
    assert report.reported_user_id == reported_user_id
    assert report.call_id is None
    assert report.reason == "harassment"
    assert report.description == "Test report"
    assert report.status == "pending"

    db.add.assert_called_once_with(report)
    db.flush.assert_called_once()
    db.refresh.assert_called_once_with(report)
    db.execute.assert_not_called()
    db.commit.assert_not_called()


def test_create_report_with_call(
    db,
    reporter_id,
    reported_user_id,
    call_id,
    payload,
):
    db.get.return_value = SimpleNamespace(
        id=reported_user_id,
    )

    db.execute.return_value.one_or_none.return_value = (
        reporter_id,
        reported_user_id,
    )

    payload.call_id = call_id

    report = create_report(db, reporter_id, payload)

    assert report.call_id == call_id
    assert report.status == "pending"

    db.add.assert_called_once_with(report)
    db.flush.assert_called_once()
    db.commit.assert_not_called()


def test_self_report_rejected(db, reporter_id):
    payload = ReportCreate(
        reported_user_id=reporter_id,
        reason="spam",
    )

    with pytest.raises(LocalizedHTTPException) as exc:
        create_report(db, reporter_id, payload)

    assert exc.value.status_code == 422
    assert exc.value.message_key == (
        "reports.self_report_not_allowed"
    )

    db.get.assert_not_called()
    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_create_report_missing_account(
    db,
    reporter_id,
    payload,
):
    db.get.return_value = None

    with pytest.raises(LocalizedHTTPException) as exc:
        create_report(db, reporter_id, payload)

    assert exc.value.status_code == 404

    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_create_report_invalid_call(
    db,
    reporter_id,
    reported_user_id,
    call_id,
    payload,
):
    db.get.return_value = SimpleNamespace(
        id=reported_user_id,
    )

    db.execute.return_value.one_or_none.return_value = None
    payload.call_id = call_id

    with pytest.raises(LocalizedHTTPException) as exc:
        create_report(db, reporter_id, payload)

    assert exc.value.status_code == 404

    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_multiple_reports_allowed(
    db,
    reporter_id,
    reported_user_id,
    payload,
):
    db.get.return_value = SimpleNamespace(
        id=reported_user_id,
    )

    first = create_report(db, reporter_id, payload)
    second = create_report(db, reporter_id, payload)

    assert first is not second
    assert db.add.call_count == 2
    assert db.flush.call_count == 2


# --------------------------------------------------
# Report history and pagination
# --------------------------------------------------


def test_empty_report_history(db, reporter_id):
    db.scalar.return_value = 0
    db.execute.return_value.mappings.return_value.all.return_value = []

    items, pagination = get_my_reports(db, reporter_id)

    assert items == []
    assert pagination.page == 1
    assert pagination.limit == 20
    assert pagination.total_count == 0
    assert pagination.total_pages == 0


def test_report_history_response(
    db,
    reporter_id,
    reported_user_id,
):
    now = datetime.now(timezone.utc)
    report_id = uuid4()

    db.scalar.return_value = 1

    db.execute.return_value.mappings.return_value.all.return_value = [
        {
            "id": report_id,
            "reported_user_id": reported_user_id,
            "reported_name": "Test User",
            "reported_profile_picture": None,
            "call_id": None,
            "reason": "spam",
            "description": "Test report",
            "status": "pending",
            "created_at": now,
            "updated_at": now,
        }
    ]

    items, pagination = get_my_reports(db, reporter_id)

    assert len(items) == 1
    assert items[0].id == report_id
    assert items[0].reported_user.id == reported_user_id
    assert items[0].status.value == "pending"
    assert pagination.total_count == 1
    assert pagination.total_pages == 1


def test_report_history_pagination(db, reporter_id):
    db.scalar.return_value = 45
    db.execute.return_value.mappings.return_value.all.return_value = []

    items, pagination = get_my_reports(
        db,
        reporter_id,
        page=3,
        limit=20,
    )

    assert pagination.page == 3
    assert pagination.limit == 20
    assert pagination.total_count == 45
    assert pagination.total_pages == 3


@pytest.mark.parametrize(
    "page,limit",
    [
        (0, 20),
        (-1, 20),
        (1, 0),
        (1, -1),
        (1, 101),
    ],
)
def test_invalid_pagination(
    db,
    reporter_id,
    page,
    limit,
):
    with pytest.raises(LocalizedHTTPException) as exc:
        get_my_reports(
            db,
            reporter_id,
            page=page,
            limit=limit,
        )

    assert exc.value.status_code == 422
    assert exc.value.message_key == (
        "reports.invalid_pagination"
    )

    db.scalar.assert_not_called()
    db.execute.assert_not_called()


def test_report_history_queries_filter_by_owner(
    db,
    reporter_id,
):
    db.scalar.return_value = 0
    db.execute.return_value.mappings.return_value.all.return_value = []

    get_my_reports(db, reporter_id)

    count_query = db.scalar.call_args.args[0]
    history_query = db.execute.call_args.args[0]

    expected_filter = UserReport.reporter_id == reporter_id

    assert count_query.whereclause.compare(expected_filter)
    assert history_query.whereclause.compare(expected_filter)


def test_report_history_query_excludes_private_fields(
    db,
    reporter_id,
):
    db.scalar.return_value = 0
    db.execute.return_value.mappings.return_value.all.return_value = []

    get_my_reports(db, reporter_id)

    query = db.execute.call_args.args[0]
    selected_fields = set(query.selected_columns.keys())

    assert "admin_notes" not in selected_fields
    assert "reviewed_by" not in selected_fields
    assert "reviewed_at" not in selected_fields
    assert "reporter_id" not in selected_fields
    assert "email" not in selected_fields
    assert "password_hash" not in selected_fields


def test_report_history_query_latest_first(
    db,
    reporter_id,
):
    db.scalar.return_value = 0
    db.execute.return_value.mappings.return_value.all.return_value = []

    get_my_reports(db, reporter_id)

    query = db.execute.call_args.args[0]

    query_text = str(query)

    assert (
        "ORDER BY user_reports.created_at DESC, "
        "user_reports.id DESC"
    ) in query_text