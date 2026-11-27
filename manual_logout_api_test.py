
from uuid import uuid4, UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.core.database import engine, get_db, SessionLocal
from app.core.security import decode_refresh_token
from app.models.user import User
from app.models.refresh_token import RefreshToken
from app.services.refresh_token_service import register_refresh_token

# Never run this test against the development database.
assert engine.url.database == "talkbee_test", "STOP: Wrong database!"

connection = engine.connect()
transaction = connection.begin()

def test_db():
    with SessionLocal(bind=connection, join_transaction_mode="create_savepoint") as db:
        yield db

app.dependency_overrides[get_db] = test_db

try:
    with SessionLocal(bind=connection, join_transaction_mode="create_savepoint") as db:
        user = User(
            email=f"logout-api-test-{uuid4()}@example.com",
            name="Logout API Test User",
        )
        db.add(user)
        db.flush()

        refresh_token = register_refresh_token(db, user.id)
        _, token_id = decode_refresh_token(refresh_token)
        db.commit()

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": refresh_token},
        )

        print("First logout status:", response.status_code)
        print("First logout response:", response.json())

        assert response.status_code == 200, response.text
        assert response.json()["message"] == "Logged out successfully"

        with SessionLocal(bind=connection, join_transaction_mode="create_savepoint") as db:
            stored = db.execute(
                select(RefreshToken).where(RefreshToken.id == UUID(token_id))
            ).scalar_one()
            assert stored.revoked_at is not None

        print("Database revocation verified")

        second_response = client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": refresh_token},
        )

        print("Second logout status:", second_response.status_code)
        assert second_response.status_code == 401, second_response.text

        refresh_response = client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_token},
        )

        print("Revoked token refresh status:", refresh_response.status_code)
        assert refresh_response.status_code == 401, refresh_response.text

    print("LOGOUT API INTEGRATION TEST PASSED")

finally:
    app.dependency_overrides.pop(get_db, None)
    transaction.rollback()
    connection.close()
    print("Temporary test data rolled back")
