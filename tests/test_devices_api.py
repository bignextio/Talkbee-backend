"""Push token API against PostgreSQL; presence is a fake.

Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, get_presence_service
from app.main import app
from app.models import Host, User
from app.models.device_push_token import DevicePushToken


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "device_push_tokens" not in inspect(engine).get_table_names():
        pytest.skip("device_push_tokens is not migrated in the test database")
    yield engine
    engine.dispose()


class FakePresence:
    def __init__(self):
        self.accepting = True
        self.calls = []

    async def get_host_presence(self, host_id, *, user_id=None):
        return {"status": "available", "accepting_calls": self.accepting, "current_call_id": None}

    async def register_push_presence(self, host_id, user_id):
        self.calls.append(("push_on", host_id))

    async def unregister_push_presence(self, host_id):
        self.calls.append(("push_off", host_id))

    async def reset_missed_calls(self, host_id):
        pass


@pytest.fixture
def env(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        users = {}
        for label in ("host", "other"):
            user = User(email=f"push-{label}-{uuid4().hex}@example.test")
            db.add(user)
            users[label] = user
        db.flush()
        host = Host(user_id=users["host"].id, is_active=True, audio_enabled=True)
        db.add(host)
        db.commit()
        presence = FakePresence()
        state = {"user": users["host"]}
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: state["user"]
        app.dependency_overrides[get_presence_service] = lambda: presence
        try:
            yield {
                "api": TestClient(app),
                "db": db,
                "users": users,
                "host": host,
                "presence": presence,
                "as_user": lambda label: state.__setitem__("user", users[label]),
            }
        finally:
            app.dependency_overrides.clear()
            db.close()
            outer.rollback()


ANDROID = {"platform": "android", "kind": "fcm", "token": "android-token-123", "app_version": "1.0.0+52"}


def tokens(env, user):
    return env["db"].scalars(select(DevicePushToken).where(DevicePushToken.user_id == user.id)).all()


def test_registering_a_phone_keeps_an_accepting_host_available(env):
    response = env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    assert response.status_code == 200
    assert response.json()["data"] == {"can_ring": True}
    [row] = tokens(env, env["users"]["host"])
    assert (row.platform, row.kind, row.token, row.app_version) == ("android", "fcm", "android-token-123", "1.0.0+52")
    assert env["presence"].calls == [("push_on", env["host"].id)]


def test_registering_twice_keeps_one_row(env):
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    env["api"].put("/api/v1/devices/push-token", json={**ANDROID, "app_version": "1.0.0+53"})
    [row] = tokens(env, env["users"]["host"])
    assert row.app_version == "1.0.0+53"


def test_host_not_accepting_calls_is_not_kept_available(env):
    env["presence"].accepting = False
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    assert env["presence"].calls == [("push_off", env["host"].id)]


def test_iphone_fcm_token_alone_cannot_ring(env):
    response = env["api"].put("/api/v1/devices/push-token", json={"platform": "ios", "kind": "fcm", "token": "ios-fcm-123456"})
    assert response.json()["data"] == {"can_ring": False}
    response = env["api"].put("/api/v1/devices/push-token", json={"platform": "ios", "kind": "voip", "token": "ios-voip-123456"})
    assert response.json()["data"] == {"can_ring": True}


def test_voip_token_must_be_ios(env):
    response = env["api"].put("/api/v1/devices/push-token", json={**ANDROID, "kind": "voip"})
    assert response.status_code == 422
    assert tokens(env, env["users"]["host"]) == []


def test_phone_signed_in_to_another_account_moves_its_token(env):
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    env["as_user"]("other")
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    assert tokens(env, env["users"]["host"]) == []
    assert len(tokens(env, env["users"]["other"])) == 1


def test_removing_the_token_drops_background_availability(env):
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    response = env["api"].request("DELETE", "/api/v1/devices/push-token", json={"kind": "fcm", "token": ANDROID["token"]})
    assert response.status_code == 200 and response.json()["data"] == {"can_ring": False}
    assert tokens(env, env["users"]["host"]) == []
    assert env["presence"].calls[-1] == ("push_off", env["host"].id)


def test_cannot_remove_another_users_token(env):
    env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    env["as_user"]("other")
    env["api"].request("DELETE", "/api/v1/devices/push-token", json={"kind": "fcm", "token": ANDROID["token"]})
    assert len(tokens(env, env["users"]["host"])) == 1


def test_non_host_registers_without_presence_changes(env):
    env["as_user"]("other")
    response = env["api"].put("/api/v1/devices/push-token", json=ANDROID)
    assert response.status_code == 200
    assert env["presence"].calls == []
