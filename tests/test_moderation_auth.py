"""Tests for BIGNEXT-35 administrator authorization and suspension."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.dependencies import (
    get_authenticated_user,
    get_current_admin,
    get_current_user,
)
from app.core.security import create_access_token
from app.models.user import User


@pytest.fixture
def auth_context():
    user = User(
        id=uuid4(),
        email="moderation-test@example.com",
        is_active=True,
        role="user",
        suspended_until=None,
    )

    db = MagicMock()

    db.get.side_effect = (
        lambda model, user_id:
        user if model is User and user_id == user.id else None
    )

    app = FastAPI()

    app.dependency_overrides[get_db] = lambda: db

    @app.get("/protected")
    def protected_route(
        current_user: User = Depends(get_current_user),
    ):
        return {"user_id": str(current_user.id)}

    @app.get("/admin")
    def admin_route(
        current_admin: User = Depends(get_current_admin),
    ):
        return {"admin_id": str(current_admin.id)}

    @app.get("/authenticated")
    def authenticated_route(
        current_user: User | None = Depends(
            get_authenticated_user
        ),
    ):
        return {
            "user_id": (
                str(current_user.id)
                if current_user is not None
                else None
            )
        }

    token = create_access_token(user.id)

    headers = {
        "Authorization": f"Bearer {token}",
    }

    with TestClient(app) as client:
        yield client, user, db, headers

    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "path",
    ["/protected", "/admin", "/authenticated"],
)
def test_missing_token_returns_401(auth_context, path):
    client, user, db, headers = auth_context

    response = client.get(path)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "path",
    ["/protected", "/admin", "/authenticated"],
)
def test_invalid_token_returns_401(auth_context, path):
    client, user, db, headers = auth_context

    response = client.get(
        path,
        headers={"Authorization": "Bearer invalid-token"},
    )

    assert response.status_code == 401


def test_active_user_can_access_protected_api(auth_context):
    client, user, db, headers = auth_context

    response = client.get("/protected", headers=headers)

    assert response.status_code == 200
    assert response.json()["user_id"] == str(user.id)


def test_normal_user_cannot_access_admin_api(auth_context):
    client, user, db, headers = auth_context

    response = client.get("/admin", headers=headers)

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "Administrator access is required"
    )


def test_admin_can_access_admin_api(auth_context):
    client, user, db, headers = auth_context

    user.role = "admin"

    response = client.get("/admin", headers=headers)

    assert response.status_code == 200
    assert response.json()["admin_id"] == str(user.id)


def test_admin_can_access_protected_api(auth_context):
    client, user, db, headers = auth_context

    user.role = "admin"

    response = client.get("/protected", headers=headers)

    assert response.status_code == 200


@pytest.mark.parametrize("role", ["user", "admin"])
@pytest.mark.parametrize(
    "path",
    ["/protected", "/admin", "/authenticated"],
)
def test_suspended_account_is_denied(
    auth_context,
    role,
    path,
):
    client, user, db, headers = auth_context

    user.role = role
    user.suspended_until = (
        datetime.now(timezone.utc) + timedelta(days=7)
    )

    response = client.get(path, headers=headers)

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "This Emotalker account is temporarily suspended"
    )


@pytest.mark.parametrize("role", ["user", "admin"])
@pytest.mark.parametrize("path", ["/protected", "/admin"])
def test_inactive_account_is_denied(
    auth_context,
    role,
    path,
):
    client, user, db, headers = auth_context

    user.role = role
    user.is_active = False

    response = client.get(path, headers=headers)

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "This TalkBee account is inactive"
    )


@pytest.mark.parametrize(
    "role, path, expected",
    [
        ("user", "/protected", 200),
        ("user", "/admin", 403),
        ("admin", "/protected", 200),
        ("admin", "/admin", 200),
        ("user", "/authenticated", 200),
        ("admin", "/authenticated", 200),
    ],
)
def test_expired_suspension(
    auth_context,
    role,
    path,
    expected,
):
    client, user, db, headers = auth_context

    user.role = role
    user.suspended_until = (
        datetime.now(timezone.utc) - timedelta(days=1)
    )

    response = client.get(path, headers=headers)

    assert response.status_code == expected


@pytest.mark.parametrize("path", ["/protected", "/admin"])
def test_missing_database_user_returns_401(
    auth_context,
    path,
):
    client, user, db, headers = auth_context

    db.get.side_effect = None
    db.get.return_value = None

    response = client.get(path, headers=headers)

    assert response.status_code == 401


def test_authenticated_user_preserves_missing_user_behavior(
    auth_context,
):
    client, user, db, headers = auth_context

    db.get.side_effect = None
    db.get.return_value = None

    response = client.get(
        "/authenticated",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["user_id"] is None


def test_authenticated_user_preserves_inactive_behavior(
    auth_context,
):
    client, user, db, headers = auth_context

    user.is_active = False

    response = client.get(
        "/authenticated",
        headers=headers,
    )

    assert response.status_code == 200


def test_expired_suspension_does_not_restore_inactive_admin(
    auth_context,
):
    client, user, db, headers = auth_context

    user.role = "admin"
    user.is_active = False
    user.suspended_until = (
        datetime.now(timezone.utc) - timedelta(days=1)
    )

    response = client.get("/admin", headers=headers)

    assert response.status_code == 403


def test_role_change_is_enforced_with_existing_token(
    auth_context,
):
    client, user, db, headers = auth_context

    user.role = "admin"

    assert client.get(
        "/admin",
        headers=headers,
    ).status_code == 200

    user.role = "user"

    assert client.get(
        "/admin",
        headers=headers,
    ).status_code == 403


def test_suspension_is_enforced_with_existing_token(
    auth_context,
):
    client, user, db, headers = auth_context

    assert client.get(
        "/protected",
        headers=headers,
    ).status_code == 200

    user.suspended_until = (
        datetime.now(timezone.utc) + timedelta(days=1)
    )

    assert client.get(
        "/protected",
        headers=headers,
    ).status_code == 403


def test_unknown_role_cannot_access_admin_api(auth_context):
    client, user, db, headers = auth_context

    user.role = "unknown"

    response = client.get("/admin", headers=headers)

    assert response.status_code == 403