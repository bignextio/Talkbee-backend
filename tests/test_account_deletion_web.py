"""Website account deletion endpoints, with fake Redis and a mocked OTP service."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import account_deletion_web as web
from app.core.client_ip import client_ip
from app.core.config import settings
from app.services.account_deletion_otp_service import DeletionOTPAccountNotAllowedError
from app.services.account_deletion_otp_store import InvalidDeletionOTPError
from app.services.account_deletion_service import AccountDeletionActiveCallError
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

SECRET = "ab" * 32
REQUEST = "/api/v1/account-deletion/request"
CONFIRM = "/api/v1/account-deletion/confirm"


class FakeRedis:
    """The parts of async Redis the endpoints use, with a movable clock."""

    def __init__(self):
        self.now = 0.0
        self.values: dict[str, int | str] = {}
        self.expires: dict[str, float] = {}

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def _alive(self, key: str) -> bool:
        if key in self.expires and self.expires[key] <= self.now:
            self.values.pop(key, None)
            self.expires.pop(key, None)
        return key in self.values

    async def ttl(self, key):
        if not self._alive(key):
            return -2
        return int(self.expires[key] - self.now) if key in self.expires else -1

    async def set(self, key, value, ex=None, nx=False):
        if nx and self._alive(key):
            return None
        self.values[key] = value
        if ex:
            self.expires[key] = self.now + ex
        return True

    async def delete(self, key):
        existed = self._alive(key)
        self.values.pop(key, None)
        self.expires.pop(key, None)
        return int(existed)

    async def eval(self, script, _numkeys, key, *args):
        current = int(self.values[key]) if self._alive(key) else 0
        if script == RATE_LIMIT_SCRIPT:
            limit, window = args
            if current >= limit:
                return [0, await self.ttl(key)]
            self.values[key] = current + 1
            if current == 0:
                self.expires[key] = self.now + window
            return [1, await self.ttl(key)]
        assert script == web.ATTEMPT_SCRIPT
        self.values[key] = current + 1
        if current == 0:
            self.expires[key] = self.now + args[0]
        return current + 1


class World:
    def __init__(self, monkeypatch):
        for name, value in {
            "ACCOUNT_DELETION_EMAIL_ENABLED": True,
            "EMAIL_PROVIDER": "resend",
            "RESEND_ENABLED": True,
            "ACCOUNT_DELETION_OTP_SECRET": SimpleNamespace(get_secret_value=lambda: SECRET),
            "ACCOUNT_DELETION_TRUSTED_PROXIES": "",
        }.items():
            monkeypatch.setattr(settings, name, value)

        self.redis = FakeRedis()
        self.users: dict[str, SimpleNamespace] = {}
        self.service = Mock()
        self.service.verify_otp.return_value = "t" * 43
        self.db = Mock()
        self.scheduled = Mock(
            return_value=SimpleNamespace(
                model_dump=lambda mode: {"scheduled_deletion_at": "2027-01-15T10:00:00Z"}
            )
        )

        def services():
            yield self.service

        monkeypatch.setattr(web, "SessionLocal", lambda: self.db)
        monkeypatch.setattr(web, "_find_user", lambda db, email, lock=False: self.users.get(email))
        monkeypatch.setattr(web, "get_account_deletion_otp_service", services)
        monkeypatch.setattr(web, "request_account_deletion", self.scheduled)

        app = FastAPI()
        app.include_router(web.router)
        app.state.redis = self.redis
        self.client = TestClient(app)

    def user(self, email="person@example.com"):
        self.users[email] = SimpleNamespace(id=uuid4(), email=email)
        return self.users[email]

    def request(self, email="person@example.com", **headers):
        return self.client.post(REQUEST, json={"email": email}, headers=headers)

    def confirm(self, code="123456", email="person@example.com"):
        return self.client.post(CONFIRM, json={"email": email, "code": code})


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def test_same_reply_whether_or_not_the_account_exists(world):
    world.user("person@example.com")

    known = world.request("Person@Example.com")
    unknown = world.request("nobody@example.com")

    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"status": "sent_if_exists", "resend_after": 60}
    assert known.headers["cache-control"] == "no-store"
    world.service.send_otp.assert_called_once()
    assert world.service.send_otp.call_args.kwargs["submitted_email"] == "person@example.com"


def test_send_failures_do_not_change_the_reply(world):
    world.user()
    world.service.send_otp.side_effect = RuntimeError("provider down")

    response = world.request()

    assert response.status_code == 202
    assert response.json()["status"] == "sent_if_exists"


@pytest.mark.parametrize("body", [{}, {"email": ""}, {"email": "no-at-sign"}, {"email": 5}, []])
def test_invalid_email_is_rejected(world, body):
    response = world.client.post(REQUEST, json=body)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_email"}


def test_resend_gap_then_email_limit(world):
    world.user()
    assert world.request().json()["resend_after"] == 60

    world.redis.advance(20)
    early = world.request()
    assert early.status_code == 202
    assert early.json()["resend_after"] == 40
    assert world.service.send_otp.call_count == 1

    for _ in range(2):
        world.redis.advance(61)
        assert world.request().status_code == 202
    assert world.service.send_otp.call_count == 3

    world.redis.advance(61)
    limited = world.request()
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert int(limited.headers["retry-after"]) == limited.json()["retry_after"] > 0


def test_ip_limit_applies_to_unknown_emails_too(world):
    for index in range(10):
        assert world.request(f"user{index}@example.com").status_code == 202

    response = world.request("another@example.com")

    assert response.status_code == 429


def test_unconfigured_secret_is_unavailable(world, monkeypatch):
    monkeypatch.setattr(
        settings, "ACCOUNT_DELETION_OTP_SECRET", SimpleNamespace(get_secret_value=lambda: "short")
    )

    assert world.request().status_code == 503
    assert world.confirm().json() == {"error": "unavailable"}


def test_disabled_email_is_unavailable(world, monkeypatch):
    monkeypatch.setattr(settings, "RESEND_ENABLED", False)

    assert world.request().status_code == 503


def test_confirm_schedules_deletion(world):
    user = world.user()

    response = world.confirm()

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "status": "deleted",
        "scheduled_deletion_at": "2027-01-15T10:00:00Z",
        "recovery_days": 30,
    }
    world.service.verify_otp.assert_called_once_with(user=user, otp="123456")
    args, kwargs = world.scheduled.call_args
    assert args[1] == user.id
    assert args[2].deletion_authorization_token.get_secret_value() == "t" * 43
    assert kwargs["otp_service"] is world.service
    world.db.commit.assert_called_once()


def test_wrong_codes_count_down_then_stop_checking(world):
    world.user()
    world.service.verify_otp.side_effect = InvalidDeletionOTPError("wrong")

    left = [world.confirm().json()["attempts_left"] for _ in range(5)]
    blocked = world.confirm()

    assert left == [4, 3, 2, 1, 0]
    assert blocked.status_code == 400
    assert blocked.json() == {"error": "invalid_or_expired", "attempts_left": 0}
    assert world.service.verify_otp.call_count == 5
    world.db.commit.assert_not_called()


def test_unknown_email_counts_attempts_the_same_way(world):
    world.user("known@example.com")
    world.service.verify_otp.side_effect = InvalidDeletionOTPError("wrong")

    known = world.confirm(email="known@example.com")
    unknown = world.confirm(email="unknown@example.com")

    assert known.status_code == unknown.status_code == 400
    assert known.json() == unknown.json() == {"error": "invalid_or_expired", "attempts_left": 4}


def test_new_code_resets_attempts(world):
    world.user()
    world.service.verify_otp.side_effect = InvalidDeletionOTPError("wrong")
    for _ in range(5):
        world.confirm()

    world.request()

    assert world.confirm().json()["attempts_left"] == 4


def test_ineligible_account_looks_like_a_wrong_code(world):
    world.user()
    world.service.verify_otp.side_effect = DeletionOTPAccountNotAllowedError("pending")

    response = world.confirm()

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_or_expired"


def test_active_call_is_a_conflict(world):
    world.user()
    world.scheduled.side_effect = AccountDeletionActiveCallError("in call")

    response = world.confirm()

    assert response.status_code == 409
    assert response.json() == {"error": "active_call"}
    world.db.rollback.assert_called()


@pytest.mark.parametrize("code", ["12345", "1234567", "abcdef", 123456, None])
def test_malformed_code_is_rejected(world, code):
    response = world.client.post(CONFIRM, json={"email": "person@example.com", "code": code})

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request"}


def test_confirm_ip_limit(world):
    world.service.verify_otp.side_effect = InvalidDeletionOTPError("wrong")
    for index in range(20):
        assert world.confirm(email=f"user{index}@example.com").status_code == 400

    assert world.confirm(email="user99@example.com").status_code == 429


def test_logs_mask_the_email(world, caplog):
    world.user()
    caplog.set_level("INFO", logger=web.__name__)

    world.request()
    world.confirm()

    assert "person@example.com" not in caplog.text
    assert "p***@example.com" in caplog.text
    assert "123456" not in caplog.text


def test_mask_email():
    assert web.mask_email("tamil@example.com") == "t***@example.com"
    assert web.mask_email("broken") == "***"


def _request(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers={k.decode(): v.decode() for k, v in headers},
    )


def test_client_ip_ignores_forwarded_for_from_untrusted_peers():
    assert client_ip(_request("203.0.113.9", "1.2.3.4"), []) == "203.0.113.9"
    assert client_ip(_request("203.0.113.9", "1.2.3.4"), ["10.0.0.0/8"]) == "203.0.113.9"


def test_client_ip_walks_trusted_proxies():
    request = _request("10.0.0.2", "1.2.3.4, 198.51.100.7, 10.0.0.5")

    assert client_ip(request, ["10.0.0.0/8"]) == "198.51.100.7"


def test_cors_allows_the_website_only_on_these_paths():
    from app.main import app

    client = TestClient(app)
    preflight = {
        "Origin": "https://emotalker.com",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    }

    allowed = client.options(REQUEST, headers=preflight)
    other_origin = client.options(REQUEST, headers={**preflight, "Origin": "https://evil.example"})
    other_path = client.options("/api/v1/account/delete-request", headers=preflight)

    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://emotalker.com"
    assert "access-control-allow-credentials" not in allowed.headers
    assert other_origin.status_code == 400
    assert other_path.headers.get("access-control-allow-origin") != "https://emotalker.com"


def test_otp_dependency_plaintext_private_redis_requires_opt_in(monkeypatch):
    from app.core import account_deletion_otp_dependencies as deps
    from app.core.exceptions import LocalizedHTTPException

    monkeypatch.setattr(deps.settings, "ACCOUNT_DELETION_OTP_SECRET", SecretStr("ab" * 32))
    monkeypatch.setattr(deps.settings, "REDIS_URL", "redis://redis-internal:6379/0")

    monkeypatch.setattr(deps.settings, "ACCOUNT_DELETION_ALLOW_PLAINTEXT_REDIS", False)
    with pytest.raises(LocalizedHTTPException):
        next(deps.get_account_deletion_otp_service())

    monkeypatch.setattr(deps.settings, "ACCOUNT_DELETION_ALLOW_PLAINTEXT_REDIS", True)
    services = deps.get_account_deletion_otp_service()
    assert next(services) is not None
    services.close()
