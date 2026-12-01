
"""BIGNEXT-52: Referral management API endpoint tests."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.main import app
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.api.routes import referrals
from app.services.referral_service import (
    InvalidReferralCodeError,
    ReferralUserNotFoundError,
    ReferralUserInactiveError,
    ReferralCodeGenerationError,
)


BASE_URL = "/api/v1/referrals"
VALID_CODE = "TB8K4M2XP"
HEADERS = {"Accept-Language": "en"}


@pytest.fixture
def context(monkeypatch):
    db = MagicMock()

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    code = SimpleNamespace(
        referral_code=VALID_CODE,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )

    stats = {
        "total_referrals": 5,
        "successful_referrals": 2,
        "total_coins_earned": 100,
    }

    history = {
        "items": [],
        "total": 0,
        "page": 1,
        "limit": 20,
    }

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: user,
    )

    code_service = MagicMock(return_value=code)
    stats_service = MagicMock(return_value=stats)
    history_service = MagicMock(return_value=history)
    validate_service = MagicMock(return_value=code)

    monkeypatch.setattr(
        referrals,
        "get_or_create_referral_code",
        code_service,
    )

    monkeypatch.setattr(
        referrals,
        "get_referral_stats",
        stats_service,
    )

    monkeypatch.setattr(
        referrals,
        "get_referral_history",
        history_service,
    )

    monkeypatch.setattr(
        referrals,
        "validate_referral_code",
        validate_service,
    )

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            code=code,
            stats=stats,
            history=history,
            code_service=code_service,
            stats_service=stats_service,
            history_service=history_service,
            validate_service=validate_service,
        )
    finally:
        client.close()


# --------------------------------------------------
# Personal referral code
# --------------------------------------------------


def test_get_personal_referral_code(context):
    response = context.client.get(
        f"{BASE_URL}/me",
        headers=HEADERS,
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["message"] == (
        "Referral code retrieved successfully"
    )

    data = body["data"]

    assert data["referral_code"] == VALID_CODE
    assert data["referral_link"] is None
    assert data["is_active"] is True
    assert data["created_at"] is not None

    context.code_service.assert_called_once_with(
        context.db,
        context.user.id,
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


def test_repeated_request_returns_same_code(context):
    first = context.client.get(
        f"{BASE_URL}/me",
        headers=HEADERS,
    )

    second = context.client.get(
        f"{BASE_URL}/me",
        headers=HEADERS,
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()

    assert context.code_service.call_count == 2


@pytest.mark.parametrize(
    "error_class, expected_status",
    [
        (ReferralUserNotFoundError, 404),
        (ReferralUserInactiveError, 403),
        (ReferralCodeGenerationError, 503),
        (SQLAlchemyError, 503),
    ],
)
def test_referral_code_error_handling(
    context,
    error_class,
    expected_status,
):
    context.code_service.side_effect = error_class(
        "Simulated referral error"
    )

    response = context.client.get(
        f"{BASE_URL}/me",
        headers=HEADERS,
    )

    assert response.status_code == expected_status
    assert "detail" in response.json()

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Referral statistics
# --------------------------------------------------


def test_get_referral_statistics(context):
    response = context.client.get(
        f"{BASE_URL}/me/stats",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "message": (
            "Referral statistics retrieved successfully"
        ),
        "data": context.stats,
    }

    context.stats_service.assert_called_once_with(
        context.db,
        context.user.id,
    )

    context.db.commit.assert_not_called()


def test_referral_statistics_database_error(context):
    context.stats_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = context.client.get(
        f"{BASE_URL}/me/stats",
        headers=HEADERS,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Referral history
# --------------------------------------------------


def test_get_referral_history(context):
    response = context.client.get(
        f"{BASE_URL}/history",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "message": (
            "Referral history retrieved successfully"
        ),
        "data": context.history,
    }

    context.history_service.assert_called_once_with(
        context.db,
        context.user.id,
        page=1,
        limit=20,
    )

    context.db.commit.assert_not_called()


def test_referral_history_custom_pagination(context):
    context.history_service.return_value = {
        "items": [],
        "total": 0,
        "page": 2,
        "limit": 5,
    }

    response = context.client.get(
        f"{BASE_URL}/history?page=2&limit=5",
        headers=HEADERS,
    )

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["page"] == 2
    assert data["limit"] == 5

    context.history_service.assert_called_once_with(
        context.db,
        context.user.id,
        page=2,
        limit=5,
    )


@pytest.mark.parametrize(
    "page, limit",
    [
        (0, 20),
        (-1, 20),
        (1, 0),
        (1, 101),
    ],
)
def test_invalid_history_pagination(
    context,
    page,
    limit,
):
    response = context.client.get(
        f"{BASE_URL}/history?page={page}&limit={limit}",
        headers=HEADERS,
    )

    assert response.status_code == 422

    context.history_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_referral_history_database_error(context):
    context.history_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = context.client.get(
        f"{BASE_URL}/history",
        headers=HEADERS,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Public referral code validation
# --------------------------------------------------


def test_validate_referral_code(context):
    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "message": "Referral code is valid",
        "data": {
            "referral_code": VALID_CODE,
            "is_valid": True,
        },
    }

    context.validate_service.assert_called_once_with(
        context.db,
        VALID_CODE,
    )

    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()


def test_validate_invalid_referral_code(context):
    context.validate_service.side_effect = (
        InvalidReferralCodeError("Invalid referral code")
    )

    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "message": "Referral code is invalid",
        "data": {
            "referral_code": VALID_CODE,
            "is_valid": False,
        },
    }

    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "code",
    [
        "tb8k4m2xp",
        " TB8K4M2XP ",
        " tb8k4m2xp ",
    ],
)
def test_validate_normalizes_referral_code(context, code):
    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": code},
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json()["data"]["referral_code"] == (
        VALID_CODE
    )

    context.validate_service.assert_called_once_with(
        context.db,
        VALID_CODE,
    )


@pytest.mark.parametrize(
    "code",
    [
        "",
        "ABC123",
        "TB123",
        "TB0000000",
        None,
    ],
)
def test_validate_rejects_malformed_code(context, code):
    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": code},
        headers=HEADERS,
    )

    assert response.status_code == 422

    context.validate_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_referral_validation_database_error(context):
    context.validate_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 503

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Authentication
# --------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        "/me",
        "/me/stats",
        "/history",
    ],
)
def test_protected_endpoints_require_authentication(
    context,
    monkeypatch,
    endpoint,
):
    monkeypatch.delitem(
        app.dependency_overrides,
        get_current_user,
    )

    response = context.client.get(
        f"{BASE_URL}{endpoint}",
        headers=HEADERS,
    )

    assert response.status_code == 401

    context.code_service.assert_not_called()
    context.stats_service.assert_not_called()
    context.history_service.assert_not_called()
    context.db.commit.assert_not_called()


def test_validation_does_not_require_authentication(
    context,
    monkeypatch,
):
    monkeypatch.delitem(
        app.dependency_overrides,
        get_current_user,
    )

    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["data"]["is_valid"] is True

    context.db.commit.assert_not_called()
