"""Refresh-token reuse grace: a phone that lost the refresh reply, or sent two
refreshes at once, is not signed out; logout and admin revocation still are.

Needs CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test
PostgreSQL database; each test runs inside a rolled-back transaction.
"""
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.refresh_token_service import register_refresh_token, revoke_all_refresh_tokens

REFRESH = "/api/v1/auth/refresh"


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    yield engine
    engine.dispose()


@pytest.fixture
def db(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: session
        try:
            yield session
        finally:
            app.dependency_overrides.pop(get_db, None)
            session.close()
            outer.rollback()


@pytest.fixture
def signed_in(db):
    user = User(email=f"u-{uuid4().hex}@example.test", name="Asha", is_active=True)
    db.add(user)
    db.flush()
    token = register_refresh_token(db, user.id)
    db.flush()
    return user, token


def _refresh(token):
    return TestClient(app).post(REFRESH, json={"refresh_token": token})


def test_a_token_exchanged_moments_ago_still_works(db, signed_in):
    _, token = signed_in
    first = _refresh(token)
    assert first.status_code == 200, first.text
    # The reply was lost: the phone sends the old token again.
    again = _refresh(token)
    assert again.status_code == 200, again.text
    assert again.json()["refresh_token"] not in (token, first.json()["refresh_token"])
    # The newest token keeps working as usual.
    assert _refresh(again.json()["refresh_token"]).status_code == 200


def test_the_grace_ends_after_the_window(db, signed_in):
    _, token = signed_in
    assert _refresh(token).status_code == 200
    db.execute(update(RefreshToken).values(
        rotated_at=RefreshToken.rotated_at - timedelta(seconds=settings.REFRESH_TOKEN_REUSE_GRACE_SECONDS + 1)
    ).where(RefreshToken.rotated_at.is_not(None)))
    assert _refresh(token).status_code == 401


def test_no_grace_after_logout(db, signed_in):
    _, token = signed_in
    new = _refresh(token).json()["refresh_token"]
    assert TestClient(app).post("/api/v1/auth/logout", json={"refresh_token": new}).status_code == 200
    assert _refresh(token).status_code == 401


def test_no_grace_after_an_admin_revokes_every_session(db, signed_in):
    user, token = signed_in
    assert _refresh(token).status_code == 200
    revoke_all_refresh_tokens(db, user.id)
    db.flush()
    assert _refresh(token).status_code == 401


def test_a_logged_out_token_gets_no_grace(db, signed_in):
    _, token = signed_in
    assert TestClient(app).post("/api/v1/auth/logout", json={"refresh_token": token}).status_code == 200
    assert _refresh(token).status_code == 401


def test_grace_can_be_turned_off(db, signed_in, monkeypatch):
    monkeypatch.setattr(settings, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)
    _, token = signed_in
    assert _refresh(token).status_code == 200
    assert _refresh(token).status_code == 401
