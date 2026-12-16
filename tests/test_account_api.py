"""Dashboard profiles with real SQL queries and signed JWTs, without external services."""
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import security
from app.core.database import Base, get_db
from app.core.localization import translate
from app.main import app
from app.models import Call, Host, User
from app.models.host_rating import HostRating
from app.models.wallet import Wallet
from app.services.wallet_service import record_locked_wallet_change


@pytest.fixture(params=["sqlite", "postgresql"])
def account_api(monkeypatch, request):
    if request.param == "postgresql":
        url = os.getenv("CALLS_TEST_DATABASE_URL")
        if not url:
            pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
        engine = create_engine(url)
        if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
            engine.dispose()
            pytest.fail("A disposable PostgreSQL database ending in _test is required")
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=[User.__table__, Wallet.__table__, Host.__table__,
                                                Call.__table__, HostRating.__table__])
    with engine.connect() as connection, connection.begin() as transaction, Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
    ) as db:
        user = User(id=uuid4(), google_id="own-google-id", email="own@example.test",
                    name="Dashboard User", profile_picture=None, is_active=True,
                    password_hash="private-password-hash", preferred_language="en")
        other = User(id=uuid4(), email="other@example.test", is_active=True)
        db.add_all([user, other])
        db.commit()
        monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
        client = TestClient(app)
        try:
            yield client, db, user, other
        finally:
            client.close()
            db.close()
            transaction.rollback()
    engine.dispose()


def headers(user):
    return {"Authorization": f"Bearer {security.create_access_token(user.id)}"}


def test_regular_user_with_wallet_and_sensitive_field_exclusion(account_api):
    client, db, user, other = account_api
    postgres = db.bind.dialect.name == "postgresql"
    wallet = Wallet(id=uuid4(), user_id=user.id, balance_coins=0 if postgres else 1234)
    other_wallet = Wallet(id=uuid4(), user_id=other.id, balance_coins=0 if postgres else 9999)
    db.add_all([wallet, other_wallet])
    if postgres:
        db.flush()
        record_locked_wallet_change(db, wallet, 1234, "credit", uuid4().hex)
        record_locked_wallet_change(db, other_wallet, 9999, "credit", uuid4().hex)
    db.commit()
    response = client.get("/api/v1/auth/me", headers=headers(user))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["message"] == "User profile retrieved successfully"
    data = body["data"]
    assert set(data) == {"id", "google_id", "email", "name", "profile_picture", "is_active",
                         "created_at", "preferred_language", "languages", "wallet", "host"}
    assert data["id"] == str(user.id) and data["google_id"] == user.google_id
    assert data["email"] == user.email and data["created_at"]
    assert data["wallet"] == {"id": str(wallet.id), "coin_balance": 1234, "is_active": True}
    assert data["host"] is None
    assert "private-password-hash" not in response.text and other.email not in response.text
    db.expire_all()
    assert db.get(Wallet, wallet.id).balance_coins == 1234


def test_missing_wallet_and_nullable_user_details(account_api):
    client, db, user, _ = account_api
    user.google_id = user.name = user.profile_picture = None
    db.commit()
    data = client.get("/api/v1/auth/me", headers=headers(user)).json()["data"]
    assert data["wallet"] is None and data["host"] is None
    assert data["google_id"] is None and data["name"] is None and data["profile_picture"] is None


@pytest.mark.parametrize("language", ["en", "ml", "kn", "hi", "ta", "te"])
def test_profile_success_localization(account_api, language):
    client, _, user, _ = account_api
    response = client.get("/api/v1/auth/me", headers={**headers(user), "Accept-Language": language})
    assert response.status_code == 200
    assert response.json()["message"] == translate("account.retrieved_success", language)


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("stars,average", [([], 0.0), ([5, 4, 1], 3.33)])
def test_host_details_and_database_derived_rating_metrics(account_api, active, stars, average):
    client, db, user, other = account_api
    host = Host(id=uuid4(), user_id=user.id, display_name="Dashboard Host",
                profile_picture="https://example.test/host.jpg", audio_enabled=True,
                video_enabled=True, is_active=active)
    db.add(host)
    db.flush()
    for rating in stars:
        call = Call(id=uuid4(), caller_id=other.id, host_id=host.id, room_name=uuid4().hex,
                    call_type="audio", coins_per_minute=10, status="ended")
        db.add(call)
        db.flush()
        db.add(HostRating(id=uuid4(), call_id=call.id, user_id=other.id,
                          host_id=host.id, rating=rating))
    db.commit()
    data = client.get("/api/v1/auth/me", headers=headers(user)).json()["data"]["host"]
    assert data == {"id": str(host.id), "display_name": host.display_name,
                    "profile_picture": host.profile_picture, "audio_enabled": True,
                    "video_enabled": True, "is_active": active,
                    "average_rating": average, "total_ratings": len(stars)}


@pytest.mark.parametrize("scenario", ["missing", "invalid", "expired", "refresh", "unknown", "wrong_scheme"])
def test_authentication_failures(account_api, scenario):
    client, _, user, _ = account_api
    auth = headers(user)
    if scenario == "missing":
        auth = {}
    elif scenario == "invalid":
        auth = {"Authorization": "Bearer invalid-token"}
    elif scenario == "refresh":
        auth = {"Authorization": f"Bearer {security.create_refresh_token(user.id)}"}
    elif scenario == "unknown":
        auth = {"Authorization": f"Bearer {security.create_access_token(uuid4())}"}
    elif scenario == "wrong_scheme":
        auth = {"Authorization": "Basic invalid-token"}
    else:
        now = datetime.now(timezone.utc)
        token = jwt.encode({"sub": str(user.id), "iat": now - timedelta(hours=2),
                            "exp": now - timedelta(hours=1), "iss": security.JWT_ISSUER,
                            "aud": security.JWT_AUDIENCE, "token_type": "access"},
                           security.JWT_SECRET_KEY, algorithm=security.JWT_ALGORITHM)
        auth = {"Authorization": f"Bearer {token}"}
    response = client.get("/api/v1/auth/me", headers=auth)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_inactive_account_is_forbidden(account_api):
    client, db, user, _ = account_api
    user.is_active = False
    db.commit()
    assert client.get("/api/v1/auth/me", headers=headers(user)).status_code == 403


def test_client_identifiers_cannot_change_the_selected_account(account_api):
    client, _, user, other = account_api
    response = client.request("GET", f"/api/v1/auth/me?user_id={other.id}",
                              headers=headers(user), json={"user_id": str(other.id)})
    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(user.id)
    operation = app.openapi()["paths"]["/api/v1/auth/me"]["get"]
    assert "requestBody" not in operation
    assert all(p["name"] != "user_id" for p in operation.get("parameters", []))


def test_profile_uses_three_bounded_queries_and_no_writes(account_api):
    client, db, user, _ = account_api
    token_headers = headers(user)
    db.expunge_all()
    # Establish the test's savepoint before measuring application queries.
    db.connection()
    statements = []
    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(db.bind, "before_cursor_execute", record)
    try:
        response = client.get("/api/v1/auth/me", headers=token_headers)
    finally:
        event.remove(db.bind, "before_cursor_execute", record)
    assert response.status_code == 200
    assert len(statements) == 3
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
