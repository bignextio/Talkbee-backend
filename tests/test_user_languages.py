"""Language catalog and multi-language selection with real SQL and signed JWTs."""
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core import security
from app.core.database import Base, get_db
from app.core.languages import LANGUAGE_CATALOG
from app.core.localization import translate
from app.main import app
from app.models import Call, Host, User
from app.models.host_rating import HostRating
from app.models.wallet import Wallet


@pytest.fixture(params=["sqlite", "postgresql"])
def languages_api(monkeypatch, request):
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
        user = User(id=uuid4(), email=f"languages-{uuid4().hex}@example.test", is_active=True)
        db.add(user)
        db.commit()
        monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
        client = TestClient(app)
        try:
            yield client, db, user
        finally:
            client.close()
            db.close()
            transaction.rollback()
    engine.dispose()


def auth(user, language="en"):
    return {"Authorization": f"Bearer {security.create_access_token(user.id)}",
            "Accept-Language": language}


def saved_languages(db, user):
    db.expire_all()
    return db.execute(select(User.languages).where(User.id == user.id)).scalar_one()


def test_catalog_is_public():
    response = TestClient(app).get("/api/v1/languages", headers={"Accept-Language": "ml"})
    assert response.status_code == 200
    body = response.json()
    assert body["message"] == translate("languages.list_success", "ml")
    assert [item["code"] for item in body["data"]] == [item["code"] for item in LANGUAGE_CATALOG]


def test_new_user_has_no_selection(languages_api):
    client, db, user = languages_api
    assert saved_languages(db, user) == []
    response = client.get("/api/v1/users/me/languages", headers=auth(user))
    assert response.status_code == 200
    assert response.json()["data"] == {"languages": [], "has_selected_languages": False}


def test_select_then_change_in_settings(languages_api):
    client, db, user = languages_api
    first = client.put("/api/v1/users/me/languages", headers=auth(user, "hi"),
                       json={"languages": ["EN", " ml ", "en"]})
    assert first.status_code == 200, first.text
    assert first.json()["message"] == translate("languages.updated_success", "hi")
    assert first.json()["data"] == {"languages": ["en", "ml"], "has_selected_languages": True}
    assert saved_languages(db, user) == ["en", "ml"]

    second = client.put("/api/v1/users/me/languages", headers=auth(user), json={"languages": ["ta"]})
    assert second.status_code == 200
    assert saved_languages(db, user) == ["ta"]

    assert client.get("/api/v1/users/me/languages", headers=auth(user)).json()["data"]["languages"] == ["ta"]
    assert client.get("/api/v1/auth/me", headers=auth(user)).json()["data"]["languages"] == ["ta"]
    assert client.get("/api/v1/profile", headers=auth(user)).json()["data"]["languages"] == ["ta"]


@pytest.mark.parametrize("payload, key", [
    ({"languages": []}, "languages.selection_required"),
    ({"languages": ["  "]}, "languages.selection_required"),
    ({"languages": ["en", "fr"]}, "languages.unsupported"),
])
def test_invalid_selection_is_rejected_and_not_saved(languages_api, payload, key):
    client, db, user = languages_api
    client.put("/api/v1/users/me/languages", headers=auth(user), json={"languages": ["kn"]})
    response = client.put("/api/v1/users/me/languages", headers=auth(user, "ta"), json=payload)
    assert response.status_code == 422
    assert response.json()["detail"] == translate(key, "ta")
    assert saved_languages(db, user) == ["kn"]


def test_requires_authentication():
    client = TestClient(app)
    assert client.get("/api/v1/users/me/languages").status_code == 401
    assert client.put("/api/v1/users/me/languages", json={"languages": ["en"]}).status_code == 401
