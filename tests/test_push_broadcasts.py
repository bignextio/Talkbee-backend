"""Admin push notifications: audience, sending, counts and permissions.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database; each runs inside a
rolled-back transaction.
"""
import asyncio
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.database import get_db
from app.main import app
from app.models import Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.device_push_token import DevicePushToken
from app.models.push_broadcast import PushBroadcast
from app.schemas.push_broadcast import PushBroadcastCreate, valid_link
from app.services import push_broadcast_service as service
from app.services.push_service import PushService, PushTarget

RUN_BROADCAST = service.run_broadcast

BASE = "/api/v1/admin/notifications"


def _body(**values):
    return {"title": "Weekend offer", "body": "Extra coins until Sunday.", "audience": "everyone", **values}


class FakeFcm:
    def __init__(self, results=None, configured=True):
        self.results = results or {}
        self.configured = configured
        self.sent: list[tuple[str, dict]] = []

    def is_configured(self):
        return self.configured

    async def send(self, token, message):
        self.sent.append((token, message))
        return self.results.get(token, "sent")


# --- pure -------------------------------------------------------------------------------

def test_links_are_limited_to_app_screens():
    assert valid_link("/coins")
    assert valid_link(f"/hosts/{uuid4()}")
    for bad in ("/calls/123", "https://evil.example", "/hosts/abc", "coins", "/coins?x=1", "/hosts/"):
        assert not valid_link(bad)


def test_create_schema_validation():
    ok = PushBroadcastCreate(**_body(title="  Hi  ", link=" "))
    assert ok.title == "Hi" and ok.link is None and ok.platform == "all"
    for bad in (
        {"title": " "},
        {"title": "x" * 66},
        {"body": "x" * 241},
        {"audience": "admins"},
        {"platform": "web"},
        {"link": "/calls/1"},
        {"audience": "user"},
    ):
        with pytest.raises(ValidationError):
            PushBroadcastCreate(**_body(**bad))
    # A user id is ignored unless the audience is one user.
    assert PushBroadcastCreate(**_body(user_id=str(uuid4()))).user_id is None


def test_broadcast_message_shape_and_only_fcm_tokens():
    fcm = FakeFcm(results={"dead": "dead", "bad": "failed"})
    push = PushService(fcm=fcm)
    targets = [
        PushTarget(uuid4(), "android", "fcm", "ok"),
        PushTarget(uuid4(), "ios", "fcm", "dead"),
        PushTarget(uuid4(), "ios", "fcm", "bad"),
        PushTarget(uuid4(), "ios", "voip", "voip-token"),
    ]
    outcome = asyncio.run(push.send_broadcast(targets, title="T", body="B", data={"link": "/coins"}))
    assert outcome.sent == 1 and len(outcome.dead) == 1 and len(outcome.failed) == 1
    assert [token for token, _ in fcm.sent] == ["ok", "dead", "bad"]
    message = fcm.sent[0][1]
    assert message["notification"] == {"title": "T", "body": "B"}
    assert message["data"] == {"type": "admin_notice", "link": "/coins"}
    assert message["android"]["notification"]["channel_id"] == "emotalker_notices"
    assert message["apns"]["payload"]["aps"]["sound"] == "default"


def test_routes_are_documented():
    paths = app.openapi()["paths"]
    assert {"get", "post"} <= set(paths[BASE])
    assert f"{BASE}/{{notification_id}}" in paths and f"{BASE}/audience" in paths and f"{BASE}/links" in paths


# --- database ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "push_broadcasts" not in inspect(engine).get_table_names():
        pytest.skip("push_broadcasts is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session):
        self.db = db
        self.client = TestClient(app)
        self.admin = None
        self.started: list = []

    def user(self, name, *, host=False, platforms=("android",), **values):
        values.setdefault("is_active", True)
        user = User(email=f"{name.lower()}-{uuid4().hex}@example.test", name=name, **values)
        self.db.add(user)
        self.db.flush()
        if host:
            self.db.add(Host(user_id=user.id))
        for platform in platforms:
            self.db.add(DevicePushToken(user_id=user.id, platform=platform, kind="fcm", token=uuid4().hex))
        if "ios" in platforms:
            self.db.add(DevicePushToken(user_id=user.id, platform="ios", kind="voip", token=uuid4().hex))
        self.db.flush()
        return user

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Ops", role=role)
        self.db.add(admin)
        self.db.flush()
        self.admin = admin
        app.dependency_overrides[get_current_admin] = lambda: admin
        return admin

    def count(self, **body):
        return self.client.post(f"{BASE}/audience", json={"audience": "everyone", **body}).json()["data"]

    @contextmanager
    def sessions(self):
        yield self.db

    def run(self, broadcast_id, fcm):
        asyncio.run(RUN_BROADCAST(broadcast_id, PushService(fcm=fcm), session_factory=self.sessions))
        self.db.expire_all()
        return self.db.get(PushBroadcast, broadcast_id)


@pytest.fixture
def env(pg_engine, monkeypatch):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        environment = Env(db)
        # The route starts sending after the response; tests run it themselves.
        monkeypatch.setattr(service, "run_broadcast", lambda broadcast_id: environment.started.append(broadcast_id))
        try:
            yield environment
        finally:
            for dependency in (get_db, get_current_admin):
                app.dependency_overrides.pop(dependency, None)
            db.close()
            outer.rollback()


def test_audience_counts_follow_role_platform_and_account_state(env):
    env.as_admin()
    before = {key: env.count(audience=key) for key in ("everyone", "hosts", "callers")}
    env.user("Caller", platforms=("android", "ios"))
    env.user("Host", host=True, platforms=("ios",))
    env.user("Blocked", blocked_at=datetime.now(timezone.utc))
    env.user("Deleted", deleted_at=datetime.now(timezone.utc), is_active=False)
    env.user("Inactive", is_active=False)
    env.user("NoPhone", platforms=())

    after = {key: env.count(audience=key) for key in before}

    def delta(key, field="devices"):
        return after[key][field] - before[key][field]

    assert delta("everyone") == 3 and delta("everyone", "users") == 2
    assert delta("everyone", "android_devices") == 1 and delta("everyone", "ios_devices") == 2
    assert delta("hosts") == 1 and delta("callers") == 2
    assert env.count(audience="everyone", platform="ios")["android_devices"] == 0


def test_send_to_one_user_counts_delivery_and_removes_dead_tokens(env):
    admin = env.as_admin()
    user = env.user("Asha", platforms=("android", "ios"))
    tokens = {t.platform: t.token for t in env.db.scalars(
        select(DevicePushToken).where(DevicePushToken.user_id == user.id, DevicePushToken.kind == "fcm"))}

    response = env.client.post(BASE, json=_body(audience="user", user_id=str(user.id), link="/coins"))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["status"] == "sending" and data["device_count"] == 2 and data["user_count"] == 1
    assert data["created_by_admin_name"] == "Ops"
    assert env.started == [env.db.get(PushBroadcast, data["id"]).id]

    audit = env.db.scalar(select(AdminAuditLog).where(AdminAuditLog.target_id == data["id"]))
    assert audit.action == "notifications.send" and audit.admin_id == admin.id

    fcm = FakeFcm(results={tokens["ios"]: "dead"})
    row = env.run(env.started[0], fcm)
    assert (row.status, row.sent_count, row.dead_count, row.failed_count) == ("sent", 1, 1, 0)
    assert row.completed_at is not None
    assert sorted(token for token, _ in fcm.sent) == sorted(tokens.values())
    assert fcm.sent[0][1]["data"]["link"] == "/coins"
    assert fcm.sent[0][1]["data"]["notification_id"] == data["id"]
    remaining = env.db.scalars(select(DevicePushToken.token).where(DevicePushToken.user_id == user.id)).all()
    assert tokens["ios"] not in remaining and tokens["android"] in remaining


def test_send_fails_cleanly_without_firebase(env):
    env.as_admin()
    user = env.user("Asha")
    data = env.client.post(BASE, json=_body(audience="user", user_id=str(user.id))).json()["data"]
    row = env.run(env.started[0], FakeFcm(configured=False))
    assert row.status == "failed" and "Firebase" in row.error and data["id"] == str(row.id)


def test_rules_for_sending(env):
    env.as_admin()
    no_phone = env.user("NoPhone", platforms=())
    assert env.client.post(BASE, json=_body(audience="user", user_id=str(no_phone.id))).status_code == 422
    assert env.client.post(BASE, json=_body(audience="user", user_id=str(uuid4()))).status_code == 404
    assert env.client.post(BASE, json=_body(link="/calls/1")).status_code == 422

    env.user("Someone")
    assert env.client.post(BASE, json=_body()).status_code == 201
    # One group send at a time; a single user can still be reached.
    assert env.client.post(BASE, json=_body(audience="callers")).status_code == 409
    one = env.user("One")
    assert env.client.post(BASE, json=_body(audience="user", user_id=str(one.id))).status_code == 201


def test_stale_sends_are_marked_failed(env):
    env.as_admin()
    row = PushBroadcast(title="T", body="B", audience="everyone", platform="all", status="sending")
    env.db.add(row)
    env.db.flush()
    row.created_at = datetime.now(timezone.utc) - timedelta(hours=3)
    env.db.flush()
    items = env.client.get(BASE, params={"limit": 100}).json()["data"]["items"]
    mine = next(item for item in items if item["id"] == str(row.id))
    assert mine["status"] == "failed" and "restarted" in mine["error"]


def test_list_detail_links_and_permissions(env):
    env.as_admin()
    user = env.user("Asha")
    created = env.client.post(BASE, json=_body(audience="user", user_id=str(user.id))).json()["data"]
    listed = env.client.get(BASE).json()["data"]
    assert listed["items"][0]["id"] == created["id"] and listed["page"] == 1
    assert env.client.get(f"{BASE}/{created['id']}").json()["data"]["title"] == "Weekend offer"
    assert env.client.get(f"{BASE}/{uuid4()}").status_code == 404
    links = env.client.get(f"{BASE}/links").json()["data"]
    assert {"path": "/coins", "label": "Buy coins"} in links

    for role in ("support", "finance"):
        env.as_admin(role)
        assert env.client.get(BASE).status_code == 403
        assert env.client.post(BASE, json=_body()).status_code == 403
        assert env.client.post(f"{BASE}/audience", json={"audience": "everyone"}).status_code == 403
