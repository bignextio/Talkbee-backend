
"""API tests for authenticated user and host reporting."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import reports
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language
from app.core.security import create_access_token
from app.schemas.user_report import (
    ReportListItem,
    ReportedAccountData,
    ReportPagination,
)
from app.services.report_rate_limit_service import (
    get_report_rate_limit_key,
)


BASE_URL = "/api/v1/reports"


@pytest.fixture
def context(monkeypatch):
    db = MagicMock()
    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
        suspended_until=None,
        role="user",
        is_deletion_requested=False,
        deletion_requested_at=None,
        scheduled_deletion_at=None,
        deleted_at=None,
        tokens_invalidated_at=None,
    )

    reported_user = SimpleNamespace(
        id=uuid4(),
        name="Reported Account",
        is_active=True,
        suspended_until=None,
        role="user",
        is_deletion_requested=False,
        deletion_requested_at=None,
        scheduled_deletion_at=None,
        deleted_at=None,
        tokens_invalidated_at=None,
    )
    now = datetime.now(timezone.utc)

    report = SimpleNamespace(
        id=uuid4(),
        status="pending",
        created_at=now,
    )

    db.get.side_effect = (
        lambda model, user_id:
        user if user_id == user.id else None
    )

    redis_client = AsyncMock()
    redis_client.eval.return_value = [1, 3600]

    create_service = MagicMock(return_value=report)

    history_service = MagicMock(
        return_value=(
            [],
            ReportPagination(
                page=1,
                limit=20,
                total_count=0,
                total_pages=0,
            ),
        )
    )

    monkeypatch.setattr(
        reports,
        "create_report",
        create_service,
    )

    monkeypatch.setattr(
        reports,
        "get_my_reports",
        history_service,
    )

    test_app = FastAPI()
    test_app.include_router(reports.router)

    test_app.state.redis = redis_client

    test_app.dependency_overrides[get_db] = lambda: db

    test_app.dependency_overrides[
        get_request_language
    ] = lambda: "en"

    headers = {
        "Authorization": (
            f"Bearer {create_access_token(user.id)}"
        ),
        "Accept-Language": "en",
    }

    payload = {
        "reported_user_id": str(reported_user.id),
        "reason": "harassment",
        "description": "Inappropriate conduct during a call.",
    }

    with TestClient(test_app) as client:
        yield SimpleNamespace(
            app=test_app,
            client=client,
            db=db,
            user=user,
            reported_user=reported_user,
            report=report,
            redis=redis_client,
            create_service=create_service,
            history_service=history_service,
            headers=headers,
            payload=payload,
            now=now,
        )


# --------------------------------------------------
# Report creation
# --------------------------------------------------


def test_submit_report_success(context):
    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 201, response.text

    body = response.json()

    assert body["success"] is True
    assert body["data"]["id"] == str(context.report.id)
    assert body["data"]["status"] == "pending"
    assert body["data"]["created_at"]

    context.create_service.assert_called_once()

    arguments = context.create_service.call_args.kwargs

    assert arguments["db"] is context.db
    assert arguments["reporter_id"] == context.user.id
    assert (
        arguments["payload"].reported_user_id
        == context.reported_user.id
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


@pytest.mark.parametrize("include_call", [True, False])
def test_submit_report_optional_call_id(
    context,
    include_call,
):
    payload = context.payload.copy()

    call_id = uuid4() if include_call else None

    if include_call:
        payload["call_id"] = str(call_id)

    response = context.client.post(
        BASE_URL,
        json=payload,
        headers=context.headers,
    )

    assert response.status_code == 201

    submitted = (
        context.create_service.call_args.kwargs["payload"]
    )

    assert submitted.call_id == call_id


# --------------------------------------------------
# Authentication
# --------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", BASE_URL),
        ("GET", f"{BASE_URL}/my"),
    ],
)
def test_authentication_required(context, method, path):
    response = context.client.request(
        method,
        path,
        json=context.payload if method == "POST" else None,
    )

    assert response.status_code == 401

    context.create_service.assert_not_called()
    context.history_service.assert_not_called()
    context.redis.eval.assert_not_awaited()


def test_invalid_access_token(context):
    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers={
            "Authorization": "Bearer invalid-token"
        },
    )

    assert response.status_code == 401

    context.create_service.assert_not_called()
    context.redis.eval.assert_not_awaited()


def test_unknown_authenticated_user(context):
    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers={
            "Authorization": (
                f"Bearer {create_access_token(uuid4())}"
            )
        },
    )

    assert response.status_code == 401

    context.create_service.assert_not_called()
    context.redis.eval.assert_not_awaited()


def test_inactive_account(context):
    context.user.is_active = False

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 403

    context.create_service.assert_not_called()
    context.redis.eval.assert_not_awaited()


# --------------------------------------------------
# Request validation
# --------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": "invalid_reason"},
        {"reported_user_id": "invalid-uuid"},
        {"call_id": "invalid-uuid"},
        {"description": "x" * 5001},
        {"status": "resolved"},
        {"reporter_id": str(uuid4())},
        {"admin_notes": "Unauthorized notes"},
    ],
)
def test_invalid_report_payload(context, changes):
    payload = {
        **context.payload,
        **changes,
    }

    response = context.client.post(
        BASE_URL,
        json=payload,
        headers=context.headers,
    )

    assert response.status_code == 422

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Business validation error handling
# --------------------------------------------------


@pytest.mark.parametrize(
    "status_code,message_key",
    [
        (422, "reports.self_report_not_allowed"),
        (404, "reports.reported_user_not_found"),
        (404, "reports.call_not_found"),
        (403, "reports.invalid_call_participants"),
    ],
)
def test_report_service_validation_errors(
    context,
    status_code,
    message_key,
):
    context.create_service.side_effect = (
        LocalizedHTTPException(
            status_code=status_code,
            message_key=message_key,
        )
    )

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == status_code

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Redis rate limiting
# --------------------------------------------------


def test_rate_limiter_uses_authenticated_user(context):
    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 201

    context.redis.eval.assert_awaited_once()

    arguments = context.redis.eval.call_args.args

    assert arguments[2] == get_report_rate_limit_key(
        context.user.id
    )


def test_rate_limit_exceeded(context):
    context.redis.eval.return_value = [0, 1800]

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1800"

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_sixth_submission_is_rejected(context):
    context.redis.eval.side_effect = [
        [1, 3600],
        [1, 3599],
        [1, 3598],
        [1, 3597],
        [1, 3596],
        [0, 3595],
    ]

    for _ in range(5):
        response = context.client.post(
            BASE_URL,
            json=context.payload,
            headers=context.headers,
        )

        assert response.status_code == 201

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "3595"

    assert context.create_service.call_count == 5
    assert context.db.commit.call_count == 5
    assert context.redis.eval.await_count == 6


def test_redis_unavailable(context):
    context.redis.eval.side_effect = RedisError(
        "Redis unavailable"
    )

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 503

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_redis_client_missing(context):
    del context.app.state.redis

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 503

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Database error handling
# --------------------------------------------------


def test_report_creation_database_failure(context):
    context.create_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


def test_report_commit_failure(context):
    context.db.commit.side_effect = SQLAlchemyError(
        "Commit failed"
    )

    response = context.client.post(
        BASE_URL,
        json=context.payload,
        headers=context.headers,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()


# --------------------------------------------------
# Report history
# --------------------------------------------------


def test_get_empty_report_history(context):
    response = context.client.get(
        f"{BASE_URL}/my",
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["data"] == []

    assert body["pagination"] == {
        "page": 1,
        "limit": 20,
        "total_count": 0,
        "total_pages": 0,
    }

    context.history_service.assert_called_once_with(
        db=context.db,
        reporter_id=context.user.id,
        page=1,
        limit=20,
    )

    context.redis.eval.assert_not_awaited()
    context.db.commit.assert_not_called()


def test_report_history_pagination(context):
    context.history_service.return_value = (
        [],
        ReportPagination(
            page=2,
            limit=10,
            total_count=15,
            total_pages=2,
        ),
    )

    response = context.client.get(
        f"{BASE_URL}/my?page=2&limit=10",
        headers=context.headers,
    )

    assert response.status_code == 200

    assert response.json()["pagination"] == {
        "page": 2,
        "limit": 10,
        "total_count": 15,
        "total_pages": 2,
    }

    context.history_service.assert_called_once_with(
        db=context.db,
        reporter_id=context.user.id,
        page=2,
        limit=10,
    )


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page=-1",
        "limit=0",
        "limit=101",
        "page=invalid",
    ],
)
def test_invalid_history_pagination(context, query):
    response = context.client.get(
        f"{BASE_URL}/my?{query}",
        headers=context.headers,
    )

    assert response.status_code == 422

    context.history_service.assert_not_called()


def test_history_uses_authenticated_account(context):
    response = context.client.get(
        f"{BASE_URL}/my?reporter_id={uuid4()}",
        headers=context.headers,
    )

    assert response.status_code == 200

    arguments = context.history_service.call_args.kwargs

    assert arguments["reporter_id"] == context.user.id


def test_report_history_excludes_private_fields(context):
    item = ReportListItem(
        id=context.report.id,
        reported_user=ReportedAccountData(
            id=context.reported_user.id,
            name=context.reported_user.name,
            profile_picture=None,
        ),
        call_id=None,
        reason="harassment",
        description="Reported incident",
        status="pending",
        created_at=context.now,
        updated_at=context.now,
    )

    context.history_service.return_value = (
        [item],
        ReportPagination(
            page=1,
            limit=20,
            total_count=1,
            total_pages=1,
        ),
    )

    response = context.client.get(
        f"{BASE_URL}/my",
        headers=context.headers,
    )

    assert response.status_code == 200

    report = response.json()["data"][0]

    assert set(report) == {
        "id",
        "reported_user",
        "call_id",
        "reason",
        "description",
        "status",
        "created_at",
        "updated_at",
    }

    assert set(report["reported_user"]) == {
        "id",
        "name",
        "profile_picture",
    }


def test_history_available_when_redis_unavailable(context):
    del context.app.state.redis

    response = context.client.get(
        f"{BASE_URL}/my",
        headers=context.headers,
    )

    assert response.status_code == 200

    context.history_service.assert_called_once()


def test_history_database_failure(context):
    context.history_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = context.client.get(
        f"{BASE_URL}/my",
        headers=context.headers,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()


# --------------------------------------------------
# OpenAPI documentation
# --------------------------------------------------


def test_rate_limit_documented_in_openapi(context):
    operation = context.app.openapi()["paths"][
        BASE_URL
    ]["post"]

    assert "429" in operation["responses"]

    assert "Retry-After" in (
        operation["responses"]["429"]["headers"]
    )
