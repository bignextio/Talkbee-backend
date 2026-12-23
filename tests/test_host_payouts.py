"""Global pricing, rupee host earnings and Cashfree host payouts.

Pure tests need nothing. API tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database. Cashfree is replaced
by httpx.MockTransport: no real money moves.
"""

import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.admin_dependencies import get_current_admin
from app.core.config import Settings, settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.call import Call
from app.models.host_earning import HostEarning
from app.models.host_payout import HostPayout
from app.models.kyc_verification import UpiVerification
from app.services import billing_service
from app.services import host_payout_service as payouts
from app.services.billing_service import calculate_call_charge
from app.services.cashfree_payout_client import (
    CashfreePayoutClient,
    get_cashfree_payout_client,
    payout_signature,
    verify_webhook_signature,
)
from app.services.pricing_service import host_share, pricing_summary
from app.services.wallet_service import record_locked_wallet_change
from app.models.wallet import Wallet

SECRET = "cf-payout-test-secret"
VPA = "john.doe@okaxis"


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("rate", "percent", "paise"), [(10, 50, 500), (15, 50, 750), (20, 70, 1400), (9, 50, 450)])
def test_host_share_is_exact_in_paise(rate, percent, paise, monkeypatch):
    monkeypatch.setattr(settings, "HOST_EARNINGS_PERCENT", percent)
    split = host_share(rate)
    assert split["host_paise"] == paise
    assert split["host_coins"] + split["platform_coins"] == rate


def test_call_charge_keeps_its_coin_split_and_follows_percent(monkeypatch):
    assert calculate_call_charge(10) == {"caller_charge": 10, "host_earnings": 5, "platform_revenue": 5}
    monkeypatch.setattr(settings, "HOST_EARNINGS_PERCENT", 70)
    assert calculate_call_charge(10) == {"caller_charge": 10, "host_earnings": 7, "platform_revenue": 3}


def test_pricing_summary_uses_env_prices(monkeypatch):
    monkeypatch.setattr(settings, "CALL_AUDIO_COINS_PER_MINUTE", 12)
    monkeypatch.setattr(settings, "CALL_VIDEO_COINS_PER_MINUTE", 25)
    data = pricing_summary()
    assert (data["audio_coins_per_minute"], data["video_coins_per_minute"]) == (12, 25)
    assert (data["audio_inr_per_minute"], data["video_inr_per_minute"]) == (Decimal("12.00"), Decimal("25.00"))


def test_payout_limits_are_validated():
    with pytest.raises(ValidationError):
        Settings(PAYOUT_MIN_AMOUNT_INR=1000, PAYOUT_MAX_AMOUNT_INR=500)
    with pytest.raises(ValidationError):
        Settings(HOST_EARNINGS_PERCENT=101)


@pytest.mark.parametrize(("status", "code", "expected"), [
    ("SUCCESS", "COMPLETED", "PAID"),
    ("SUCCESS", "SENT_TO_BENEFICIARY", "PROCESSING"),
    ("RECEIVED", "RECEIVED", "PROCESSING"),
    ("PENDING", "SENT_TO_BANK", "PROCESSING"),
    ("APPROVAL_PENDING", "MANUAL_APPROVAL_REQUIRED", "PROCESSING"),
    ("FAILED", "INVALID_BENE_VPA", "FAILED"),
    ("REJECTED", "INSUFFICIENT_BALANCE", "FAILED"),
    ("MANUALLY_REJECTED", "MANUALLY_REJECTED", "FAILED"),
    ("REVERSED", "RETURNED_FROM_BENEFICIARY", "REVERSED"),
    (None, None, "PROCESSING"),
])
def test_cashfree_status_mapping(status, code, expected):
    assert payouts.map_transfer_status(status, code) == expected


@pytest.mark.parametrize(("names", "expected"), [
    (("JOHN  DOE",), "JOHN DOE"),
    (("Mr. A.K. Rao-2",), "Mr A K Rao"),
    (("1234", None, "Jane"), "Jane"),
    ((None, ""), "EmoTalker Host"),
])
def test_beneficiary_name_is_letters_and_spaces(names, expected):
    assert payouts.beneficiary_name(*names) == expected


def test_transfer_id_fits_cashfree_rules():
    transfer_id = payouts.new_transfer_id()
    assert len(transfer_id) <= 40 and transfer_id.isalnum()


def test_webhook_signature():
    body = b'{"type":"TRANSFER_SUCCESS"}'
    good = base64.b64encode(hmac.new(SECRET.encode(), b"1700000000" + body, hashlib.sha256).digest()).decode()
    assert verify_webhook_signature(body, "1700000000", good, SECRET)
    assert not verify_webhook_signature(body + b" ", "1700000000", good, SECRET)
    assert not verify_webhook_signature(body, "1700000001", good, SECRET)
    assert not verify_webhook_signature(body, None, good, SECRET)
    assert not verify_webhook_signature(body, "1700000000", good, "")


def test_2fa_signature_decrypts_to_client_id_and_time():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signature = payout_signature("cf-id", private.public_key(), now=1700000000)
    plain = private.decrypt(
        base64.b64decode(signature),
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
    )
    assert plain == b"cf-id.1700000000"


# ---------------------------------------------------------------------------
# PostgreSQL API tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "host_payouts" not in inspect(engine).get_table_names():
        pytest.skip("host_payouts is not migrated in the test database")
    yield engine
    engine.dispose()


class Cashfree:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.replies: list = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        return httpx.Response(status, json=body)


def transfer(status="SUCCESS", code="COMPLETED", **extra):
    return {"transfer_id": "x", "cf_transfer_id": "987654", "status": status, "status_code": code,
            "transfer_utr": "UTR123456" if status == "SUCCESS" else None, **extra}


@pytest.fixture
def env(pg_engine, monkeypatch):
    monkeypatch.setattr(settings, "PAYOUTS_ENABLED", True)
    monkeypatch.setattr(settings, "PAYOUT_MIN_AMOUNT_INR", 500)
    monkeypatch.setattr(settings, "PAYOUT_MAX_AMOUNT_INR", 100000)
    monkeypatch.setattr(settings, "HOST_EARNINGS_HOLD_DAYS", 7)
    monkeypatch.setattr(settings, "CASHFREE_PAYOUT_CLIENT_ID", "cf-payout-id")
    monkeypatch.setattr(settings, "CASHFREE_PAYOUT_CLIENT_SECRET", SecretStr(SECRET))
    monkeypatch.setattr(settings, "CASHFREE_PAYOUT_PUBLIC_KEY", SecretStr(""))
    kyc_state = {"status": "VERIFIED"}

    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")

        host_user = User(email=f"payout-host-{uuid4().hex}@example.test")
        caller = User(email=f"payout-caller-{uuid4().hex}@example.test")
        plain = User(email=f"payout-plain-{uuid4().hex}@example.test")
        db.add_all([host_user, caller, plain])
        db.flush()
        host = Host(user_id=host_user.id, audio_coins_per_minute=99, video_coins_per_minute=199)
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Finance", role="finance")
        db.add_all([host, admin])
        db.flush()
        upi = UpiVerification(
            user_id=host_user.id, verification_id=f"upi_{uuid4().hex[:20]}", merchant_user_id=str(host_user.id),
            vpa=VPA, customer_name="John Doe", name_at_bank="JOHN DOE", verification_status="VALID",
            environment="sandbox", consent_given=True, consent_timestamp=datetime.now(timezone.utc),
            consent_purpose=settings.CASHFREE_UPI_CONSENT_PURPOSE, verified_at=datetime.now(timezone.utc),
        )
        db.add(upi)
        db.commit()
        account = {"method": "UPI", "vpa": VPA, "name_at_bank": "JOHN DOE", "masked_bank_account": None,
                   "ifsc": None, "upi_verification_id": upi.id, "bank_verification_id": None}
        monkeypatch.setattr(payouts, "kyc_summary", lambda db, *, user_id, config=None: {
            "kyc_status": kyc_state["status"],
            "payout_account": account if kyc_state["status"] == "VERIFIED" else None,
        })

        cashfree = Cashfree()
        client = CashfreePayoutClient(settings, transport=httpx.MockTransport(cashfree.handler))
        state = {"user": host_user}
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: state["user"]
        app.dependency_overrides[get_current_admin] = lambda: admin
        app.dependency_overrides[get_cashfree_payout_client] = lambda: client

        def earn(rupees: int, *, matured: bool = True):
            call = Call(caller_id=caller.id, host_id=host.id, room_name=f"r-{uuid4().hex}", call_type="audio",
                        status="ended", coins_per_minute=10)
            db.add(call)
            db.flush()
            when = datetime.now(timezone.utc) + (timedelta(days=-1) if matured else timedelta(days=3))
            db.add(HostEarning(host_id=host.id, call_id=call.id, billing_interval=0, coins_earned=rupees,
                               amount_paise=rupees * 100, available_at=when, status="pending"))
            db.commit()

        try:
            yield {
                "api": TestClient(app), "db": db, "cf": cashfree, "host": host, "host_user": host_user,
                "caller": caller, "plain": plain, "admin": admin, "earn": earn, "kyc": kyc_state,
                "as_user": lambda user: state.__setitem__("user", user),
            }
        finally:
            app.dependency_overrides.clear()
            db.close()
            outer.rollback()


def overview(env):
    response = env["api"].get("/api/v1/hosts/me/payouts/overview")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def request(env, **body):
    return env["api"].post("/api/v1/hosts/me/payouts", json=body)


def approve(env, payout_id):
    return env["api"].post(f"/api/v1/admin/payouts/{payout_id}/approve")


def signed(body: dict) -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    ts = "1766300000"
    sig = base64.b64encode(hmac.new(SECRET.encode(), ts.encode() + raw, hashlib.sha256).digest()).decode()
    return raw, {"x-webhook-timestamp": ts, "x-webhook-signature": sig, "Content-Type": "application/json"}


# --- pricing ---------------------------------------------------------------

def test_pricing_endpoint(env):
    data = env["api"].get("/api/v1/pricing").json()["data"]
    assert data["audio_coins_per_minute"] == settings.CALL_AUDIO_COINS_PER_MINUTE
    assert data["host_earnings_percent"] == settings.HOST_EARNINGS_PERCENT
    env["as_user"](env["plain"])
    data = env["api"].get("/api/v1/pricing").json()["data"]
    assert "host_earnings_percent" not in data


def test_host_profile_shows_global_price_and_ignores_host_rates(env):
    response = env["api"].patch("/api/v1/hosts/me", json={"audio_coins_per_minute": 500, "display_name": "Jo"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["audio_coins_per_minute"] == settings.CALL_AUDIO_COINS_PER_MINUTE
    assert body["video_coins_per_minute"] == settings.CALL_VIDEO_COINS_PER_MINUTE
    env["db"].refresh(env["host"])
    assert env["host"].audio_coins_per_minute == 99  # stored value untouched, never used


def test_billing_records_rupees_with_hold(env, monkeypatch):
    monkeypatch.setattr(settings, "HOST_EARNINGS_PERCENT", 50)
    db = env["db"]
    wallet = Wallet(user_id=env["caller"].id, balance_coins=0)
    db.add(wallet)
    db.flush()
    record_locked_wallet_change(db, wallet, 100, "credit", f"test-credit:{uuid4()}")
    connected = datetime.now(timezone.utc) - timedelta(seconds=30)
    call = Call(caller_id=env["caller"].id, host_id=env["host"].id, room_name=f"b-{uuid4().hex}", call_type="audio",
                status="accepted", coins_per_minute=15, connected_at=connected,
                caller_joined_at=connected, host_joined_at=connected)
    db.add(call)
    db.commit()
    now = connected + timedelta(seconds=40)
    assert billing_service.process_next_billing_interval(db, call.id, now) == "billed"
    earning = db.scalar(select(HostEarning).where(HostEarning.call_id == call.id))
    assert earning.amount_paise == 750 and earning.coins_earned == 7
    assert earning.available_at == now + timedelta(days=7)
    db.refresh(call)
    assert call.host_earnings == Decimal("7.50")


# --- balance and requests --------------------------------------------------

def test_earnings_in_rupees_with_hold(env):
    env["earn"](400)
    env["earn"](300, matured=False)
    data = env["api"].get("/api/v1/hosts/me/earnings").json()["data"]
    assert data["total_earned_paise"] == 70000
    assert data["available_paise"] == 40000
    assert data["on_hold_paise"] == 30000
    assert data["available_inr"] == "400.00"
    assert data["pending_coins"] == 300


@pytest.mark.parametrize(("setup", "reason"), [
    ("disabled", "PAYOUTS_DISABLED"),
    ("kyc", "KYC_REQUIRED"),
    ("low", "BELOW_MINIMUM"),
])
def test_overview_blocked_reasons(env, monkeypatch, setup, reason):
    env["earn"](499 if setup == "low" else 600)
    if setup == "disabled":
        monkeypatch.setattr(settings, "PAYOUTS_ENABLED", False)
    if setup == "kyc":
        env["kyc"]["status"] = "PARTIALLY_VERIFIED"
    data = overview(env)
    assert data["can_request"] is False and data["blocked_reason"] == reason


def test_request_full_balance(env):
    env["earn"](750)
    data = overview(env)
    assert data["can_request"] is True and data["destination_vpa"] == "jo***@okaxis"
    response = request(env)
    assert response.status_code == 201, response.text
    payout = response.json()["data"]
    assert payout["status"] == "PENDING_APPROVAL" and payout["amount_paise"] == 75000
    assert payout["destination_vpa"] == "jo***@okaxis" and "vpa" not in payout
    after = overview(env)
    assert after["available_paise"] == 0 and after["in_payout_paise"] == 75000
    assert after["blocked_reason"] == "PAYOUT_IN_PROGRESS"


def test_request_partial_amount(env):
    env["earn"](900)
    response = request(env, amount_inr="600.50")
    assert response.status_code == 201
    assert response.json()["data"]["amount_paise"] == 60050
    assert overview(env)["available_paise"] == 29950


@pytest.mark.parametrize(("earned", "amount", "status", "detail"), [
    (900, "499.99", 422, "The minimum payout is ₹500."),
    (600, "600.01", 422, "The amount is more than your available balance of ₹600.00."),
    (400, None, 422, "The minimum payout is ₹500."),
])
def test_request_amount_rules(env, earned, amount, status, detail):
    env["earn"](earned)
    response = request(env, **({"amount_inr": amount} if amount else {}))
    assert response.status_code == status
    assert response.json()["detail"] == detail


def test_request_above_maximum(env, monkeypatch):
    monkeypatch.setattr(settings, "PAYOUT_MAX_AMOUNT_INR", 1000)
    env["earn"](5000)
    assert request(env, amount_inr="1500").status_code == 422
    assert request(env).json()["data"]["amount_paise"] == 100000  # whole balance capped at the maximum


def test_only_one_open_payout(env):
    env["earn"](2000)
    assert request(env, amount_inr="500").status_code == 201
    response = request(env, amount_inr="500")
    assert response.status_code == 409
    assert response.json()["detail"] == "You already have a payout in progress."


def test_request_requires_verified_kyc(env):
    env["earn"](800)
    env["kyc"]["status"] = "PARTIALLY_VERIFIED"
    response = request(env)
    assert response.status_code == 409
    assert response.json()["detail"] == "Verify your PAN and UPI ID before requesting a payout."


def test_request_when_disabled(env, monkeypatch):
    monkeypatch.setattr(settings, "PAYOUTS_ENABLED", False)
    assert request(env).status_code == 503


def test_non_host_cannot_use_payouts(env):
    env["as_user"](env["plain"])
    assert env["api"].get("/api/v1/hosts/me/payouts/overview").status_code == 403
    assert request(env).status_code == 403


def test_cancel_returns_balance(env):
    env["earn"](800)
    payout_id = request(env).json()["data"]["id"]
    response = env["api"].post(f"/api/v1/hosts/me/payouts/{payout_id}/cancel")
    assert response.json()["data"]["status"] == "CANCELLED"
    assert overview(env)["available_paise"] == 80000
    assert env["api"].post(f"/api/v1/hosts/me/payouts/{payout_id}/cancel").status_code == 409


def test_list_my_payouts(env):
    env["earn"](800)
    payout_id = request(env).json()["data"]["id"]
    env["api"].post(f"/api/v1/hosts/me/payouts/{payout_id}/cancel")
    # One test transaction gives both rows the same now(); age the first one.
    env["db"].get(HostPayout, payout_id).created_at = datetime.now(timezone.utc) - timedelta(hours=1)
    env["db"].commit()
    request(env)
    body = env["api"].get("/api/v1/hosts/me/payouts", params={"page_size": 1}).json()
    assert body["pagination"] == {"page": 1, "page_size": 1, "total": 2, "total_pages": 2}
    assert body["data"][0]["status"] == "PENDING_APPROVAL"


# --- admin approval and Cashfree -------------------------------------------

def test_approve_sends_upi_transfer_and_marks_paid(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append((200, transfer()))
    response = approve(env, payout_id)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "PAID" and data["utr"] == "UTR123456" and data["completed_at"]

    (sent,) = env["cf"].requests
    assert str(sent.url) == "https://sandbox.cashfree.com/payout/transfers"
    assert sent.headers["x-client-id"] == "cf-payout-id"
    assert sent.headers["x-api-version"] == "2024-01-01"
    body = json.loads(sent.content)
    assert body["transfer_amount"] == 750.0 and body["transfer_mode"] == "upi"
    assert body["transfer_id"] == data["transfer_id"]
    assert body["beneficiary_details"] == {
        "beneficiary_name": "JOHN DOE", "beneficiary_instrument_details": {"vpa": VPA},
    }
    after = overview(env)
    assert after["withdrawn_paise"] == 75000 and after["available_paise"] == 0
    audit = env["db"].scalar(select(AdminAuditLog).where(AdminAuditLog.target_id == payout_id))
    assert audit.action == "payout.approve"


def test_processing_payout_refreshes_when_host_checks(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append((200, transfer("RECEIVED", "RECEIVED", transfer_utr=None)))
    assert approve(env, payout_id).json()["data"]["status"] == "PROCESSING"

    payout = env["db"].get(HostPayout, payout_id)
    payout.last_checked_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    env["db"].commit()
    env["cf"].replies.append((200, transfer()))
    data = env["api"].get(f"/api/v1/hosts/me/payouts/{payout_id}").json()["data"]
    assert data["status"] == "PAID"
    assert env["cf"].requests[-1].method == "GET"
    assert env["cf"].requests[-1].url.params["transfer_id"] == payout.transfer_id

    # Checked just now: no second call within a minute.
    env["api"].get(f"/api/v1/hosts/me/payouts/{payout_id}")
    assert len(env["cf"].requests) == 2


def test_rejected_transfer_request_fails_and_returns_balance(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append((400, {"type": "invalid_request_error", "code": "vpa_invalid", "message": f"bad {VPA}"}))
    data = approve(env, payout_id).json()["data"]
    assert data["status"] == "FAILED" and data["failure_reason"] == "vpa_invalid"
    assert overview(env)["available_paise"] == 75000


def test_timeout_leaves_processing_and_is_never_resent(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append(httpx.ReadTimeout("slow"))
    data = approve(env, payout_id).json()["data"]
    assert data["status"] == "PROCESSING" and data["provider_status"] == "UNKNOWN"
    assert overview(env)["available_paise"] == 0  # still held

    # A second approval cannot resend it.
    assert approve(env, payout_id).status_code == 409
    assert len(env["cf"].requests) == 1

    # Cashfree does not know it, but it is too soon to give up.
    env["cf"].replies.append((404, {"code": "transfer_id_not_found"}))
    data = env["api"].post(f"/api/v1/admin/payouts/{payout_id}/refresh").json()["data"]
    assert data["status"] == "PROCESSING"

    payout = env["db"].get(HostPayout, payout_id)
    payout.processing_started_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    env["db"].commit()
    env["cf"].replies.append((404, {"code": "transfer_id_not_found"}))
    data = env["api"].post(f"/api/v1/admin/payouts/{payout_id}/refresh").json()["data"]
    assert data["status"] == "FAILED" and data["failure_reason"] == "transfer_not_found"
    assert all(r.method == "GET" for r in env["cf"].requests[1:])


def test_approve_without_cashfree_keys(env, monkeypatch):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    monkeypatch.setattr(settings, "CASHFREE_PAYOUT_CLIENT_ID", "")
    assert approve(env, payout_id).status_code == 503
    assert env["db"].get(HostPayout, payout_id).status == "PENDING_APPROVAL"


def test_reject_with_reason(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    response = env["api"].post(f"/api/v1/admin/payouts/{payout_id}/reject", json={"reason": "Name mismatch"})
    data = response.json()["data"]
    assert data["status"] == "REJECTED" and data["rejection_reason"] == "Name mismatch"
    assert overview(env)["available_paise"] == 75000
    host_view = env["api"].get(f"/api/v1/hosts/me/payouts/{payout_id}").json()["data"]
    assert host_view["rejection_reason"] == "Name mismatch"
    assert env["cf"].requests == []


def test_admin_list_filters_and_permissions(env):
    env["earn"](750)
    request(env)
    body = env["api"].get("/api/v1/admin/payouts", params={"status": "PENDING_APPROVAL"}).json()
    assert any(item["vpa"] == VPA for item in body["data"])
    env["admin"].role = "support"
    assert env["api"].get("/api/v1/admin/payouts").status_code == 403


# --- webhooks --------------------------------------------------------------

def _processing_payout(env):
    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append((200, transfer("PENDING", "SENT_TO_BANK", transfer_utr=None)))
    approve(env, payout_id)
    return env["db"].get(HostPayout, payout_id)


def test_webhook_marks_paid(env):
    payout = _processing_payout(env)
    raw, headers = signed({"type": "TRANSFER_ACKNOWLEDGED", "event_time": "2026-12-21T10:00:00",
                           "data": transfer(transfer_id=payout.transfer_id)})
    response = env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers)
    assert response.status_code == 200
    env["db"].refresh(payout)
    assert payout.status == "PAID" and payout.utr == "UTR123456"


def test_webhook_success_without_completed_stays_processing(env):
    payout = _processing_payout(env)
    raw, headers = signed({"type": "TRANSFER_SUCCESS", "data": transfer("SUCCESS", "SENT_TO_BENEFICIARY", transfer_id=payout.transfer_id)})
    env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers)
    env["db"].refresh(payout)
    assert payout.status == "PROCESSING" and payout.provider_status_code == "SENT_TO_BENEFICIARY"


def test_webhook_rejects_bad_signature(env):
    payout = _processing_payout(env)
    raw, headers = signed({"type": "TRANSFER_ACKNOWLEDGED", "data": transfer(transfer_id=payout.transfer_id)})
    headers["x-webhook-signature"] = "forged"
    assert env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers).status_code == 401
    env["db"].refresh(payout)
    assert payout.status == "PROCESSING"


def test_reversal_after_paid_returns_balance_and_failure_cannot_undo_paid(env):
    payout = _processing_payout(env)
    for event in (
        {"type": "TRANSFER_ACKNOWLEDGED", "data": transfer(transfer_id=payout.transfer_id)},
        {"type": "TRANSFER_FAILED", "data": transfer("FAILED", "BANK_GATEWAY_ERROR", transfer_id=payout.transfer_id)},
    ):
        raw, headers = signed(event)
        env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers)
    env["db"].refresh(payout)
    assert payout.status == "PAID"

    raw, headers = signed({"type": "TRANSFER_REVERSED", "data": transfer("REVERSED", "RETURNED_FROM_BENEFICIARY", transfer_id=payout.transfer_id)})
    env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers)
    env["db"].refresh(payout)
    assert payout.status == "REVERSED" and payout.failure_reason == "RETURNED_FROM_BENEFICIARY"
    assert overview(env)["available_paise"] == 75000


def test_webhook_ignores_other_events_and_unknown_transfers(env):
    for body in ({"type": "LOW_BALANCE_ALERT", "data": {}}, {"type": "TRANSFER_SUCCESS", "data": transfer(transfer_id="hpunknown")}):
        raw, headers = signed(body)
        assert env["api"].post("/api/v1/webhooks/cashfree/payouts", content=raw, headers=headers).status_code == 200


def test_secrets_never_logged(env, caplog):
    import logging

    env["earn"](750)
    payout_id = request(env).json()["data"]["id"]
    env["cf"].replies.append((400, {"code": "vpa_invalid", "message": f"bad {VPA}"}))
    with caplog.at_level(logging.DEBUG):
        approve(env, payout_id)
    assert SECRET not in caplog.text
    assert VPA not in caplog.text
