"""App update policies: version ordering, update type, API refusal of old
clients (426), the public check and admin saving.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database; each runs inside a
rolled-back transaction.
"""
import os
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.database import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.schemas.app_version import AppVersionPolicyWrite, version_key
from app.services import app_version_service as versions

ADMIN = "/api/v1/admin/app-versions"
CHECK = "/api/v1/app/version"
PLAY = "https://play.google.com/store/apps/details?id=io.bignext.emotalker"
APPLE = "https://apps.apple.com/in/app/emotalker/id1234567890"

ANDROID = versions.Policy(
    platform="android", latest_version="1.0.1", latest_build=98, min_supported_version="1.0.0",
    min_supported_build=90, force_update=False, update_enabled=True, store_url=PLAY,
    release_title=None, release_notes=None,
)
IOS = replace(ANDROID, platform="ios", latest_version="1.0.0", latest_build=97, min_supported_build=80,
              store_url=APPLE)


def _body(**values):
    return {
        "latest_version": "1.0.1", "latest_build": 98, "min_supported_version": "1.0.0",
        "min_supported_build": 90, "force_update": False, "update_enabled": True, "store_url": PLAY,
        **values,
    }


def _headers(platform="android", version="1.0.0", build="85"):
    return {"X-App-Platform": platform, "X-App-Version": version, "X-App-Build": build}


# --- pure -------------------------------------------------------------------------------

def test_versions_order_by_number_then_build():
    assert version_key("1.2", 0) < version_key("1.10", 0)
    assert version_key("1.0", 5) == version_key("1.0.0", 5)
    assert version_key("1.0.0", 97) < version_key("1.0.0", 98) < version_key("1.0.1", 1)


def test_update_type():
    assert ANDROID.update_type("1.0.0", 85) == "required"
    assert ANDROID.update_type("1.0.0", 90) == "optional"
    assert ANDROID.update_type("1.0.1", 98) == "none"
    assert ANDROID.update_type("1.0.2", 1) == "none"
    assert replace(ANDROID, force_update=True).update_type("1.0.0", 95) == "required"
    assert replace(ANDROID, update_enabled=False).update_type("0.1", 1) == "none"
    # Each platform has its own numbers.
    assert IOS.update_type("1.0.0", 85) == "optional"


def test_write_schema_validation():
    ok = AppVersionPolicyWrite(**_body(release_title="  ", store_url=f" {PLAY} "))
    assert ok.release_title is None and ok.store_url == PLAY
    for bad in (
        {"latest_version": "v1"},
        {"latest_version": "1..0"},
        {"latest_build": -1},
        {"min_supported_version": "1.0.2"},
        {"min_supported_build": 99, "min_supported_version": "1.0.1"},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationError):
            AppVersionPolicyWrite(**_body(**bad))
    with pytest.raises(ValueError):
        AppVersionPolicyWrite(**_body(store_url=None)).check_store_url("android")
    with pytest.raises(ValueError):
        AppVersionPolicyWrite(**_body(store_url=PLAY)).check_store_url("ios")
    AppVersionPolicyWrite(**_body(store_url=None, update_enabled=False)).check_store_url("ios")
    AppVersionPolicyWrite(**_body(store_url=APPLE)).check_store_url("ios")


@pytest.fixture
def cached(monkeypatch):
    """Middleware policies without a database."""
    versions.forget()
    monkeypatch.setattr(versions, "cache_is_fresh", lambda: True)
    for policy in (ANDROID, IOS):
        versions.remember(policy)
    yield
    versions.forget()


def test_old_clients_get_426(cached):
    client = TestClient(app)
    response = client.get("/api/v1/popups/due", params={"platform": "android"}, headers=_headers())
    assert response.status_code == 426
    body = response.json()
    assert body["code"] == "update_required" and body["store_url"] == PLAY and body["platform"] == "android"


def test_supported_and_unversioned_clients_pass(cached):
    client = TestClient(app)
    due = "/api/v1/popups/due?platform=android"
    # Reaching the route means the version check let it through (no token: 401).
    assert client.get(due, headers=_headers(build="95")).status_code == 401
    assert client.get(due, headers=_headers(platform="ios")).status_code == 401
    assert client.get(due).status_code == 401
    assert client.get(due, headers=_headers(build="abc")).status_code == 401
    assert client.get("/api/v1/admin/popups", headers=_headers()).status_code != 426


def test_old_clients_may_still_end_a_call_and_check(cached):
    client = TestClient(app)
    assert client.post(f"/api/v1/calls/{uuid4()}/end", headers=_headers()).status_code != 426
    response = client.get(CHECK, params={"platform": "android", "current_version": "1.0.0",
                                         "current_build_number": 85}, headers=_headers())
    assert response.status_code != 426


def test_unreadable_policies_refuse_no_one(monkeypatch):
    versions.forget()

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(versions, "SessionLocal", broken)
    response = TestClient(app).get("/api/v1/popups/due?platform=android", headers=_headers(build="1"))
    assert response.status_code == 401
    assert versions.cache_is_fresh()  # it waits before trying again
    versions.forget()


def test_routes_are_documented():
    paths = app.openapi()["paths"]
    assert "get" in paths[CHECK]
    assert "get" in paths[ADMIN] and "put" in paths[f"{ADMIN}/{{platform}}"]


# --- database ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "app_version_policies" not in inspect(engine).get_table_names():
        pytest.skip("app_version_policies is not migrated in the test database")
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
            for dependency in (get_db, get_current_admin):
                app.dependency_overrides.pop(dependency, None)
            session.close()
            outer.rollback()
            versions.forget()


def _as_admin(db, role="super_admin"):
    admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Ops", role=role)
    db.add(admin)
    db.flush()
    app.dependency_overrides[get_current_admin] = lambda: admin
    return admin


def _check(client, platform, version, build):
    response = client.get(CHECK, params={"platform": platform, "current_version": version,
                                         "current_build_number": build})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_starts_off_for_both_platforms(db):
    client = TestClient(app)
    for platform in ("android", "ios"):
        data = _check(client, platform, "0.0.1", 0)
        assert data["update_type"] == "none" and data["platform"] == platform
    assert _check(client, "android", "1.0.0", 1)["store_url"] == PLAY
    assert _check(client, "ios", "1.0.0", 1)["store_url"] is None


def test_admin_saves_each_platform_separately(db):
    admin = _as_admin(db)
    client = TestClient(app)
    response = client.put(f"{ADMIN}/android", json=_body(release_title="Smoother calls"))
    assert response.status_code == 200, response.text
    saved = response.json()["data"]
    assert saved["platform"] == "android" and saved["updated_by_admin_name"] == "Ops"
    response = client.put(f"{ADMIN}/ios", json=_body(latest_version="1.0.0", latest_build=97, min_supported_build=80, store_url=APPLE,
                                                     force_update=True))
    assert response.status_code == 200, response.text

    listed = client.get(ADMIN).json()["data"]
    assert [item["platform"] for item in listed] == ["android", "ios"]
    assert listed[0]["latest_build"] == 98 and listed[1]["latest_build"] == 97

    android = _check(client, "android", "1.0.0", 95)
    assert android["update_type"] == "optional" and android["release_title"] == "Smoother calls"
    assert _check(client, "android", "1.0.0", 85)["update_type"] == "required"
    assert _check(client, "ios", "1.0.0", 95)["update_type"] == "required"  # forced
    assert _check(client, "ios", "1.0.0", 97)["update_type"] == "none"

    audit = db.execute(select(AdminAuditLog).where(AdminAuditLog.admin_id == admin.id)).scalars().all()
    assert {entry.target_id for entry in audit} == {"android", "ios"}
    assert all(entry.action == "app_updates.update" for entry in audit)
    # The saving worker enforces at once.
    assert versions.cached("ios").force_update is True


def test_admin_validation_and_permissions(db):
    _as_admin(db)
    client = TestClient(app)
    assert client.put(f"{ADMIN}/ios", json=_body(store_url=None)).status_code == 422
    assert client.put(f"{ADMIN}/ios", json=_body(store_url=PLAY)).status_code == 422
    assert client.put(f"{ADMIN}/windows", json=_body()).status_code == 422
    assert client.put(f"{ADMIN}/android", json=_body(min_supported_version="2.0")).status_code == 422
    _as_admin(db, role="support")
    assert client.put(f"{ADMIN}/android", json=_body()).status_code == 403


def test_check_rejects_bad_input(db):
    client = TestClient(app)
    params = {"platform": "android", "current_version": "1.0.0", "current_build_number": 1}
    assert client.get(CHECK, params={**params, "platform": "web"}).status_code == 422
    assert client.get(CHECK, params={**params, "current_version": "x"}).status_code == 422
    assert client.get(CHECK, params={**params, "current_build_number": -1}).status_code == 422
