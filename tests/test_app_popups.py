"""App popups: validation, who sees what and how often, counts, and admin CRUD.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database; each runs inside a
rolled-back transaction.
"""
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.app_popup import AppPopupView
from app.schemas.app_popup import AppPopupWrite

ADMIN = "/api/v1/admin/popups"
USER = "/api/v1/popups"


def _body(**values):
    return {
        "title": "Weekend coin deal",
        "button_label": "Buy now",
        "link": "/coins",
        "audience": "everyone",
        **values,
    }


# --- pure -------------------------------------------------------------------------------

def test_write_schema_validation():
    ok = AppPopupWrite(**_body(title="  Hi  ", message=" ", image_url=None))
    assert ok.title == "Hi" and ok.message is None and ok.frequency == "once" and ok.style == "alert"
    later = datetime.now(timezone.utc) + timedelta(days=1)
    for bad in (
        {"title": " "},
        {"title": "x" * 61},
        {"button_label": "x" * 25},
        {"link": "/calls/1"},
        {"link": "https://evil.example"},
        {"image_url": "http://plain.example/a.png"},
        {"audience": "user"},
        {"frequency": "hourly"},
        {"show_countdown": True},
        {"starts_at": later.isoformat(), "ends_at": (later - timedelta(hours=1)).isoformat()},
    ):
        with pytest.raises(ValidationError):
            AppPopupWrite(**_body(**bad))
    assert AppPopupWrite(**_body(link=f"/hosts/{uuid4()}")).link.startswith("/hosts/")
    assert AppPopupWrite(**_body(user_id=str(uuid4()))).user_id is None


def test_routes_are_documented():
    paths = app.openapi()["paths"]
    assert {"get", "post"} <= set(paths[ADMIN])
    assert {"get", "put", "delete"} <= set(paths[f"{ADMIN}/{{popup_id}}"])
    assert "get" in paths[f"{USER}/due"]
    assert "post" in paths[f"{USER}/{{popup_id}}/seen"] and "post" in paths[f"{USER}/{{popup_id}}/tap"]


# --- database ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "app_popups" not in inspect(engine).get_table_names():
        pytest.skip("app_popups is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session):
        self.db = db
        self.client = TestClient(app)

    def user(self, name, *, host=False):
        user = User(email=f"{name.lower()}-{uuid4().hex}@example.test", name=name, is_active=True)
        self.db.add(user)
        self.db.flush()
        if host:
            self.db.add(Host(user_id=user.id))
            self.db.flush()
        return user

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Ops", role=role)
        self.db.add(admin)
        self.db.flush()
        app.dependency_overrides[get_current_admin] = lambda: admin
        return admin

    def create(self, **values):
        response = self.client.post(ADMIN, json=_body(**values))
        assert response.status_code == 201, response.text
        return response.json()["data"]

    def due(self, user, platform="android"):
        app.dependency_overrides[get_current_user] = lambda: user
        response = self.client.get(f"{USER}/due", params={"platform": platform})
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()["data"]]

    def event(self, user, popup_id, kind):
        app.dependency_overrides[get_current_user] = lambda: user
        response = self.client.post(f"{USER}/{popup_id}/{kind}")
        assert response.status_code == 200, response.text


@pytest.fixture
def env(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield Env(db)
        finally:
            for dependency in (get_db, get_current_admin, get_current_user):
                app.dependency_overrides.pop(dependency, None)
            db.close()
            outer.rollback()


def test_audience_platform_and_schedule_decide_who_sees_it(env):
    env.as_admin()
    caller, host, other = env.user("Caller"), env.user("Host", host=True), env.user("Other")
    now = datetime.now(timezone.utc)
    everyone = env.create(title="Everyone")["id"]
    hosts = env.create(title="Hosts", audience="hosts")["id"]
    callers = env.create(title="Callers", audience="callers")["id"]
    just_me = env.create(title="Just me", audience="user", user_id=str(caller.id))["id"]
    ios_only = env.create(title="iPhone", platform="ios", priority=50)["id"]
    future = env.create(title="Later", starts_at=(now + timedelta(days=1)).isoformat())["id"]
    off = env.create(title="Off", is_active=False)["id"]
    ended = env.create(
        title="Ended",
        starts_at=(now - timedelta(days=2)).isoformat(),
        ends_at=(now - timedelta(days=1)).isoformat(),
    )["id"]

    assert set(env.due(caller)) >= {everyone, callers, just_me}
    assert not {hosts, ios_only, future, off, ended} & set(env.due(caller))
    assert hosts in env.due(host) and callers not in env.due(host)
    assert just_me not in env.due(other)
    assert ios_only in env.due(caller, "ios")


def test_frequency_once_daily_and_every_open(env):
    env.as_admin()
    user = env.user("Caller")
    once = env.create(title="Once", frequency="once", priority=3)["id"]
    daily = env.create(title="Daily", frequency="daily", priority=2)["id"]
    always = env.create(title="Always", frequency="every_open", priority=1)["id"]

    assert env.due(user) == [once, daily, always]
    for popup_id in (once, daily, always):
        env.event(user, popup_id, "seen")
    assert env.due(user) == [always]

    # A day later the daily one is back; the once one never is.
    env.db.execute(
        update(AppPopupView)
        .where(AppPopupView.popup_id == daily, AppPopupView.user_id == user.id)
        .values(last_seen_at=datetime.now(timezone.utc) - timedelta(hours=25))
    )
    assert env.due(user) == [daily, always]


def test_due_hides_admin_fields_and_counts_seen_and_taps(env):
    env.as_admin()
    first, second = env.user("A"), env.user("B")
    ends = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    popup = env.create(style="offer", highlight="1,200 coins", show_countdown=True, ends_at=ends)

    app.dependency_overrides[get_current_user] = lambda: first
    shown = env.client.get(f"{USER}/due", params={"platform": "ios"}).json()["data"][0]
    assert shown["highlight"] == "1,200 coins" and shown["show_countdown"] is True
    assert "audience" not in shown and "seen_users" not in shown

    env.event(first, popup["id"], "seen")
    env.event(first, popup["id"], "seen")
    env.event(first, popup["id"], "tap")
    env.event(second, popup["id"], "seen")

    data = env.client.get(f"{ADMIN}/{popup['id']}").json()["data"]
    assert data["seen_users"] == 2 and data["tapped_users"] == 1 and data["status"] == "live"
    view = env.db.scalar(select(AppPopupView).where(AppPopupView.user_id == first.id))
    assert view.view_count == 2 and view.tap_count == 1


def test_admin_update_delete_and_audit(env):
    admin = env.as_admin()
    popup = env.create(title="Draft")
    listed = env.client.get(ADMIN).json()["data"]
    assert listed["items"][0]["id"] == popup["id"] and listed["items"][0]["created_by_admin_name"] == "Ops"

    response = env.client.put(f"{ADMIN}/{popup['id']}", json=_body(title="Final", is_active=False))
    assert response.status_code == 200 and response.json()["data"]["status"] == "off"
    assert env.client.delete(f"{ADMIN}/{popup['id']}").status_code == 200
    assert env.client.get(f"{ADMIN}/{popup['id']}").status_code == 404

    actions = env.db.scalars(
        select(AdminAuditLog.action).where(AdminAuditLog.admin_id == admin.id).order_by(AdminAuditLog.created_at)
    ).all()
    assert actions == ["popups.create", "popups.update", "popups.delete"]


def test_unknown_user_and_popup_and_permissions(env):
    env.as_admin()
    assert env.client.post(ADMIN, json=_body(audience="user", user_id=str(uuid4()))).status_code == 404
    assert env.client.post(f"{USER}/{uuid4()}/seen").status_code in (401, 404)
    env.as_admin(role="support")
    assert env.client.get(ADMIN).status_code == 403
    assert env.client.post(ADMIN, json=_body()).status_code == 403
