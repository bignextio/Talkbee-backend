
from uuid import uuid4

from sqlalchemy import select

from app.core.database import engine, SessionLocal
from app.models.user import User
from app.models.refresh_token import RefreshToken
from app.core.security import decode_refresh_token
from app.services.refresh_token_service import (
    register_refresh_token,
    revoke_refresh_token,
)

# Safety check: never run against development database
assert engine.url.database == "talkbee_test", "STOP: Wrong database!"

connection = engine.connect()
transaction = connection.begin()

try:
    with SessionLocal(bind=connection) as db:
        user = User(
            email=f"logout-test-{uuid4()}@example.com",
            name="Logout Test User",
        )
        db.add(user)
        db.flush()

        token = register_refresh_token(db, user.id)
        _, token_id = decode_refresh_token(token)
        db.flush()

        print("1. Test user and refresh token created")

        revoked = revoke_refresh_token(db, token_id=__import__("uuid").UUID(token_id), token=token)
        assert revoked is True
        db.flush()

        stored = db.execute(
            select(RefreshToken).where(
                RefreshToken.id == __import__("uuid").UUID(token_id)
            )
        ).scalar_one()

        assert stored.revoked_at is not None
        print("2. Refresh token revoked in PostgreSQL")

        revoked_again = revoke_refresh_token(
            db, __import__("uuid").UUID(token_id), token
        )
        assert revoked_again is False
        print("3. Reusing revoked token rejected")

        print("DATABASE SERVICE TEST PASSED")

finally:
    transaction.rollback()
    connection.close()
    print("4. Temporary test data rolled back")
