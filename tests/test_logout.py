
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.database import get_db
from app.main import app


def test_logout_success():
    db = MagicMock()
    token_id = uuid4()

    app.dependency_overrides[get_db] = lambda: db

    try:
        with patch(
            "app.api.routes.auth.decode_refresh_token",
            return_value=(uuid4(), str(token_id)),
        ), patch(
            "app.api.routes.auth.revoke_refresh_token",
            return_value=True,
        ) as revoke:

            client = TestClient(app)

            response = client.post(
                "/api/v1/auth/logout",
                json={"refresh_token": "test-refresh-token"},
            )

        assert response.status_code == 200
        assert response.json() == {
            "message": "Logged out successfully"
        }

        revoke.assert_called_once_with(
            db, token_id, "test-refresh-token"
        )
        db.commit.assert_called_once()

    finally:
        app.dependency_overrides.clear()


def test_logout_revoked_token():
    db = MagicMock()

    app.dependency_overrides[get_db] = lambda: db

    try:
        with patch(
            "app.api.routes.auth.decode_refresh_token",
            return_value=(uuid4(), str(uuid4())),
        ), patch(
            "app.api.routes.auth.revoke_refresh_token",
            return_value=False,
        ):

            client = TestClient(app)

            response = client.post(
                "/api/v1/auth/logout",
                json={"refresh_token": "revoked-token"},
            )

        assert response.status_code == 401
        db.rollback.assert_called_once()
        db.commit.assert_not_called()

    finally:
        app.dependency_overrides.clear()
