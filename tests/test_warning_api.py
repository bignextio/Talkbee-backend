"""API tests for authenticated account warnings."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import warnings
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import (
    get_request_language,
    translate,
)
from app.core.security import create_access_token
from app.models.user import User
from app.schemas.warning import WarningData


BASE_URL = "/api/v1/warnings/me"

LANGUAGES = ("en", "ml", "hi", "kn", "ta", "te")

MESSAGE_KEY = "notification.moderation_warning"

ENGLISH_MESSAGE = (
    "You have received a warning for violating "
    "Emotalker community guidelines."
)


# ---------------------------------------------------------
# Fixtures
# ---------------------------------------------------------


@pytest.fixture
def context(monkeypatch):
    now = datetime.now(timezone.utc)

    user = User(
        id=uuid4(),
        email="warning-test@example.com",
        role="user",
        is_active=True,
        suspended_until=None,
    )

    db = MagicMock()

    db.get.side_effect = (
        lambda model, user_id, **kwargs:
        user if model is User and user_id == user.id
        else None
    )

    warning = WarningData(
        id=uuid4(),
        message=ENGLISH_MESSAGE,
        created_at=now,
    )

    warning_service = MagicMock(
        return_value=([warning], 1)
    )

    monkeypatch.setattr(
        warnings,
        "get_my_warnings",
        warning_service,
    )

    app = FastAPI()

    app.include_router(warnings.router)

    app.dependency_overrides[get_db] = lambda: db

    app.dependency_overrides[
        get_request_language
    ] = lambda: "en"

    headers = {
        "Authorization": (
            f"Bearer {create_access_token(user.id)}"
        ),
        "Accept-Language": "en",
    }

    with TestClient(app) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            db=db,
            user=user,
            warning=warning,
            headers=headers,
            warning_service=warning_service,
        )

    app.dependency_overrides.clear()


def assert_service_not_called(context):
    context.warning_service.assert_not_called()
    context.db.commit.assert_not_called()


# ---------------------------------------------------------
# Successful warning retrieval
# ---------------------------------------------------------


def test_get_my_warnings_success(context):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert body["message"] == translate(
        "warnings.list_success",
        "en",
    )

    assert len(body["data"]) == 1

    assert body["data"][0] == (
        context.warning.model_dump(mode="json")
    )

    assert body["pagination"] == {
        "page": 1,
        "limit": 20,
        "total_count": 1,
        "total_pages": 1,
    }

    context.warning_service.assert_called_once_with(
        db=context.db,
        user_id=context.user.id,
        language="en",
        page=1,
        limit=20,
    )

    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()


def test_get_my_warnings_empty(context):
    context.warning_service.return_value = ([], 0)

    response = context.client.get(
        BASE_URL,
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


def test_get_multiple_warnings(context):
    records = [
        WarningData(
            id=uuid4(),
            message=ENGLISH_MESSAGE,
            created_at=datetime.now(timezone.utc),
        )
        for _ in range(3)
    ]

    context.warning_service.return_value = (
        records,
        3,
    )

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert len(body["data"]) == 3

    assert body["data"] == [
        record.model_dump(mode="json")
        for record in records
    ]

    assert body["pagination"]["total_count"] == 3


def test_active_admin_can_retrieve_own_warnings(context):
    context.user.role = "admin"

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    assert (
        context.warning_service.call_args.kwargs["user_id"]
        == context.user.id
    )


# ---------------------------------------------------------
# Authentication and account restrictions
# ---------------------------------------------------------


def test_warning_api_requires_authentication(context):
    response = context.client.get(BASE_URL)

    assert response.status_code == 401

    assert_service_not_called(context)


def test_warning_api_rejects_invalid_token(context):
    response = context.client.get(
        BASE_URL,
        headers={
            "Authorization": "Bearer invalid-token"
        },
    )

    assert response.status_code == 401

    assert_service_not_called(context)


def test_warning_api_rejects_unknown_user(context):
    headers = {
        "Authorization": (
            f"Bearer {create_access_token(uuid4())}"
        ),
    }

    response = context.client.get(
        BASE_URL,
        headers=headers,
    )

    assert response.status_code == 401

    assert_service_not_called(context)


def test_inactive_user_cannot_retrieve_warnings(context):
    context.user.is_active = False

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 403

    assert_service_not_called(context)


def test_suspended_user_cannot_retrieve_warnings(context):
    context.user.suspended_until = (
        datetime.now(timezone.utc)
        + timedelta(days=1)
    )

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 403

    assert_service_not_called(context)


def test_expired_suspension_allows_warning_retrieval(
    context,
):
    context.user.suspended_until = (
        datetime.now(timezone.utc)
        - timedelta(days=1)
    )

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    context.warning_service.assert_called_once()


# ---------------------------------------------------------
# Account ownership and privacy
# ---------------------------------------------------------


def test_warning_api_uses_authenticated_user_id(context):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    assert (
        context.warning_service.call_args.kwargs["user_id"]
        == context.user.id
    )


def test_query_parameter_cannot_override_warning_owner(
    context,
):
    unrelated_user_id = uuid4()

    response = context.client.get(
        BASE_URL,
        params={
            "user_id": str(unrelated_user_id),
            "reported_user_id": str(unrelated_user_id),
        },
        headers=context.headers,
    )

    assert response.status_code == 200

    assert (
        context.warning_service.call_args.kwargs["user_id"]
        == context.user.id
    )

    assert (
        context.warning_service.call_args.kwargs["user_id"]
        != unrelated_user_id
    )


def test_warning_api_excludes_confidential_information(
    context,
):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert set(body.keys()) == {
        "success",
        "message",
        "data",
        "pagination",
    }

    warning = body["data"][0]

    assert set(warning.keys()) == {
        "id",
        "message",
        "created_at",
    }

    confidential_fields = {
        "report_id",
        "reporter_id",
        "reporter",
        "admin_id",
        "admin_notes",
        "reviewed_by",
        "reason",
        "description",
        "reported_user_id",
        "previous_status",
        "new_status",
        "previous_is_active",
        "new_is_active",
    }

    assert confidential_fields.isdisjoint(
        warning.keys()
    )


# ---------------------------------------------------------
# Pagination
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "page,limit,total_count,total_pages",
    [
        (1, 20, 45, 3),
        (2, 20, 45, 3),
        (3, 10, 45, 5),
        (1, 100, 101, 2),
        (1, 1, 5, 5),
        (1, 20, 0, 0),
    ],
)
def test_warning_api_pagination(
    context,
    page,
    limit,
    total_count,
    total_pages,
):
    context.warning_service.return_value = (
        [],
        total_count,
    )

    response = context.client.get(
        BASE_URL,
        params={
            "page": page,
            "limit": limit,
        },
        headers=context.headers,
    )

    assert response.status_code == 200

    assert response.json()["pagination"] == {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "total_pages": total_pages,
    }

    context.warning_service.assert_called_once_with(
        db=context.db,
        user_id=context.user.id,
        language="en",
        page=page,
        limit=limit,
    )


def test_warning_api_page_beyond_available_records(
    context,
):
    context.warning_service.return_value = ([], 5)

    response = context.client.get(
        BASE_URL,
        params={
            "page": 10,
            "limit": 20,
        },
        headers=context.headers,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["data"] == []

    assert body["pagination"] == {
        "page": 10,
        "limit": 20,
        "total_count": 5,
        "total_pages": 1,
    }


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page": -1},
        {"page": "invalid"},
        {"page": "1.5"},
        {"limit": 0},
        {"limit": -1},
        {"limit": 101},
        {"limit": 1000},
        {"limit": "invalid"},
        {"limit": "1.5"},
    ],
)
def test_warning_api_invalid_pagination(
    context,
    params,
):
    response = context.client.get(
        BASE_URL,
        params=params,
        headers=context.headers,
    )

    assert response.status_code == 422

    assert_service_not_called(context)


# ---------------------------------------------------------
# Localization
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_warning_api_localization(
    context,
    language,
):
    context.app.dependency_overrides[
        get_request_language
    ] = lambda: language

    localized_warning = WarningData(
        id=context.warning.id,
        message=translate(MESSAGE_KEY, language),
        created_at=context.warning.created_at,
    )

    context.warning_service.return_value = (
        [localized_warning],
        1,
    )

    response = context.client.get(
        BASE_URL,
        headers={
            **context.headers,
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    body = response.json()

    assert body["message"] == translate(
        "warnings.list_success",
        language,
    )

    assert body["message"] != "warnings.list_success"

    assert body["data"][0]["message"] == translate(
        MESSAGE_KEY,
        language,
    )

    if language != "en":
        assert (
            body["data"][0]["message"]
            != ENGLISH_MESSAGE
        )

    context.warning_service.assert_called_once_with(
        db=context.db,
        user_id=context.user.id,
        language=language,
        page=1,
        limit=20,
    )


# ---------------------------------------------------------
# Database failure and transaction handling
# ---------------------------------------------------------


def test_warning_api_database_failure(context):
    context.warning_service.side_effect = SQLAlchemyError(
        "Confidential database failure"
    )

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 503

    assert (
        "Confidential database failure"
        not in response.text
    )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


def test_warning_api_localized_exception_propagates(
    context,
):
    context.warning_service.side_effect = (
        LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_pagination",
        )
    )

    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 422

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


def test_warning_api_does_not_commit_transaction(
    context,
):
    response = context.client.get(
        BASE_URL,
        headers=context.headers,
    )

    assert response.status_code == 200

    context.db.add.assert_not_called()
    context.db.delete.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.db.rollback.assert_not_called()


# ---------------------------------------------------------
# OpenAPI documentation
# ---------------------------------------------------------


def test_warning_endpoint_registered_in_openapi(context):
    schema = context.app.openapi()

    assert BASE_URL in schema["paths"]

    endpoint = schema["paths"][BASE_URL]["get"]

    assert "Warnings" in endpoint["tags"]

    assert {
        "200",
        "401",
        "403",
        "422",
        "503",
    }.issubset(endpoint["responses"].keys())

    parameters = {
        parameter["name"]: parameter
        for parameter in endpoint["parameters"]
    }

    assert parameters["page"]["schema"]["default"] == 1

    assert parameters["limit"]["schema"]["default"] == 20

    assert parameters["limit"]["schema"]["maximum"] == 100