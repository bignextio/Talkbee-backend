"""Account deletion against a migrated disposable PostgreSQL database.

Needs CALLS_TEST_DATABASE_URL (a database ending in _test) migrated to head;
skips otherwise. Each test runs in a rolled-back transaction. Redis is an
in-memory stand-in with a controllable clock; emails are captured.
"""
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.api.routes import account_deletion as routes
from app.core import security
from app.core.client_ip import client_ip
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.main import app
from app.models import Call, Host, User, Wallet
from app.models.account_deletion import AccountDeletionEvent, AccountDeletionOtp, DeletedAccountVault
from app.models.host_earning import HostEarning
from app.models.refresh_token import RefreshToken
from app.models.support_ticket import SupportTicket
from app.models.user_profile import UserProfile
from app.models.wallet_transaction import WalletTransaction
from app.schemas.call import StartCallRequest
from app.services.account_deletion_service import (
    add_years,
    delete_account,
    email_hash,
    purge_due_accounts,
)
from app.services.call_service import _prepare_call
from app.services.google_user_service import InactiveUserError, get_or_create_google_user
from app.services.refresh_token_service import register_refresh_token
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change

REQUEST = "/api/v1/account-deletion/request"
CONFIRM = "/api/v1/account-deletion/confirm"


class FakeRedis:
    """Just enough Redis for the limiter: the counter script, SET NX EX and TTL."""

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

    async def ttl(self, key: str) -> int:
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

    async def eval(self, _script, _numkeys, key, limit, window):
        current = int(self.values[key]) if self._alive(key) else 0
        if current >= limit:
            return [0, await self.ttl(key)]
        self.values[key] = current + 1
        if current == 0:
            self.expires[key] = self.now + window
        return [1, await self.ttl(key)]


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable PostgreSQL database ending in _test")
    if "account_deletion_otps" not in inspect(engine).get_table_names():
        engine.dispose()
        pytest.fail("Test database must be migrated through 20261217_0001")
    yield engine
    engine.dispose()


class World:
    def __init__(self, db, client, redis, sent):
        self.db, self.client, self.redis, self.sent = db, client, redis, sent

    def user(self, *, email=None, coins=0, google_id=None, **fields):
        user = User(
            email=email or f"del-{uuid4().hex[:10]}@example.com", name="Tara", is_active=True,
            google_id=google_id or f"g-{uuid4().hex}", **fields,
        )
        self.db.add(user)
        self.db.flush()
        wallet = get_or_create_wallet(self.db, user.id)
        if coins:
            record_locked_wallet_change(self.db, wallet, coins, "credit", f"seed-{uuid4().hex}")
        return user

    def host(self, user):
        host = Host(user_id=user.id, display_name="Host Tara", is_active=True, audio_enabled=True,
                    audio_coins_per_minute=10)
        self.db.add(host)
        self.db.flush()
        return host

    def headers(self, user):
        return {"Authorization": f"Bearer {security.create_access_token(user.id)}"}

    def request(self, email, ip="203.0.113.7"):
        return self.client.post(REQUEST, json={"email": email}, headers={"X-Test-IP": ip})

    def confirm(self, email, otp):
        return self.client.post(CONFIRM, json={"email": email, "otp": otp})

    def code_for(self, email):
        message = next(m for m in reversed(self.sent) if m.to == email and "code" in m.subject)
        return re.search(r"Your code is (\d{6})", message.text).group(1)


@pytest.fixture
def world(pg_engine, monkeypatch):
    monkeypatch.setattr(settings, "ACCOUNT_DELETION_OTP_SECRET", "test-otp-secret")
    monkeypatch.setattr(settings, "ACCOUNT_DELETION_IDENTIFIER_SECRET", "test-identifier-secret")
    monkeypatch.setattr(settings, "TURNSTILE_SECRET", "")
    sent = []
    monkeypatch.setattr(routes, "send_email", lambda message: sent.append(message) or True)
    # TestClient connects from "testclient"; give each request a real address.
    monkeypatch.setattr(routes, "client_ip", lambda request: request.headers.get("x-test-ip", "198.51.100.1"))
    redis = FakeRedis()
    with pg_engine.connect() as connection:
        outer = connection.begin()
        # No migration creates user_profiles yet; create it inside the
        # rolled-back transaction so the purge of profiles is covered.
        UserProfile.__table__.create(connection, checkfirst=True)
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        previous_overrides = app.dependency_overrides.copy()
        previous_redis = getattr(app.state, "redis", None)
        previous_presence = getattr(app.state, "presence_service", None)
        try:
            app.dependency_overrides[get_db] = lambda: db
            app.state.redis = redis
            app.state.presence_service = None
            yield World(db, TestClient(app), redis, sent)
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
            app.state.redis = previous_redis
            app.state.presence_service = previous_presence
            db.close()
            outer.rollback()


# --- requesting a code ------------------------------------------------------------------


def test_known_and_unknown_emails_get_the_same_answer(world):
    w = world
    user = w.user()
    known = w.request(f"  {user.email.upper()} ")
    unknown = w.request("nobody-here@example.com")
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"status": "sent_if_exists", "resend_after": 60}
    assert [m.to for m in w.sent] == [user.email]
    assert "Your EmoTalker account deletion code" == w.sent[0].subject
    assert "expires in 10 minutes" in w.sent[0].text
    otp = w.db.scalar(select(AccountDeletionOtp).where(AccountDeletionOtp.user_id == user.id))
    code = w.code_for(user.email)
    assert otp.attempts_left == 5 and code not in otp.otp_hash and len(otp.otp_hash) == 64
    assert otp.email_hash == email_hash(user.email)


def test_invalid_input(world):
    w = world
    for email in ["", "no-at-sign", "a@b", "two@@example.com", f"{'x' * 250}@example.com", "sp ace@example.com"]:
        response = w.client.post(REQUEST, json={"email": email})
        assert response.status_code == 422 and response.json() == {"error": "invalid_email"}, email
    assert w.client.post(REQUEST, json={}).json() == {"error": "invalid_email"}
    for otp in ["12345", "1234567", "12a456", ""]:
        response = w.confirm("user@example.com", otp)
        assert response.status_code == 422 and response.json() == {"error": "invalid_otp"}, otp


def test_resend_gap_and_hourly_email_limit(world):
    w = world
    user = w.user()
    assert w.request(user.email).status_code == 202
    # Within 60 s: same 202, nothing sent, seconds left reported.
    w.redis.advance(20)
    again = w.request(user.email)
    assert again.status_code == 202 and again.json() == {"status": "sent_if_exists", "resend_after": 40}
    assert len(w.sent) == 1
    w.redis.advance(41)
    assert w.request(user.email).status_code == 202
    w.redis.advance(61)
    assert w.request(user.email).status_code == 202
    assert len(w.sent) == 3
    # A newer code replaces the older ones.
    open_codes = w.db.scalar(select(func.count()).select_from(AccountDeletionOtp).where(
        AccountDeletionOtp.user_id == user.id, AccountDeletionOtp.cancelled_at.is_(None)))
    assert open_codes == 1
    w.redis.advance(61)
    limited = w.request(user.email)
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert int(limited.headers["Retry-After"]) == limited.json()["retry_after"] > 0
    assert len(w.sent) == 3
    # Unknown emails are limited the same way.
    for _ in range(3):
        w.redis.advance(61)
        assert w.request("ghost@example.com").status_code == 202
    w.redis.advance(61)
    assert w.request("ghost@example.com").status_code == 429


def test_ip_limit(world):
    w = world
    for index in range(10):
        assert w.request(f"person{index}@example.com", ip="192.0.2.50").status_code == 202
    limited = w.request("person10@example.com", ip="192.0.2.50")
    assert limited.status_code == 429 and "Retry-After" in limited.headers
    assert w.request("person10@example.com", ip="192.0.2.51").status_code == 202


def test_unavailable_without_secret(world, monkeypatch):
    monkeypatch.setattr(settings, "ACCOUNT_DELETION_OTP_SECRET", "")
    response = world.request("user@example.com")
    assert response.status_code == 503 and response.json() == {"error": "unavailable"}


# --- confirming -------------------------------------------------------------------------


def test_wrong_codes_use_up_attempts_then_even_the_right_code_fails(world):
    w = world
    user = w.user()
    w.request(user.email)
    code = w.code_for(user.email)
    wrong = "000000" if code != "000000" else "111111"
    for left in (4, 3, 2, 1, 0):
        response = w.confirm(user.email, wrong)
        assert response.status_code == 400
        assert response.json() == {"error": "invalid_or_expired", "attempts_left": left}
    response = w.confirm(user.email, code)
    assert response.json() == {"error": "invalid_or_expired", "attempts_left": 0}
    w.db.expire_all()
    assert w.db.get(User, user.id).deleted_at is None


def test_expired_and_missing_codes_fail_the_same_way(world):
    w = world
    user = w.user()
    w.request(user.email)
    code = w.code_for(user.email)
    otp = w.db.scalar(select(AccountDeletionOtp).where(AccountDeletionOtp.user_id == user.id))
    otp.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    w.db.flush()
    assert w.confirm(user.email, code).json() == {"error": "invalid_or_expired", "attempts_left": 0}
    assert w.confirm("ghost@example.com", "123456").json() == {"error": "invalid_or_expired", "attempts_left": 0}


def test_confirm_ip_limit(world):
    w = world
    for _ in range(20):
        assert w.confirm("ghost@example.com", "123456").status_code == 400
    limited = w.confirm("ghost@example.com", "123456")
    assert limited.status_code == 429 and limited.headers["Retry-After"]


def test_right_code_deletes_without_hard_deleting_anything(world):
    w = world
    user = w.user(coins=250)
    host = w.host(user)
    caller = w.user()
    w.db.add(UserProfile(user_id=user.id, username=f"tara{uuid4().hex[:6]}", bio="Hi"))
    refresh = register_refresh_token(w.db, user.id)
    connected = datetime.now(timezone.utc) - timedelta(minutes=2)
    live_call = Call(
        caller_id=caller.id, host_id=host.id, room_name=f"del-{uuid4().hex}", call_type="audio",
        status="accepted", coins_per_minute=10, coins_charged=0, host_earnings_coins=0,
        platform_revenue_coins=0, started_at=connected, connected_at=connected,
    )
    w.db.add(live_call)
    w.db.flush()
    w.db.add(HostEarning(host_id=host.id, call_id=live_call.id, billing_interval=0, coins_earned=40))
    w.db.flush()
    access = w.headers(user)
    original_email = user.email
    ledger_before = w.db.scalar(select(func.count()).select_from(WalletTransaction).where(
        WalletTransaction.user_id == user.id))

    w.request(original_email)
    response = w.confirm(original_email, w.code_for(original_email))
    assert response.status_code == 200 and response.json() == {"status": "deleted"}

    w.db.expire_all()
    stored = w.db.get(User, user.id)
    assert stored is not None and stored.is_active is False and stored.deleted_at is not None
    assert stored.deletion_source == "web_otp" and stored.google_id is None and stored.name is None
    assert stored.email.endswith("@deleted.invalid")
    assert stored.purge_after == add_years(stored.deleted_at, settings.ACCOUNT_DELETION_RETENTION_YEARS)
    vault = w.db.get(DeletedAccountVault, user.id)
    assert vault.email == original_email and vault.name == "Tara"

    # Signed out everywhere.
    assert w.db.scalar(select(RefreshToken).where(RefreshToken.user_id == user.id)).revoked_at is not None
    assert w.client.get("/api/v1/auth/me", headers=access).status_code == 403
    assert w.client.post("/api/v1/auth/refresh", json={"refresh_token": refresh}).status_code in (401, 403)

    # Gone from public view, and can't be called.
    assert w.db.get(Host, host.id).is_active is False
    assert w.client.get(f"/api/v1/hosts/{host.id}").status_code == 404
    assert w.client.get(f"/api/v1/hosts/{host.id}/ratings").status_code == 404
    with pytest.raises(LocalizedHTTPException) as blocked:
        _prepare_call(w.db, caller, StartCallRequest(host_id=host.id, call_type="audio"))
    assert blocked.value.status_code == 400
    w.db.rollback()

    # Live call ended; coins forfeited through the ledger; nothing removed.
    w.db.expire_all()
    assert w.db.get(Call, live_call.id).termination_requested_at is not None
    assert w.db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id)) == 0
    forfeit = w.db.scalar(select(WalletTransaction).where(
        WalletTransaction.user_id == user.id, WalletTransaction.transaction_type == "forfeit_on_deletion"))
    assert forfeit.amount_coins == 250 and forfeit.balance_after == 0
    assert w.db.scalar(select(func.count()).select_from(WalletTransaction).where(
        WalletTransaction.user_id == user.id)) == ledger_before + 1
    assert w.db.get(UserProfile, user.id) is not None

    event = w.db.scalar(select(AccountDeletionEvent).where(AccountDeletionEvent.user_id == user.id))
    assert event.source == "web_otp" and event.result == "deleted" and str(event.ip) == "198.51.100.1"
    assert event.details["coins_forfeited"] == 250 and event.details["calls_terminated"] == 1
    assert event.details["host_unpaid_coins"] == 40 and event.details["finance_review_required"] is True

    assert w.sent[-1].to == original_email and "has been deleted" in w.sent[-1].subject
    # The code can't be used twice, and the email no longer matches anything.
    assert w.confirm(original_email, w.code_for(original_email)).status_code == 400


def test_the_email_can_sign_up_again_unless_the_account_was_banned(world):
    w = world
    user = w.user(google_id="google-returning")
    delete_account(w.db, user, source="in_app")
    again, created = get_or_create_google_user(w.db, {"google_id": "google-returning", "email": user_email(w, user)})
    assert created is True and again.id != user.id

    banned = w.user(google_id="google-banned")
    banned.is_active = False
    w.db.flush()
    email = banned.email
    delete_account(w.db, banned, source="web_otp")
    with pytest.raises(InactiveUserError):
        get_or_create_google_user(w.db, {"google_id": "google-banned-new", "email": email})


def user_email(w, user):
    return w.db.get(DeletedAccountVault, user.id).email


def test_in_app_deletion_uses_the_same_service(world):
    w = world
    user = w.user(coins=30)
    headers = {**w.headers(user), "Accept-Language": "hi"}
    response = w.client.delete("/api/v1/users/me", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"success": True, "message": "आपका खाता हटा दिया गया है", "status": "deleted"}
    w.db.expire_all()
    stored = w.db.get(User, user.id)
    assert stored.deletion_source == "in_app" and stored.is_active is False
    assert w.db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id)) == 0
    assert w.client.delete("/api/v1/users/me", headers=headers).status_code == 403
    assert w.client.delete("/api/v1/users/me").status_code == 401


# --- purge ------------------------------------------------------------------------------


def test_purge_respects_retention_and_legal_hold(world):
    w = world
    due, held, recent = w.user(coins=10), w.user(), w.user()
    w.host(due)
    w.db.add(UserProfile(user_id=due.id, username=f"due{uuid4().hex[:6]}", bio="bio"))
    w.db.add(SupportTicket(user_id=due.id, subject="other", message="My phone is 99999 99999"))
    w.db.flush()
    for user in (due, held, recent):
        delete_account(w.db, user, source="in_app")
    past = datetime.now(timezone.utc) - timedelta(days=1)
    w.db.get(User, due.id).purge_after = past
    held_user = w.db.get(User, held.id)
    held_user.purge_after, held_user.legal_hold = past, True
    w.db.flush()
    ledger = w.db.scalars(select(WalletTransaction.id).where(WalletTransaction.user_id == due.id)).all()

    assert purge_due_accounts(w.db) == 1
    w.db.expire_all()
    purged = w.db.get(User, due.id)
    assert purged.purged_at is not None and purged.deleted_email_hash is None and purged.name is None
    assert w.db.get(DeletedAccountVault, due.id) is None
    assert w.db.get(UserProfile, due.id) is None
    assert w.db.scalar(select(Host.display_name).where(Host.user_id == due.id)) is None
    assert "99999" not in w.db.scalar(select(SupportTicket.message).where(SupportTicket.user_id == due.id))
    assert w.db.scalar(select(AccountDeletionEvent.ip).where(AccountDeletionEvent.user_id == due.id)) is None
    # Financial records stay, untouched.
    assert w.db.scalars(select(WalletTransaction.id).where(WalletTransaction.user_id == due.id)).all() == ledger
    assert w.db.get(User, held.id).purged_at is None and w.db.get(DeletedAccountVault, held.id) is not None
    assert w.db.get(User, recent.id).purged_at is None
    assert purge_due_accounts(w.db) == 0


# --- CORS and client IP -----------------------------------------------------------------


def test_cors_allows_the_website_on_these_endpoints_only(world):
    w = world
    preflight = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    ok = w.client.options(REQUEST, headers={"Origin": "https://emotalker.com", **preflight})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "https://emotalker.com"
    assert "access-control-allow-credentials" not in ok.headers
    evil = w.client.options(REQUEST, headers={"Origin": "https://evil.example", **preflight})
    assert evil.headers.get("access-control-allow-origin") is None
    response = w.client.post(REQUEST, json={"email": "x@example.com"}, headers={"Origin": "https://www.emotalker.com"})
    assert response.headers["access-control-allow-origin"] == "https://www.emotalker.com"
    assert "retry-after" in response.headers["access-control-expose-headers"].lower()
    other = w.client.options("/api/v1/auth/me", headers={"Origin": "https://emotalker.com", **preflight})
    assert other.headers.get("access-control-allow-origin") is None


def _request(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


def test_client_ip_trusts_forwarded_for_only_from_proxies():
    proxies = ["10.0.0.0/8"]
    assert client_ip(_request("203.0.113.9", "1.2.3.4"), proxies) == "203.0.113.9"
    assert client_ip(_request("10.0.0.5", "1.2.3.4"), proxies) == "1.2.3.4"
    assert client_ip(_request("10.0.0.5", "9.9.9.9, 1.2.3.4, 10.0.0.7"), proxies) == "1.2.3.4"
    assert client_ip(_request("10.0.0.5"), proxies) == "10.0.0.5"
    assert client_ip(_request("10.0.0.5", "1.2.3.4"), []) == "10.0.0.5"
