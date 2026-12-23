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


# ------------------------------------------------------------------ start

QR = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


def _created(verification_id):
    return {"verification_id": verification_id, "ref_id": 100173,
            "upi_link": "upi://pay?pa=yespay.cpisprod01@yesbankltd&am=1.00&cu=INR&tr=100173",
            "gpay": "tez://upi/pay?pa=x@y&am=1.00", "phonepe": "phonepe://pay?pa=x@y&am=1.00", "qr_code": QR}


class EchoCreate:
    """Answers the create call with links for whatever verification_id was sent."""

    def __init__(self, cashfree):
        self.cashfree = cashfree

    def __call__(self, request):
        import json

        self.cashfree.requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json=_created(json.loads(request.content)["verification_id"]))
        status, body = self.cashfree.responses.pop(0)
        return httpx.Response(status, json=body)


@pytest.fixture
def start_env(env, monkeypatch):
    client = CashfreeClient(settings, transport=httpx.MockTransport(EchoCreate(env["cashfree"])))
    app.dependency_overrides[get_cashfree_client] = lambda: client
    return env


def _start(env, consent=True):
    return env["api"].post("/api/v1/bank-verification", json={"consent": consent})


def _pan(env, user, name="JOHN DOE"):
    from datetime import datetime, timezone

    from app.models.kyc_verification import PanVerification

    env["db"].add(PanVerification(
        user_id=user.id, verification_id=f"pan_{uuid4().hex}", verification_method="DIRECT",
        verification_status="VERIFIED", environment="sandbox", consent_given=True,
        consent_timestamp=datetime.now(timezone.utc), registered_name=name, name_match_result="EXACT_MATCH",
        verified_at=datetime.now(timezone.utc),
    ))
    env["db"].commit()


def test_start_returns_payment_links_and_sends_the_pan_name(start_env):
    env = start_env
    _pan(env, env["alice"])
    response = _start(env)
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["status"], data["reused"], data["ref_id"]) == ("CREATED", False, "100173")
    assert data["payment"]["upi_link"].startswith("upi://pay") and data["payment"]["qr_code"] == QR
    assert data["payment"]["valid_until"]
    import json

    sent = json.loads(env["cashfree"].requests[0].content)
    assert sent == {"verification_id": data["verification_id"], "name": "JOHN DOE"}

    shown = env["api"].get(f"/api/v1/bank-verification/{data['verification_id']}").json()["data"]
    assert shown["payment"]["phonepe"].startswith("phonepe://")


def test_start_needs_consent(start_env):
    assert _start(start_env, consent=False).status_code == 422
    assert start_env["cashfree"].requests == []


def test_an_open_request_is_reused_not_duplicated(start_env):
    env = start_env
    first = _start(env).json()["data"]
    second = _start(env).json()["data"]
    assert second["reused"] is True and second["verification_id"] == first["verification_id"]
    assert sum(r.method == "POST" for r in env["cashfree"].requests) == 1


def test_an_expired_link_is_checked_then_replaced(start_env):
    from datetime import datetime, timedelta, timezone

    env = start_env
    old = env["verification"](payment_links={"upi_link": "upi://pay?x"},
                              valid_until=datetime.now(timezone.utc) - timedelta(minutes=1))
    env["cashfree"].responses.append((200, {"verification_id": old.verification_id, "status": "CREATED"}))

    data = _start(env).json()["data"]

    assert data["reused"] is False and data["verification_id"] != old.verification_id
    env["db"].expire_all()
    stale = env["db"].get(BankVerification, old.id)
    assert (stale.status, stale.error_code, stale.payment_links) == ("EXPIRED", "superseded", None)


def test_a_request_paid_at_the_last_minute_is_kept(start_env):
    from datetime import datetime, timedelta, timezone

    env = start_env
    old = env["verification"](payment_links={"upi_link": "upi://pay?x"},
                              valid_until=datetime.now(timezone.utc) - timedelta(minutes=1))
    env["cashfree"].responses.append((200, _success(old.verification_id)))

    data = _start(env).json()["data"]

    assert (data["verification_id"], data["status"], data["reused"]) == (old.verification_id, "SUCCESS", True)
    assert not any(r.method == "POST" for r in env["cashfree"].requests)


def test_a_failed_create_closes_the_request(env):
    env["cashfree"].responses.extend([(422, {"type": "validation_error", "code": "insufficient_balance"})] * 2)
    response = _start(env)
    assert response.status_code == 503
    record = env["db"].scalar(select(BankVerification).where(BankVerification.user_id == env["alice"].id))
    assert (record.status, record.error_code) == ("EXPIRED", "insufficient_balance")
    assert _start(env).status_code == 503  # a new attempt is allowed (and fails the same way here)
    assert len(env["cashfree"].requests) == 2


def test_start_is_rate_limited(start_env):
    start_env["redis"].allowed = False
    assert _start(start_env).status_code == 429
    assert start_env["cashfree"].requests == []


# ------------------------------------------------------- KYC and payouts

def _paid(env, user, name="JOHN DOE"):
    return env["verification"](
        user=user, status="SUCCESS", reversal_status="TRANSFER_SUCCESS", upi="john@okaxis", name_at_bank=name,
        masked_bank_account="XXXXXXXXXX1191", ifsc="YESB0000262",
        bank_account_encrypted=KycCrypto(settings).encrypt(ACCOUNT, context=BANK_ACCOUNT_CONTEXT),
    )


def test_pan_and_a_paid_bank_check_make_kyc_verified(env):
    from app.services.kyc_verification_service import kyc_summary

    _pan(env, env["alice"])
    bank_record = _paid(env, env["alice"])
    summary = kyc_summary(env["db"], user_id=env["alice"].id)
    assert summary["kyc_status"] == "VERIFIED"
    assert summary["payout_account"]["method"] == "BANK_ACCOUNT"
    assert summary["payout_account"]["vpa"] == "john@okaxis"
    assert summary["payout_account"]["bank_verification_id"] == bank_record.id
    assert summary["bank"]["status"] == "SUCCESS"

    status = env["api"].get("/api/v1/verification/kyc/status").json()["data"]
    assert status["kyc_status"] == "VERIFIED" and status["payout_account"]["masked_bank_account"] == "XXXXXXXXXX1191"
    assert "bank_verification_id" not in status["payout_account"]


def test_a_bank_name_that_does_not_match_the_pan_is_not_enough(env):
    from app.services.kyc_verification_service import kyc_summary

    _pan(env, env["alice"], name="JOHN DOE")
    _paid(env, env["alice"], name="SOMEONE ELSE ENTIRELY")
    summary = kyc_summary(env["db"], user_id=env["alice"].id)
    assert (summary["kyc_status"], summary["payout_account"]) == ("PARTIALLY_VERIFIED", None)


def test_an_unpaid_request_is_pending(env):
    from app.services.kyc_verification_service import kyc_summary

    env["verification"]()
    assert kyc_summary(env["db"], user_id=env["alice"].id)["kyc_status"] == "PENDING"


def test_payout_goes_to_the_upi_id_the_rupee_came_from(env, monkeypatch):
    from app.models.host_payout import HostPayout
    from app.services import host_payout_service as payouts

    monkeypatch.setattr(settings, "PAYOUTS_ENABLED", True)
    monkeypatch.setattr(payouts, "earnings_balance", lambda db, host_id, now=None: {
        "available_paise": 100000, "on_hold_paise": 0, "in_payout_paise": 0, "withdrawn_paise": 0})
    _pan(env, env["alice"])
    bank_record = _paid(env, env["alice"])

    payout = payouts.request_payout(env["db"], user_id=env["alice"].id, amount_paise=60000)

    stored = env["db"].get(HostPayout, payout.id)
    assert (stored.vpa, stored.bank_verification_id, stored.upi_verification_id) == (
        "john@okaxis", bank_record.id, None)
    assert stored.beneficiary_name == "JOHN DOE"
