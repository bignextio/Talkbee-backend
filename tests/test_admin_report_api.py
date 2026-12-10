
"""API tests for administrator report review and moderation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import admin_reports
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language
from app.core.security import create_access_token
from app.models.user import User
from app.schemas.admin_report import AdminReportDetail
from app.schemas.report_moderation import (
    ReportModerationActionData,
)
from app.schemas.user_report import ReportPagination


BASE_URL = "/api/v1/admin/reports"


@pytest.fixture
def context(monkeypatch):
    now = datetime.now(timezone.utc)

    admin = User(
        id=uuid4(),
        email="admin-report-test@example.com",
        role="admin",
        is_active=True,
        suspended_until=None,
    )

    reporter_id = uuid4()
    reported_user_id = uuid4()
    report_id = uuid4()

    db = MagicMock()

    db.get.side_effect = (
        lambda model, user_id, **kwargs:
        admin if model is User and user_id == admin.id
        else None
    )

    report = AdminReportDetail(
        id=report_id,
        reporter={
            "id": reporter_id,
            "name": "Reporter",
            "profile_picture": None,
            "is_active": True,
        },
        reported_user={
            "id": reported_user_id,
            "name": "Reported Account",
            "profile_picture": None,
            "is_active": True,
        },
        call_id=None,
        reason="harassment",
        description="Inappropriate conduct",
        status="under_review",
        admin_notes="Investigation started",
        reviewed_by=admin.id,
        reviewed_at=now,
        created_at=now,
        updated_at=now,
    )

    pagination = ReportPagination(
        page=1,
        limit=20,
        total_count=1,
        total_pages=1,
    )

    def moderation_result(db, report_id, admin_id, payload):
        action = payload.action.value

        return ReportModerationActionData(
            id=uuid4(),
            report_id=report_id,
            admin_id=admin_id,
            reported_user_id=reported_user_id,
            action=action,
            reason=payload.reason,
            previous_status="under_review",
            new_status=(
                "dismissed"
                if action == "dismiss"
                else "resolved"
            ),
            previous_is_active=True,
            new_is_active=(
                action != "permanent_deactivation"
            ),
            previous_suspended_until=None,
            new_suspended_until=payload.suspended_until,
            created_at=now,
        )

    list_service = MagicMock(
        return_value=([report], pagination)
    )

    detail_service = MagicMock(
        return_value=report
    )

    update_service = MagicMock(
        return_value=report
    )

    moderation_service = MagicMock(
        side_effect=moderation_result
    )

    history_service = MagicMock(
        return_value=([], 0)
    )

    monkeypatch.setattr(
        admin_reports,
        "get_admin_reports",
        list_service,
    )

    monkeypatch.setattr(
        admin_reports,
        "get_admin_report_detail",
        detail_service,
    )

    monkeypatch.setattr(
        admin_reports,
        "update_admin_report",
        update_service,
    )

    monkeypatch.setattr(
        admin_reports,
        "moderate_report",
        moderation_service,
    )

    monkeypatch.setattr(
        admin_reports,
        "get_report_moderation_history",
        history_service,
    )

    app = FastAPI()
    app.include_router(admin_reports.router)

    app.dependency_overrides[get_db] = lambda: db

    app.dependency_overrides[
        get_request_language
    ] = lambda: "en"

    headers = {
        "Authorization": (
            f"Bearer {create_access_token(admin.id)}"
        ),
        "Accept-Language": "en",
    }

    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            db=db,
            admin=admin,
            report=report,
            report_id=report_id,
            reported_user_id=reported_user_id,
            headers=headers,
            list_service=list_service,
            detail_service=detail_service,
            update_service=update_service,
            moderation_service=moderation_service,
            history_service=history_service,
        )

    app.dependency_overrides.clear()


ENDPOINTS = [
    ("GET", ""),
    ("GET", "/{report_id}"),
    ("PATCH", "/{report_id}"),
    ("POST", "/{report_id}/moderate"),
    ("GET", "/{report_id}/actions"),
]


def send_request(
    context,
    method,
    suffix,
    headers=None,
):
    path = BASE_URL + suffix.format(
        report_id=context.report_id
    )

    kwargs = {}

    if method == "PATCH":
        kwargs["json"] = {
            "admin_notes": "Review updated"
        }

    elif method == "POST":
        kwargs["json"] = {
            "action": "warning",
            "reason": "Investigation completed",
        }

    return context.client.request(
        method,
        path,
        headers=headers,
        **kwargs,
    )


def assert_services_not_called(context):
    context.list_service.assert_not_called()
    context.detail_service.assert_not_called()
    context.update_service.assert_not_called()
    context.moderation_service.assert_not_called()
    context.history_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Administrator authentication and authorization
# --------------------------------------------------


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_missing_token(context, method, suffix):
    response = send_request(
        context,
        method,
        suffix,
    )

    assert response.status_code == 401
    assert_services_not_called(context)


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_invalid_token(context, method, suffix):
    response = send_request(
        context,
        method,
        suffix,
        headers={
            "Authorization": "Bearer invalid-token"
        },
    )

    assert response.status_code == 401
    assert_services_not_called(context)


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_regular_user_is_denied(context, method, suffix):
    context.admin.role = "user"

    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 403
    assert_services_not_called(context)


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_suspended_admin_is_denied(
    context,
    method,
    suffix,
):
    context.admin.suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(days=1)
    )

    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 403
    assert_services_not_called(context)


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_inactive_admin_is_denied(
    context,
    method,
    suffix,
):
    context.admin.is_active = False

    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 403
    assert_services_not_called(context)


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_active_admin_can_access(
    context,
    method,
    suffix,
):
    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


# --------------------------------------------------
# Report listing and filtering
# --------------------------------------------------


def test_list_reports(context):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert len(body["data"]) == 1
    assert body["data"][0]["id"] == str(
        context.report_id
    )
    assert body["pagination"]["total_count"] == 1

    context.db.commit.assert_not_called()


def test_report_filters_forwarded(context):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
        params={
            "status": "under_review",
            "reason": "harassment",
            "reported_user_id": str(
                context.reported_user_id
            ),
            "page": 2,
            "limit": 10,
        },
    )

    assert response.status_code == 200

    filters = (
        context.list_service.call_args.kwargs["filters"]
    )

    assert filters.status.value == "under_review"
    assert filters.reason.value == "harassment"
    assert filters.reported_user_id == (
        context.reported_user_id
    )
    assert filters.page == 2
    assert filters.limit == 10


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": -1},
        {"limit": 0},
        {"limit": 101},
        {"status": "unknown"},
        {"reason": "unknown"},
        {"reported_user_id": "invalid-uuid"},
    ],
)
def test_invalid_list_filters(context, params):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
        params=params,
    )

    assert response.status_code == 422
    context.list_service.assert_not_called()


# --------------------------------------------------
# Report details
# --------------------------------------------------


def test_report_details(context):
    response = context.client.get(
        f"{BASE_URL}/{context.report_id}",
        headers=context.headers,
    )

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["id"] == str(context.report_id)
    assert data["description"] == (
        "Inappropriate conduct"
    )
    assert data["admin_notes"] == (
        "Investigation started"
    )

    assert "email" not in data["reporter"]
    assert "password_hash" not in data["reporter"]
    assert "email" not in data["reported_user"]
    assert "password_hash" not in data["reported_user"]

    context.db.commit.assert_not_called()


def test_report_not_found(context):
    context.detail_service.side_effect = (
        LocalizedHTTPException(
            status_code=404,
            message_key="reports.report_not_found",
        )
    )

    response = context.client.get(
        f"{BASE_URL}/{context.report_id}",
        headers=context.headers,
    )

    assert response.status_code == 404
    context.db.rollback.assert_called_once()


# --------------------------------------------------
# Administrator review updates
# --------------------------------------------------


def test_update_report(context):
    response = context.client.patch(
        f"{BASE_URL}/{context.report_id}",
        headers=context.headers,
        json={
            "status": "under_review",
            "admin_notes": "Review completed",
        },
    )

    assert response.status_code == 200

    kwargs = context.update_service.call_args.kwargs

    assert kwargs["report_id"] == context.report_id
    assert kwargs["reviewer_id"] == context.admin.id
    assert kwargs["payload"].admin_notes == (
        "Review completed"
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


def test_reviewer_identity_cannot_be_supplied(context):
    response = context.client.patch(
        f"{BASE_URL}/{context.report_id}",
        headers=context.headers,
        json={
            "admin_notes": "Review completed",
            "reviewed_by": str(uuid4()),
        },
    )

    assert response.status_code == 422
    context.update_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_invalid_status_transition(context):
    context.update_service.side_effect = (
        LocalizedHTTPException(
            status_code=409,
            message_key=(
                "reports.invalid_status_transition"
            ),
        )
    )

    response = context.client.patch(
        f"{BASE_URL}/{context.report_id}",
        headers=context.headers,
        json={"status": "pending"},
    )

    assert response.status_code == 409

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Moderation actions
# --------------------------------------------------


@pytest.mark.parametrize(
    "action,expected_status",
    [
        ("dismiss", "dismissed"),
        ("warning", "resolved"),
        ("temporary_suspension", "resolved"),
        ("permanent_deactivation", "resolved"),
        ("close", "resolved"),
    ],
)
def test_moderation_actions(
    context,
    action,
    expected_status,
):
    payload = {
        "action": action,
        "reason": "Investigation completed",
    }

    if action == "temporary_suspension":
        payload["suspended_until"] = (
            datetime.now(timezone.utc)
            + timedelta(days=7)
        ).isoformat()

    response = context.client.post(
        f"{BASE_URL}/{context.report_id}/moderate",
        headers=context.headers,
        json=payload,
    )

    assert response.status_code == 200, response.text

    data = response.json()["data"]

    assert data["action"] == action
    assert data["new_status"] == expected_status
    assert data["admin_id"] == str(context.admin.id)

    kwargs = (
        context.moderation_service.call_args.kwargs
    )

    assert kwargs["admin_id"] == context.admin.id
    assert kwargs["report_id"] == context.report_id
    assert kwargs["payload"].action.value == action

    if action == "permanent_deactivation":
        assert data["new_is_active"] is False

    if action == "temporary_suspension":
        assert data["new_suspended_until"] is not None

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "warning"},
        {"action": "invalid", "reason": "Test"},
        {"action": "warning", "reason": "   "},
        {
            "action": "temporary_suspension",
            "reason": "Test",
        },
        {
            "action": "temporary_suspension",
            "reason": "Test",
            "suspended_until": "2020-01-01T00:00:00Z",
        },
        {
            "action": "warning",
            "reason": "Test",
            "admin_id": str(uuid4()),
        },
    ],
)
def test_invalid_moderation_payload(context, payload):
    response = context.client.post(
        f"{BASE_URL}/{context.report_id}/moderate",
        headers=context.headers,
        json=payload,
    )

    assert response.status_code == 422

    context.moderation_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_moderation_requires_review(context):
    context.moderation_service.side_effect = (
        LocalizedHTTPException(
            status_code=409,
            message_key=(
                "reports.moderation_requires_review"
            ),
        )
    )

    response = send_request(
        context,
        "POST",
        "/{report_id}/moderate",
        context.headers,
    )

    assert response.status_code == 409

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Moderation history
# --------------------------------------------------


def test_empty_moderation_history(context):
    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["data"] == []
    assert body["pagination"]["total_count"] == 0
    assert body["pagination"]["total_pages"] == 0

    context.db.commit.assert_not_called()


def test_moderation_history_pagination(context):
    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
        params={"page": 2, "limit": 10},
    )

    assert response.status_code == 200

    context.history_service.assert_called_once_with(
        db=context.db,
        report_id=context.report_id,
        page=2,
        limit=10,
    )

    pagination = response.json()["pagination"]

    assert pagination["page"] == 2
    assert pagination["limit"] == 10


def test_moderation_history_with_record(context):
    result = send_request(
        context,
        "POST",
        "/{report_id}/moderate",
        context.headers,
    )

    assert result.status_code == 200

    record = ReportModerationActionData.model_validate(
        result.json()["data"]
    )

    context.history_service.return_value = (
        [record],
        1,
    )

    context.db.reset_mock()

    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert len(body["data"]) == 1
    assert body["data"][0]["id"] == str(record.id)
    assert body["data"][0]["action"] == "warning"
    assert body["pagination"]["total_count"] == 1

    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"limit": 0},
        {"limit": 101},
    ],
)
def test_invalid_history_pagination(context, params):
    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
        params=params,
    )

    assert response.status_code == 422
    context.history_service.assert_not_called()


# --------------------------------------------------
# Database failures and transaction handling
# --------------------------------------------------


@pytest.mark.parametrize(
    "method,suffix,service_name",
    [
        ("GET", "", "list_service"),
        ("GET", "/{report_id}", "detail_service"),
        ("PATCH", "/{report_id}", "update_service"),
        (
            "POST",
            "/{report_id}/moderate",
            "moderation_service",
        ),
        (
            "GET",
            "/{report_id}/actions",
            "history_service",
        ),
    ],
)
def test_database_failure(
    context,
    method,
    suffix,
    service_name,
):
    mock_service = getattr(context, service_name)

    mock_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    assert "Database unavailable" not in response.text


@pytest.mark.parametrize(
    "method,suffix",
    [
        ("PATCH", "/{report_id}"),
        ("POST", "/{report_id}/moderate"),
    ],
)
def test_commit_failure_rolls_back(
    context,
    method,
    suffix,
):
    context.db.commit.side_effect = SQLAlchemyError(
        "Commit failed"
    )

    response = send_request(
        context,
        method,
        suffix,
        context.headers,
    )

    assert response.status_code == 503

    context.db.commit.assert_called_once()
    context.db.rollback.assert_called_once()


@pytest.mark.parametrize(
    "method,suffix,service_name",
    [
        ("PATCH", "/{report_id}", "update_service"),
        (
            "POST",
            "/{report_id}/moderate",
            "moderation_service",
        ),
    ],
)
def test_unexpected_failure_rolls_back(
    context,
    method,
    suffix,
    service_name,
):
    getattr(context, service_name).side_effect = (
        RuntimeError("Unexpected service failure")
    )

    with pytest.raises(RuntimeError):
        send_request(
            context,
            method,
            suffix,
            context.headers,
        )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Administrator review audit history
# --------------------------------------------------


def test_review_update_cannot_be_submitted_as_moderation(context):
    response = context.client.post(
        f"{BASE_URL}/{context.report_id}/moderate",
        headers=context.headers,
        json={
            "action": "review_update",
            "reason": "Manual review update",
        },
    )

    assert response.status_code == 422
    context.moderation_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_review_update_appears_in_audit_history(context):
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.schemas.report_moderation import (
        ReportModerationActionData,
    )

    record = ReportModerationActionData(
        id=uuid4(),
        report_id=context.report_id,
        admin_id=context.admin.id,
        reported_user_id=uuid4(),
        action="review_update",
        reason="Administrator report review updated",
        previous_status="pending",
        new_status="under_review",
        previous_admin_notes=None,
        new_admin_notes="Investigation started",
        previous_is_active=None,
        new_is_active=None,
        previous_suspended_until=None,
        new_suspended_until=None,
        created_at=datetime.now(timezone.utc),
    )

    context.history_service.return_value = ([record], 1)

    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
    )

    assert response.status_code == 200, response.text

    body = response.json()

    assert body["success"] is True
    assert len(body["data"]) == 1

    audit = body["data"][0]

    assert audit["action"] == "review_update"
    assert audit["admin_id"] == str(context.admin.id)
    assert audit["report_id"] == str(context.report_id)
    assert audit["previous_status"] == "pending"
    assert audit["new_status"] == "under_review"
    assert audit["previous_admin_notes"] is None
    assert audit["new_admin_notes"] == "Investigation started"
    assert audit["previous_is_active"] is None
    assert audit["new_is_active"] is None
    assert body["pagination"]["total_count"] == 1

    context.db.commit.assert_not_called()


def test_audit_history_contains_both_action_types(context):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.schemas.report_moderation import (
        ReportModerationActionData,
    )

    now = datetime.now(timezone.utc)
    reported_user_id = uuid4()

    review_record = ReportModerationActionData(
        id=uuid4(),
        report_id=context.report_id,
        admin_id=context.admin.id,
        reported_user_id=reported_user_id,
        action="review_update",
        reason="Administrator report review updated",
        previous_status="pending",
        new_status="under_review",
        new_admin_notes="Investigation started",
        created_at=now - timedelta(minutes=5),
    )

    moderation_record = ReportModerationActionData(
        id=uuid4(),
        report_id=context.report_id,
        admin_id=context.admin.id,
        reported_user_id=reported_user_id,
        action="temporary_suspension",
        reason="Confirmed policy violation",
        previous_status="under_review",
        new_status="resolved",
        previous_is_active=True,
        new_is_active=True,
        previous_suspended_until=None,
        new_suspended_until=now + timedelta(days=7),
        created_at=now,
    )

    context.history_service.return_value = (
        [moderation_record, review_record],
        2,
    )

    response = context.client.get(
        f"{BASE_URL}/{context.report_id}/actions",
        headers=context.headers,
    )

    assert response.status_code == 200, response.text

    body = response.json()

    assert len(body["data"]) == 2
    assert body["data"][0]["action"] == "temporary_suspension"
    assert body["data"][1]["action"] == "review_update"
    assert body["pagination"]["total_count"] == 2

    context.db.commit.assert_not_called()
