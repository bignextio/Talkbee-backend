"""Bank verification (Cashfree Reverse Penny Drop) status API against PostgreSQL.

Cashfree is replaced by httpx.MockTransport: no real request or payment.
Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""

import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import AdminAuditLog, AdminUser, Host, User
from app.models.bank_verification import BankVerification
from app.services import bank_verification_service as bank
from app.services.cashfree_client import CashfreeClient, get_cashfree_client
from app.services.kyc_crypto import KycCrypto
from app.services.kyc_verification_service import BANK_ACCOUNT_CONTEXT

SECRET = "cf-rpd-test-secret"
ACCOUNT = "26291800001191"


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "bank_verifications" not in inspect(engine).get_table_names():
        pytest.skip("bank_verifications is not migrated in the test database")
    yield engine
    engine.dispose()


class FakeRedis:
    def __init__(self):
        self.allowed = True

    async def eval(self, script, numkeys, key, max_requests, window):
        return (1, window) if self.allowed else (0, 120)


class Cashfree:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.responses: list = []

    def handler(self, request):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body)


def _success(verification_id, **changes):
    return {"bank_account": ACCOUNT, "ifsc": "YESB0000262", "upi": "success@upi", "name_at_bank": "JOHN DOE",
            "verification_id": verification_id, "ref_id": "33", "utr": "334512", "status": "SUCCESS",
            "name_match_score": "90", "name_match_result": "GOOD_PARTIAL_MATCH",
            "added_on": "2026-12-23T12:34:47+05:30", "processed_on": "2026-12-23T12:36:02+05:30",
            "penny_collected_on": "2026-12-23T12:35:10+05:30", "reversal_status": "PENDING",
            "account_type": "SAVINGS", **changes}


@pytest.fixture
def env(pg_engine, monkeypatch):
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_ID", "cf-id")
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", SecretStr(SECRET))
    monkeypatch.setattr(settings, "KYC_ENCRYPTION_KEY", SecretStr("cd" * 32))
    monkeypatch.setattr(settings, "CASHFREE_ENV", "sandbox")
    monkeypatch.setattr(settings, "BANK_VERIFICATION_STATUS_RETRIES", 1)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(bank.asyncio, "sleep", no_sleep)

    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")

        def make_user(label, *, host=True):
            user = User(email=f"rpd-{label}-{uuid4().hex}@example.test", name=label.title())
            db.add(user)
            db.flush()
            if host:
                db.add(Host(user_id=user.id))
            db.commit()
            return user

        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol", host=False)
        admins = {}
        for role in ("super_admin", "finance", "support"):
            admins[role] = AdminUser(email=f"{role}-{uuid4().hex}@example.test", hashed_password="x", name=role, role=role)
            db.add(admins[role])
        db.commit()
        cashfree, redis = Cashfree(), FakeRedis()
        state = {"user": alice, "admin": admins["super_admin"]}
        client = CashfreeClient(settings, transport=httpx.MockTransport(cashfree.handler))

        def verification(user=alice, **values):
            record = BankVerification(user_id=user.id, verification_id=f"rpd_{uuid4().hex}", environment="sandbox", **values)
            db.add(record)
            db.commit()
            return record

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: state["user"]
        app.dependency_overrides[get_current_admin] = lambda: state["admin"]
        app.dependency_overrides[get_cashfree_client] = lambda: client
        previous_redis = getattr(app.state, "redis", None)
        app.state.redis = redis
        try:
            yield {"api": TestClient(app), "db": db, "cashfree": cashfree, "redis": redis, "state": state,
                   "alice": alice, "bob": bob, "carol": carol, "admins": admins, "verification": verification}
        finally:
            app.dependency_overrides.clear()
            app.state.redis = previous_redis
            db.close()
            try:
                outer.rollback()
            except OperationalError:
                pass


def _refresh(env, record):
    return env["api"].get(f"/api/v1/bank-verification/{record.verification_id}/refresh")


def test_successful_verification_is_stored_encrypted_and_masked(env):
    record = env["verification"]()
    env["cashfree"].responses.append((200, _success(record.verification_id)))

    response = _refresh(env, record)

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["status"], data["reversal_status"], data["refreshed"], data["is_final"]) == (
        "SUCCESS", "PENDING", True, False)
    assert data["masked_bank_account"] == "XXXXXXXXXX1191"
    assert data["status_display"] == {"value": "SUCCESS", "label": "Verified", "tone": "success"}
    assert (data["ifsc"], data["name_at_bank"], data["utr"], data["ref_id"]) == ("YESB0000262", "JOHN DOE", "334512", "33")
    assert ACCOUNT not in response.text and SECRET not in response.text

    request = env["cashfree"].requests[0]
    assert request.url.path == "/verification/remitter/status"
    assert request.url.params["verification_id"] == record.verification_id
    assert request.headers["x-client-secret"] == SECRET

    env["db"].expire_all()
    stored = env["db"].get(BankVerification, record.id)
    assert stored.last_checked_at is not None and stored.error_code is None
    assert KycCrypto(settings).decrypt(stored.bank_account_encrypted, context=BANK_ACCOUNT_CONTEXT) == ACCOUNT

    shown = env["api"].get(f"/api/v1/bank-verification/{record.verification_id}")
    assert shown.status_code == 200 and shown.json()["data"]["status"] == "SUCCESS"
    assert len(env["cashfree"].requests) == 1  # GET reads storage only


def test_pending_verification_stays_open(env):
    record = env["verification"]()
    env["cashfree"].responses.append((200, {"verification_id": record.verification_id, "ref_id": "213265",
                                            "status": "CREATED", "added_on": "2026-12-23T12:34:47+05:30",
                                            "account_type": ""}))
    data = _refresh(env, record).json()["data"]
    assert (data["status"], data["is_final"], data["masked_bank_account"], data["ref_id"]) == (
        "CREATED", False, None, "213265")


@pytest.mark.parametrize("status", ["FAILURE", "EXPIRED"])
def test_failed_and_expired_are_final_and_not_fetched_again(env, status):
    record = env["verification"]()
    env["cashfree"].responses.append((200, {"verification_id": record.verification_id, "status": status,
                                            "name_match_score": "0"}))
    first = _refresh(env, record).json()["data"]
    assert (first["status"], first["is_final"]) == (status, True)

    again = _refresh(env, record).json()["data"]
    assert again["refreshed"] is False and len(env["cashfree"].requests) == 1


@pytest.mark.parametrize("reversal,final", [("TRANSFER_SUCCESS", True), ("PENDING", False), ("TRANSFER_INITIATED", False)])
def test_reversal_status(env, reversal, final):
    record = env["verification"](status="SUCCESS")
    env["cashfree"].responses.append((200, _success(record.verification_id, reversal_status=reversal)))
    data = _refresh(env, record).json()["data"]
    assert (data["reversal_status"], data["is_final"]) == (reversal, final)


def test_invalid_credentials_leave_the_status_unchanged(env):
    record = env["verification"]()
    env["cashfree"].responses.append((401, {"type": "authentication_error", "code": "authentication_failed",
                                            "message": "Invalid clientId and clientSecret combination"}))
    response = _refresh(env, record)
    assert response.status_code == 503 and SECRET not in response.text
    assert len(env["cashfree"].requests) == 1  # not retried
    env["db"].expire_all()
    stored = env["db"].get(BankVerification, record.id)
    assert (stored.status, stored.error_code) == ("CREATED", "authentication_failed")
    assert stored.last_checked_at is not None


def test_timeout_is_retried_then_reported(env):
    record = env["verification"]()
    env["cashfree"].responses.extend([httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")])
    response = _refresh(env, record)
    assert response.status_code == 504 and len(env["cashfree"].requests) == 2
    env["db"].expire_all()
    assert env["db"].get(BankVerification, record.id).error_code == "provider_timeout"


def test_unknown_reference_at_cashfree_is_not_found(env):
    record = env["verification"]()
    env["cashfree"].responses.append((400, {"type": "validation_error", "code": "invalid_request",
                                            "message": "Please enter a valid verification_id"}))
    assert _refresh(env, record).status_code == 404


def test_malformed_identifier_is_rejected_before_cashfree(env):
    assert env["api"].get("/api/v1/bank-verification/bad%20id/refresh").status_code == 422
    assert env["api"].get(f"/api/v1/bank-verification/{'x' * 51}").status_code == 422
    assert env["cashfree"].requests == []


def test_another_users_verification_is_not_found(env):
    record = env["verification"](user=env["bob"])
    assert env["api"].get(f"/api/v1/bank-verification/{record.verification_id}").status_code == 404
    assert _refresh(env, record).status_code == 404
    assert env["cashfree"].requests == []


def test_non_hosts_and_anonymous_callers_are_refused(env):
    record = env["verification"]()
    env["state"]["user"] = env["carol"]
    assert env["api"].get(f"/api/v1/bank-verification/{record.verification_id}").status_code == 403
    del app.dependency_overrides[get_current_user]
    assert env["api"].get(f"/api/v1/bank-verification/{record.verification_id}").status_code in (401, 403)


def test_a_response_for_another_request_is_not_stored(env):
    record = env["verification"]()
    env["cashfree"].responses.append((200, _success("rpd_someone_else")))
    assert _refresh(env, record).status_code == 502
    env["db"].expire_all()
    stored = env["db"].get(BankVerification, record.id)
    assert (stored.status, stored.masked_bank_account, stored.error_code) == ("CREATED", None, "mismatched_response")


def test_database_update_failure_returns_503_and_keeps_the_old_status(env, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    record = env["verification"]()
    env["cashfree"].responses.append((200, _success(record.verification_id)))

    def broken(*args, **kwargs):
        raise SQLAlchemyError("disk full")

    monkeypatch.setattr(bank, "apply_status", broken)
    response = _refresh(env, record)
    assert response.status_code == 503
    env["db"].expire_all()
    assert env["db"].get(BankVerification, record.id).status == "CREATED"


def test_refresh_is_rate_limited(env):
    record = env["verification"]()
    env["redis"].allowed = False
    response = _refresh(env, record)
    assert response.status_code == 429 and response.headers["Retry-After"] == "120"
    assert env["cashfree"].requests == []


def test_admins_with_permission_see_masked_details_and_reads_are_audited(env):
    record = env["verification"](status="SUCCESS", masked_bank_account="XXXXXXXXXX1191",
                                 bank_account_encrypted=KycCrypto(settings).encrypt(ACCOUNT, context=BANK_ACCOUNT_CONTEXT))
    api = env["api"]
    env["state"]["admin"] = env["admins"]["finance"]

    listed = api.get("/api/v1/admin/bank-verifications", params={"user_id": str(env["alice"].id)})
    assert listed.status_code == 200
    items = listed.json()["data"]["items"]
    assert [i["verification_id"] for i in items] == [record.verification_id]
    assert items[0]["user"]["name"] == "Alice" and items[0]["masked_bank_account"] == "XXXXXXXXXX1191"
    assert ACCOUNT not in listed.text

    detail = api.get(f"/api/v1/admin/bank-verifications/{record.verification_id}")
    assert detail.status_code == 200 and detail.json()["data"]["status_display"]["tone"] == "success"
    audit = env["db"].scalar(select(AdminAuditLog).where(AdminAuditLog.action == "bank_verification.read",
                                                         AdminAuditLog.target_id == str(env["alice"].id)))
    assert audit is not None

    env["state"]["admin"] = env["admins"]["support"]
    assert api.get("/api/v1/admin/bank-verifications").status_code == 403
