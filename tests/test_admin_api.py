"""Focused admin API acceptance tests using an isolated in-memory SQLite DB."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import bcrypt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.security import create_refresh_token
from app.api.routes.admin import _login_attempts
from app.core.security import create_access_token
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_auth import AdminRefreshToken
from app.models.admin_user import AdminUser
from app.services.admin_audit_service import record_admin_write


@pytest.fixture
def admin_api(monkeypatch):
    _login_attempts.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[AdminUser.__table__, AdminRefreshToken.__table__, AdminAuditLog.__table__])
    with Session(engine, expire_on_commit=False) as db:
        def override_db():
            yield db
        monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
        client = TestClient(app)
        root = AdminUser(id=uuid4(), email="root@example.com", hashed_password=bcrypt.hashpw(b"RootPass123!", bcrypt.gensalt()).decode(), name="Root", role="super_admin", is_active=True)
        db.add(root)
        db.commit()
        try:
            yield client, db, root
        finally:
            client.close()
            app.dependency_overrides.pop(get_db, None)
    engine.dispose()


def login(client):
    response = client.post("/api/v1/admin/auth/login", json={"email": "root@example.com", "password": "RootPass123!"})
    assert response.status_code == 200, response.text
    assert response.json()["access_token"] and response.json()["refresh_token"]
    return response.json()


def bearer(access):
    return {"Authorization": f"Bearer {access}"}


def test_admin_login_refresh_logout_and_app_token_rejection(admin_api):
    client, db, root = admin_api
    tokens = login(client)
    assert root.last_login_at is not None
    assert client.get("/api/v1/admin/auth/me", headers=bearer(tokens["access_token"])).status_code == 200
    assert client.get("/api/v1/admin/auth/me", headers=bearer(create_access_token(root.id))).status_code == 401
    assert client.get("/api/v1/admin/admins", headers=bearer(create_access_token(root.id))).status_code == 401
    assert client.post("/api/v1/admin/auth/refresh", json={"refresh_token": create_refresh_token(root.id)}).status_code == 401
    rotated = client.post("/api/v1/admin/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert rotated.status_code == 200 and rotated.json()["refresh_token"] != tokens["refresh_token"]
    assert client.post("/api/v1/admin/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.post("/api/v1/admin/auth/logout", json={"refresh_token": rotated.json()["refresh_token"]}).status_code == 200
    assert client.post("/api/v1/admin/auth/refresh", json={"refresh_token": rotated.json()["refresh_token"]}).status_code == 401


def test_admin_login_rate_limit(admin_api):
    client, _, _ = admin_api
    for _ in range(5):
        assert client.post("/api/v1/admin/auth/login", json={"email": "root@example.com", "password": "wrong"}).status_code == 401
    assert client.post("/api/v1/admin/auth/login", json={"email": "root@example.com", "password": "RootPass123!"}).status_code == 429


def test_admin_management_permissions_deactivation_and_audit_filters(admin_api):
    client, db, root = admin_api
    tokens = login(client)
    auth = bearer(tokens["access_token"])
    created = client.post("/api/v1/admin/admins", headers=auth, json={"email": "support@example.com", "password": "SupportPass123!", "name": "Support", "role": "support"})
    assert created.status_code == 201, created.text
    admin_id = created.json()["id"]
    assert len(client.get("/api/v1/admin/admins", headers=auth).json()) == 2
    changed_role = client.patch(f"/api/v1/admin/admins/{admin_id}", headers=auth, json={"role": "finance"})
    assert changed_role.status_code == 200 and changed_role.json()["role"] == "finance"
    old_login = client.post("/api/v1/admin/auth/login", json={"email": "support@example.com", "password": "SupportPass123!"})
    assert old_login.status_code == 200
    old_refresh = old_login.json()["refresh_token"]
    reset = client.post(f"/api/v1/admin/admins/{admin_id}/password-reset", headers=auth, json={"password": "NewSupportPass456!"})
    assert reset.status_code == 200
    assert client.post("/api/v1/admin/auth/refresh", json={"refresh_token": old_refresh}).status_code == 401
    new_login = client.post("/api/v1/admin/auth/login", json={"email": "support@example.com", "password": "NewSupportPass456!"})
    assert new_login.status_code == 200
    support_login = client.post("/api/v1/admin/auth/login", json={"email": "support@example.com", "password": "NewSupportPass456!"})
    assert support_login.status_code == 200, support_login.text
    support_tokens = support_login.json()
    assert client.get("/api/v1/admin/admins", headers=bearer(support_tokens["access_token"])).status_code == 403
    updated = client.patch(f"/api/v1/admin/admins/{admin_id}", headers=auth, json={"is_active": False})
    assert updated.status_code == 200 and updated.json()["is_active"] is False
    assert client.get("/api/v1/admin/auth/me", headers=bearer(support_tokens["access_token"])).status_code == 403
    now = datetime.now(timezone.utc)
    logs = client.get("/api/v1/admin/audit-logs", headers=auth, params={"admin_id": str(root.id), "action": "admin.update", "target_type": "admin", "target_id": admin_id, "date_from": (now - timedelta(days=1)).isoformat(), "date_to": (now + timedelta(days=1)).isoformat()})
    assert logs.status_code == 200 and len(logs.json()) >= 1


def test_audit_helper_never_records_credentials(admin_api):
    _, db, root = admin_api
    record_admin_write(db, admin_id=root.id, action="test.write", target_type="admin", after={"password": "plain", "hashed_password": "hash", "refresh_token": "token", "role": "support"})
    db.commit()
    row = db.query(AdminAuditLog).one()
    assert row.after_json == {"role": "support"}


def test_swagger_registers_admin_routes_under_admin_tag():
    schema = app.openapi()
    assert "Admin" in {tag["name"] for tag in schema["tags"]}
    assert schema["paths"]["/api/v1/admin/auth/login"]["post"]["tags"] == ["Admin"]
    assert "/api/v1/admin/admins/{admin_id}" in schema["paths"]


def test_role_permissions_keep_jira_examples_and_limit_admin_management():
    from app.core.admin_Permissions import AdminRole, has_permission
    assert has_permission(AdminRole.FINANCE, "wallets.adjust")
    assert has_permission(AdminRole.SUPPORT, "users.block")
    assert not has_permission(AdminRole.FINANCE, "users.block")
    assert not has_permission(AdminRole.SUPPORT, "admins.create")
    assert not has_permission(AdminRole.ADMIN, "users.block")
