"""API tests for consolidated TalkBee referral endpoints."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import referrals
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app


BASE_URL = "/referrals"
VALID_CODE = "AB12345678"
HEADERS = {"Accept-Language": "en"}

REFERRAL_LINK = (
    "https://talkbee.app/referral"
    "?referral_code=AB12345678"
)


@pytest.fixture
def context(monkeypatch):
    db = MagicMock()

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    code = SimpleNamespace(
        user_id=user.id,
        referral_code=VALID_CODE,
        is_active=True,
    )

    other_code = SimpleNamespace(
        user_id=uuid4(),
        referral_code=VALID_CODE,
        is_active=True,
    )

    referral = SimpleNamespace(
        id=uuid4(),
        referrer_user_id=other_code.user_id,
        referred_user_id=user.id,
        referral_code=VALID_CODE,
        status="registered",
        created_at=datetime.now(timezone.utc),
        qualified_at=None,
    )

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

    validate_service = MagicMock(
        return_value=other_code
    )

    claim_service = MagicMock(
        return_value=referral
    )

    link_service = MagicMock(
        return_value=REFERRAL_LINK
    )

    monkeypatch.setattr(
        referrals,
        "get_user_code",
        code_service,
    )

    monkeypatch.setattr(
        referrals,
        "active_code",
        validate_service,
    )

    monkeypatch.setattr(
        referrals,
        "claim_referral",
        claim_service,
    )

    monkeypatch.setattr(
        referrals,
        "referral_link",
        link_service,
    )

    db.scalar.return_value = 0

    db.execute.return_value.all.return_value = []

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            code=code,
            other_code=other_code,
            referral=referral,
            code_service=code_service,
            validate_service=validate_service,
            claim_service=claim_service,
            link_service=link_service,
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

    assert response.json() == {
        "success": True,
        "data": {
            "referral_code": VALID_CODE,
            "referral_link": REFERRAL_LINK,
            "is_active": True,
        },
    }

    context.code_service.assert_called_once_with(
        context.db,
        context.user.id,
    )

    context.link_service.assert_called_once_with(
        VALID_CODE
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
    assert context.db.commit.call_count == 2


def test_inactive_referral_code_remains_inactive(context):
    context.code.is_active = False

    response = context.client.get(
        f"{BASE_URL}/me",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json()["data"]["is_active"] is False


# --------------------------------------------------
# Referral statistics
# --------------------------------------------------


def test_get_referral_statistics(context):
    context.db.scalar.side_effect = [5, 2, 100]

    response = context.client.get(
        f"{BASE_URL}/me/stats",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "data": {
            "total_referrals": 5,
            "successful_referrals": 2,
            "coins_earned": 100,
        },
    }

    assert context.db.scalar.call_count == 3

    context.db.commit.assert_not_called()


def test_empty_referral_statistics(context):
    context.db.scalar.side_effect = [0, 0, 0]

    response = context.client.get(
        f"{BASE_URL}/me/stats",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json()["data"] == {
        "total_referrals": 0,
        "successful_referrals": 0,
        "coins_earned": 0,
    }


# --------------------------------------------------
# Referral history
# --------------------------------------------------


def test_get_empty_referral_history(context):
    response = context.client.get(
        f"{BASE_URL}/history",
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "data": {
            "items": [],
            "total": 0,
            "page": 1,
            "limit": 20,
        },
    }

    context.db.scalar.assert_called_once()
    context.db.execute.assert_called_once()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    ("page", "limit"),
    [
        (1, 1),
        (2, 5),
        (1, 20),
        (3, 100),
    ],
)
def test_referral_history_custom_pagination(
    context,
    page,
    limit,
):
    response = context.client.get(
        f"{BASE_URL}/history",
        params={"page": page, "limit": limit},
        headers=HEADERS,
    )

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["page"] == page
    assert data["limit"] == limit

    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    ("page", "limit"),
    [
        (0, 20),
        (-1, 20),
        (1, 0),
        (1, -1),
        (1, 101),
        ("invalid", 20),
        (1, "invalid"),
    ],
)
def test_invalid_history_pagination(
    context,
    page,
    limit,
):
    response = context.client.get(
        f"{BASE_URL}/history",
        params={"page": page, "limit": limit},
        headers=HEADERS,
    )

    assert response.status_code == 422

    context.db.scalar.assert_not_called()
    context.db.execute.assert_not_called()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "role",
    ["referrer", "referred"],
)
@pytest.mark.parametrize(
    "rewarded",
    [True, False],
)
def test_referral_history_items(
    context,
    role,
    rewarded,
):
    referral = context.referral

    if role == "referrer":
        referral.referrer_user_id = context.user.id
        referral.referred_user_id = uuid4()

    reward = None

    if rewarded:
        referral.status = "rewarded"
        referral.qualified_at = datetime.now(
            timezone.utc
        )

        reward = SimpleNamespace(
            coins=100,
            wallet_transaction_id=uuid4(),
        )

    context.db.scalar.return_value = 1

    context.db.execute.return_value.all.return_value = [
        (referral, reward)
    ]

    response = context.client.get(
        f"{BASE_URL}/history",
        headers=HEADERS,
    )

    assert response.status_code == 200

    data = response.json()["data"]

    assert data["total"] == 1
    assert len(data["items"]) == 1

    item = data["items"][0]

    assert item["id"] == str(referral.id)
    assert item["role"] == role
    assert item["status"] == referral.status
    assert item["referral_code"] == VALID_CODE

    assert item["coins_earned"] == (
        100 if rewarded else 0
    )

    assert item["wallet_transaction_id"] == (
        str(reward.wallet_transaction_id)
        if rewarded else None
    )

    assert "email" not in item

    context.db.commit.assert_not_called()


# --------------------------------------------------
# Authenticated referral validation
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
        "data": {"valid": True},
    }

    context.validate_service.assert_called_once_with(
        context.db,
        VALID_CODE,
    )

    context.db.add.assert_not_called()
    context.db.flush.assert_not_called()
    context.db.commit.assert_not_called()
    context.claim_service.assert_not_called()


def test_validate_invalid_referral_code(context):
    context.validate_service.return_value = None

    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "data": {"valid": False},
    }

    context.db.commit.assert_not_called()


def test_validate_own_referral_code(context):
    context.validate_service.return_value = context.code

    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["data"]["valid"] is False

    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "code",
    [
        "ab12345678",
        " AB12345678 ",
        " ab12345678 ",
    ],
)
def test_validate_normalizes_referral_code(
    context,
    code,
):
    response = context.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": code},
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["data"]["valid"] is True

    context.validate_service.assert_called_once_with(
        context.db,
        VALID_CODE,
    )


# --------------------------------------------------
# Claim referral
# --------------------------------------------------


def test_claim_referral_success(context):
    response = context.client.post(
        f"{BASE_URL}/claim",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == 201

    body = response.json()

    assert body["success"] is True

    data = body["data"]

    assert data["id"] == str(context.referral.id)

    assert data["referrer_user_id"] == str(
        context.other_code.user_id
    )

    assert data["referred_user_id"] == str(
        context.user.id
    )

    assert data["referral_code"] == VALID_CODE
    assert data["status"] == "registered"
    assert data["created_at"] is not None
    assert data["qualified_at"] is None

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


def test_claim_normalizes_referral_code(context):
    response = context.client.post(
        f"{BASE_URL}/claim",
        json={"referral_code": " ab12345678 "},
        headers=HEADERS,
    )

    assert response.status_code == 201

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
    )


@pytest.mark.parametrize(
    ("status_code", "detail"),
    [
        (403, "Account is not eligible"),
        (404, "Invalid referral code"),
        (409, "Referral already claimed"),
        (422, "Self-referral is not allowed"),
    ],
)
def test_claim_business_error_rollback(
    context,
    status_code,
    detail,
):
    context.claim_service.side_effect = HTTPException(
        status_code=status_code,
        detail=detail,
    )

    response = context.client.post(
        f"{BASE_URL}/claim",
        json={"referral_code": VALID_CODE},
        headers=HEADERS,
    )

    assert response.status_code == status_code
    assert response.json()["detail"] == detail

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Input validation
# --------------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    ["/validate", "/claim"],
)
@pytest.mark.parametrize(
    "code",
    [
        "",
        "   ",
        "ABC123",
        "TB8K4M2XP",
        "ABCDEFGHIJK",
        "AB123@5678",
        None,
        1234567890,
    ],
)
def test_malformed_referral_code(
    context,
    endpoint,
    code,
):
    response = context.client.post(
        f"{BASE_URL}{endpoint}",
        json={"referral_code": code},
        headers=HEADERS,
    )

    assert response.status_code == 422

    context.validate_service.assert_not_called()
    context.claim_service.assert_not_called()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    "endpoint",
    ["/validate", "/claim"],
)
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {
            "referral_code": VALID_CODE,
            "coins": 10000,
        },
        {
            "referral_code": VALID_CODE,
            "status": "rewarded",
        },
        {
            "referral_code": VALID_CODE,
            "referrer_user_id": str(uuid4()),
        },
    ],
)
def test_invalid_request_fields(
    context,
    endpoint,
    payload,
):
    response = context.client.post(
        f"{BASE_URL}{endpoint}",
        json=payload,
        headers=HEADERS,
    )

    assert response.status_code == 422

    context.validate_service.assert_not_called()
    context.claim_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Database errors and transaction rollback
# --------------------------------------------------


@pytest.mark.parametrize(
    ("method", "endpoint", "failure_target"),
    [
        ("GET", "/me", "code_service"),
        ("GET", "/me/stats", "scalar"),
        ("GET", "/history", "execute"),
        ("POST", "/validate", "validate_service"),
        ("POST", "/claim", "claim_service"),
    ],
)
def test_database_error_handling(
    context,
    method,
    endpoint,
    failure_target,
):
    if failure_target in {"scalar", "execute"}:
        target = getattr(context.db, failure_target)
    else:
        target = getattr(context, failure_target)

    target.side_effect = SQLAlchemyError(
        "Sensitive internal database error"
    )

    kwargs = {"headers": HEADERS}

    if method == "POST":
        kwargs["json"] = {
            "referral_code": VALID_CODE
        }

    response = context.client.request(
        method,
        f"{BASE_URL}{endpoint}",
        **kwargs,
    )

    assert response.status_code == 503

    assert response.json()["detail"] == (
        "Referral storage is temporarily unavailable"
    )

    assert "Sensitive internal database error" not in (
        response.text
    )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("GET", "/me"),
        ("POST", "/claim"),
    ],
)
def test_commit_failure_rolls_back(
    context,
    method,
    endpoint,
):
    context.db.commit.side_effect = SQLAlchemyError(
        "Commit failed"
    )

    kwargs = {"headers": HEADERS}

    if method == "POST":
        kwargs["json"] = {
            "referral_code": VALID_CODE
        }

    response = context.client.request(
        method,
        f"{BASE_URL}{endpoint}",
        **kwargs,
    )

    assert response.status_code == 503

    context.db.commit.assert_called_once()
    context.db.rollback.assert_called_once()


# --------------------------------------------------
# Authentication
# --------------------------------------------------


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("GET", "/me"),
        ("GET", "/me/stats"),
        ("GET", "/history"),
        ("POST", "/validate"),
        ("POST", "/claim"),
    ],
)
def test_all_referral_endpoints_require_authentication(
    context,
    monkeypatch,
    method,
    endpoint,
):
    monkeypatch.delitem(
        app.dependency_overrides,
        get_current_user,
    )

    kwargs = {"headers": HEADERS}

    if method == "POST":
        kwargs["json"] = {
            "referral_code": VALID_CODE
        }

    response = context.client.request(
        method,
        f"{BASE_URL}{endpoint}",
        **kwargs,
    )

    assert response.status_code == 401

    context.code_service.assert_not_called()
    context.validate_service.assert_not_called()
    context.claim_service.assert_not_called()
    context.db.commit.assert_not_called()