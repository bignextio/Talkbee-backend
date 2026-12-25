"""Call diagnostic logs: uploads from both phones and the admin review.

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
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Call, Host, User
from app.models.admin_user import AdminUser
from app.models.call_diagnostic_log import CallDiagnosticLog
from app.schemas.call_diagnostic_log import DiagnosticUploadRequest
from app.services import call_diagnostic_service as cds

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlLXBhcnQ"


def _line(seq, message="Connecting to LiveKit.", **values):
    return {"seq": seq, "message": message, "logged_at": "2026-12-25T09:30:00.000Z", **values}


def _body(session_id=None, lines=None, **values):
    return {
        "session_id": str(session_id or uuid4()),
        "platform": "android",
        "os_version": "Android 14 (API 34)",
        "app_version": "1.0.0+80",
        "device_model": "samsung SM-A546E",
        "lines": lines if lines is not None else [_line(0)],
        **values,
    }


# --- pure -------------------------------------------------------------------------------

def test_redaction_removes_credentials():
    text = f"token={JWT} Authorization: Bearer abc.def password=hunter2 {JWT}"
    cleaned = cds.redact(text)
    assert JWT not in cleaned and "abc.def" not in cleaned and "hunter2" not in cleaned
    assert cds.redact("Bearer abc.def") == "Bearer <redacted>"


def test_details_are_redacted_and_bounded():
    assert cds._clean_details({"token": "abc", "note": f"jwt {JWT}"}) == {
        "token": "<redacted>", "note": "jwt <redacted-jwt>",
    }
    assert cds._clean_details({"big": ["x" * 900] * 10}) == {"note": "details too large; dropped"}
    assert cds._clean_details(None) is None


def test_upload_schema_validation():
    assert DiagnosticUploadRequest(**_body()).lines[0].level == "info"
    for bad in (
        {"platform": "windows"},
        {"lines": []},
        {"lines": [_line(0, message="   ")]},
        {"lines": [_line(0, logged_at="2026-12-25T09:30:00")]},
        {"lines": [_line(0, category="Has Spaces")]},
        {"lines": [_line(0, level="fatal")]},
        {"lines": [_line(-1)]},
        {"lines": [_line(i) for i in range(201)]},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationError):
            DiagnosticUploadRequest(**_body(**bad))
    long = DiagnosticUploadRequest(**_body(lines=[_line(0, message="x" * 9000)]))
    assert len(long.lines[0].message) == 4000


def test_routes_are_documented():
    paths = app.openapi()["paths"]
    assert paths["/api/v1/calls/{call_id}/diagnostics"]["post"]["security"]
    assert "/api/v1/admin/calls/{call_id}/diagnostics" in paths


# --- database ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "call_diagnostic_logs" not in inspect(engine).get_table_names():
        pytest.skip("call_diagnostic_logs is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session):
        self.db = db
        self.client = TestClient(app)
        self.caller = self.user("Caller")
        self.host_user = self.user("Host")
        self.host = Host(user_id=self.host_user.id)
        db.add(self.host)
        db.flush()
        self.call = self.new_call()

    def user(self, name):
        user = User(email=f"{name.lower()}-{uuid4().hex}@example.test", name=name, is_active=True)
        self.db.add(user)
        self.db.flush()
        return user

    def new_call(self, created_at=None, status="ringing"):
        call = Call(caller_id=self.caller.id, host_id=self.host.id, room_name=uuid4().hex,
                    call_type="video", coins_per_minute=20, status=status)
        if created_at is not None:
            call.created_at = created_at
        self.db.add(call)
        self.db.flush()
        return call

    def as_user(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Ops", role=role)
        self.db.add(admin)
        self.db.flush()
        app.dependency_overrides[get_current_admin] = lambda: admin

    def upload(self, user, body, call=None):
        self.as_user(user)
        return self.client.post(f"/api/v1/calls/{(call or self.call).id}/diagnostics", json=body)

    def rows(self):
        self.db.expire_all()
        return self.db.scalars(
            select(CallDiagnosticLog).where(CallDiagnosticLog.call_id == self.call.id)
            .order_by(CallDiagnosticLog.seq)
        ).all()


@pytest.fixture
def env(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield Env(db)
        finally:
            for dependency in (get_db, get_current_user, get_current_admin):
                app.dependency_overrides.pop(dependency, None)
            db.close()
            outer.rollback()


def test_caller_and_host_upload_with_their_roles(env):
    caller = env.upload(env.caller, _body(lines=[
        _line(0, category="permission", message="Permissions: microphone=granted, camera=granted"),
    ]))
    host = env.upload(env.host_user, _body(lines=[
        _line(0, level="error", category="media", message="Microphone publish failed: AudioSessionException"),
    ], platform="ios"))
    assert caller.status_code == 200, caller.text
    assert host.status_code == 200, host.text
    assert caller.json()["data"] == {"accepted": 1, "duplicates": 0, "dropped": 0}
    roles = {(row.role, row.platform, row.level) for row in env.rows()}
    assert roles == {("caller", "android", "info"), ("host", "ios", "error")}


def test_only_participants_may_upload(env):
    response = env.upload(env.user("Stranger"), _body())
    assert response.status_code == 403
    env.as_user(env.caller)
    assert env.client.post(f"/api/v1/calls/{uuid4()}/diagnostics", json=_body()).status_code == 404
    assert env.rows() == []


def test_retried_uploads_never_duplicate_lines(env):
    session = uuid4()
    first = env.upload(env.caller, _body(session, [_line(0), _line(1)]))
    again = env.upload(env.caller, _body(session, [_line(1), _line(2)]))
    assert first.json()["data"]["accepted"] == 2
    assert again.json()["data"] == {"accepted": 1, "duplicates": 1, "dropped": 0}
    assert [row.seq for row in env.rows()] == [0, 1, 2]


def test_server_redacts_secrets(env):
    env.upload(env.caller, _body(lines=[
        _line(0, message=f"room.connect failed token={JWT}", details={"authorization": "Bearer xyz"}),
    ]))
    row = env.rows()[0]
    assert JWT not in row.message and "xyz" not in str(row.details)


def test_lines_per_call_and_user_are_capped(env, monkeypatch):
    monkeypatch.setattr(settings, "CALL_DIAGNOSTIC_MAX_LINES_PER_CALL_USER", 100)
    session = uuid4()
    env.upload(env.caller, _body(session, [_line(i) for i in range(90)]))
    response = env.upload(env.caller, _body(session, [_line(i) for i in range(90, 110)]))
    assert response.json()["data"] == {"accepted": 10, "duplicates": 0, "dropped": 10}
    # The host has its own allowance.
    assert env.upload(env.host_user, _body(lines=[_line(0)])).json()["data"]["accepted"] == 1


def test_old_calls_refuse_new_logs(env):
    env.call.status = "cancelled"
    env.db.flush()
    old = env.new_call(created_at=datetime.now(timezone.utc) - timedelta(days=5))
    assert env.upload(env.caller, _body(), call=old).status_code == 409


def test_expired_lines_are_purged(env, monkeypatch):
    env.upload(env.caller, _body(lines=[_line(0)]))
    row = env.rows()[0]
    row.created_at = datetime.now(timezone.utc) - timedelta(days=settings.CALL_DIAGNOSTIC_RETENTION_DAYS + 1)
    env.db.flush()
    monkeypatch.setattr(cds, "_last_purge", 0.0)
    env.upload(env.caller, _body(lines=[_line(0)]))
    assert [r.id for r in env.rows()] != [row.id]
    assert len(env.rows()) == 1


def test_admin_sees_both_phones_in_time_order(env):
    caller_session, host_session = uuid4(), uuid4()
    env.upload(env.caller, _body(caller_session, [
        _line(0, message="Backend call status: accepted", logged_at="2026-12-25T09:30:01Z"),
        _line(1, message="Local media enabled.", logged_at="2026-12-25T09:30:04Z"),
    ]))
    env.upload(env.host_user, _body(host_session, [
        _line(0, level="error", category="media", message="Microphone publish failed",
              logged_at="2026-12-25T09:30:02Z"),
    ], platform="ios", device_model="iPhone18,3"))
    env.as_admin()
    response = env.client.get(f"/api/v1/admin/calls/{env.call.id}/diagnostics")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [line["message"] for line in data["lines"]] == [
        "Backend call status: accepted", "Microphone publish failed", "Local media enabled.",
    ]
    sessions = {s["role"]: s for s in data["sessions"]}
    assert sessions["host"]["device_model"] == "iPhone18,3"
    assert sessions["host"]["error_count"] == 1 and sessions["caller"]["line_count"] == 2
    assert data["caller"]["name"] == "Caller" and data["host"]["name"] == "Host"
    assert data["truncated"] is False


def test_admin_user_calls_show_log_counts(env):
    env.upload(env.caller, _body(lines=[_line(0), _line(1, level="error")]))
    env.as_admin()
    response = env.client.get(f"/api/v1/admin/users/{env.caller.id}/calls")
    assert response.status_code == 200, response.text
    item = next(i for i in response.json()["data"]["items"] if i["id"] == str(env.call.id))
    assert (item["diagnostic_line_count"], item["diagnostic_error_count"]) == (2, 1)


def test_call_log_permission(env):
    for role, allowed in (("super_admin", True), ("support", True), ("finance", False)):
        env.as_admin(role)
        status = env.client.get(f"/api/v1/admin/calls/{env.call.id}/diagnostics").status_code
        assert (status == 200) is allowed, role
    env.as_admin()
    assert env.client.get(f"/api/v1/admin/calls/{uuid4()}/diagnostics").status_code == 404
