"""Website account deletion end to end: real PostgreSQL, real Redis, #76's OTP service.

Opt-in, like the other Redis tests:
    RUN_ACCOUNT_DELETION_OTP_REDIS_TESTS=1
    ACCOUNT_DELETION_WEB_TEST_DATABASE_URL=postgresql+psycopg://.../<name>_test  (migrated to head)
    ACCOUNT_DELETION_OTP_TEST_REDIS_URL=redis://localhost:6379/15  (flushed by the tests)
"""

import os
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api.routes import account_deletion_web as web
from app.core.config import settings
from app.models.user import User
from app.services.account_deletion_otp_service import AccountDeletionOTPService
from app.services.account_deletion_otp_store import AccountDeletionOTPStore, account_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ACCOUNT_DELETION_OTP_REDIS_TESTS") != "1"
    or not os.getenv("ACCOUNT_DELETION_WEB_TEST_DATABASE_URL"),
    reason="needs RUN_ACCOUNT_DELETION_OTP_REDIS_TESTS=1 and ACCOUNT_DELETION_WEB_TEST_DATABASE_URL",
)

SECRET = "cd" * 32


class CapturingEmail:
    def __init__(self):
        self.sent = []

    def send_email(self, *, recipient, subject, body, html_body=None, idempotency_key=None):
        self.sent.append(SimpleNamespace(recipient=recipient, body=body))

    def code_for(self, recipient):
        message = [m for m in self.sent if m.recipient == recipient][-1]
        return re.search(r"\b(\d{6})\b", message.body).group(1)


@pytest.fixture
def world(monkeypatch):
    url = os.environ["ACCOUNT_DELETION_WEB_TEST_DATABASE_URL"]
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("ACCOUNT_DELETION_WEB_TEST_DATABASE_URL must name a PostgreSQL database ending in _test")
    redis_url = os.getenv("ACCOUNT_DELETION_OTP_TEST_REDIS_URL", "redis://localhost:6379/15")
    sync_redis = Redis.from_url(redis_url, decode_responses=True)
    sync_redis.flushdb()

    for name, value in {
        "ACCOUNT_DELETION_EMAIL_ENABLED": True,
        "EMAIL_PROVIDER": "resend",
        "RESEND_ENABLED": True,
        "ACCOUNT_DELETION_OTP_SECRET": SimpleNamespace(get_secret_value=lambda: SECRET),
    }.items():
        monkeypatch.setattr(settings, name, value)

    email = CapturingEmail()

    def services():
        yield AccountDeletionOTPService(
            store=AccountDeletionOTPStore(sync_redis),
            secret=bytes.fromhex(SECRET),
            email_service=email,
        )

    connection = engine.connect()
    outer = connection.begin()
    monkeypatch.setattr(
        web, "SessionLocal", lambda: Session(bind=connection, join_transaction_mode="create_savepoint")
    )
    monkeypatch.setattr(web, "get_account_deletion_otp_service", services)

    app = FastAPI()
    app.include_router(web.router)
    app.state.redis = AsyncRedis.from_url(redis_url, decode_responses=True)

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, email=email, connection=connection, redis=sync_redis)

    outer.rollback()
    connection.close()
    engine.dispose()
    sync_redis.flushdb()
    sync_redis.close()


def _user(world, email):
    with Session(bind=world.connection, join_transaction_mode="create_savepoint") as db:
        user = User(email=email, name="Synthetic web deletion test", is_active=True)
        db.add(user)
        db.commit()
        return user.id


def _load(world, user_id):
    with Session(bind=world.connection, join_transaction_mode="create_savepoint") as db:
        return db.scalar(select(User).where(User.id == user_id))


def test_email_code_schedules_the_same_deletion_as_the_app(world):
    address = f"web-delete-{uuid4().hex}@example.com"
    user_id = _user(world, address)

    assert world.client.post(web.PREFIX + "/request", json={"email": address.upper()}).status_code == 202
    code = world.email.code_for(address)
    wrong = "000000" if code != "000000" else "111111"

    rejected = world.client.post(web.PREFIX + "/confirm", json={"email": address, "code": wrong})
    accepted = world.client.post(web.PREFIX + "/confirm", json={"email": address, "code": code})

    assert rejected.json() == {"error": "invalid_or_expired", "attempts_left": 4}
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "deleted"
    user = _load(world, user_id)
    assert user.is_deletion_requested
    assert user.scheduled_deletion_at is not None
    assert user.tokens_invalidated_at is not None
    assert user.deleted_at is None

    reused = world.client.post(web.PREFIX + "/confirm", json={"email": address, "code": code})
    assert reused.status_code == 400


def test_unknown_email_sends_nothing(world):
    response = world.client.post(web.PREFIX + "/request", json={"email": "nobody-web@example.com"})

    assert response.status_code == 202
    assert world.email.sent == []


def test_expired_code_is_rejected(world):
    address = f"web-expired-{uuid4().hex}@example.com"
    user_id = _user(world, address)
    world.client.post(web.PREFIX + "/request", json={"email": address})
    code = world.email.code_for(address)

    world.redis.delete(account_keys(user_id)[0])  # what the 5-minute TTL does

    response = world.client.post(web.PREFIX + "/confirm", json={"email": address, "code": code})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_or_expired"
    assert not _load(world, user_id).is_deletion_requested
