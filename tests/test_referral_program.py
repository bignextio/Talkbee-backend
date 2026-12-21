"""Referral program: admin settings, qualification modes, fraud review, lifecycle,
v1 app API, Worker click tracking, admin Referral Management and notifications.

Database tests need CALLS_TEST_DATABASE_URL pointing to a migrated disposable
*_test PostgreSQL database; each runs in a rolled-back transaction.
"""
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session

from app.api.routes import auth
from app.core.admin_dependencies import get_current_admin
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import Call, Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.outbox_event import OutboxEvent
from app.models.referral import Referral, ReferralEvent, ReferralReward
from app.models.registration_bonus import BonusCampaign
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.schemas.referral_program import ReferralSettingsUpdate
from app.services import referral_service as rs
from app.services.google_user_service import get_or_create_google_user
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change
from app.workers import outbox_worker

V1 = "/api/v1/referrals"
ADMIN = "/api/v1/admin/referrals"


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

def test_path_style_link_base(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_LINK_BASE_URL", "https://emotalker.com/go/ref/")
    assert rs.referral_link("A1B2C3D4E5") == "https://emotalker.com/go/ref/A1B2C3D4E5"


def test_ip_hash_is_keyed_and_not_reversible():
    digest = rs.hash_ip("203.0.113.9")
    assert digest == rs.hash_ip("203.0.113.9") and "203.0.113.9" not in digest and len(digest) == 64
    assert rs.hash_ip(None) is None


def test_program_window():
    now = datetime.now(timezone.utc)
    cfg = SimpleNamespace(enabled=True, campaign_start_at=None, campaign_end_at=None)
    assert rs.program_open(cfg, now)
    assert not rs.program_open(SimpleNamespace(**{**vars(cfg), "enabled": False}), now)
    assert not rs.program_open(SimpleNamespace(**{**vars(cfg), "campaign_start_at": now + timedelta(hours=1)}), now)
    assert not rs.program_open(SimpleNamespace(**{**vars(cfg), "campaign_end_at": now}), now)


def test_settings_update_validation():
    assert ReferralSettingsUpdate(max_referrals_per_user=None).model_fields_set == {"max_referrals_per_user"}
    for bad in ({"enabled": None}, {"referrer_reward_coins": 0}, {"qualification_event": "install"},
                {"campaign_end_at": "2027-01-01T00:00:00"}, {"unknown": 1}):
        with pytest.raises(ValidationError):
            ReferralSettingsUpdate(**bad)


def test_reward_notification_is_localized():
    payload = {"target_type": "user", "target_id": str(uuid4()), "role": "referrer", "coins": 100}
    original = outbox_worker._get_recipient_language
    outbox_worker._get_recipient_language = lambda payload: "hi"
    try:
        message = outbox_worker._localize_event_payload("referral.reward_credited", payload)["message"]
    finally:
        outbox_worker._get_recipient_language = original
    assert "100" in message and "EmoTalker" in message and message != payload.get("message")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    if "referral_settings" not in inspect(engine).get_table_names():
        pytest.skip("referral_settings is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session, monkeypatch):
        self.db = db
        self.monkeypatch = monkeypatch
        self.client = TestClient(app)
        self.cfg = rs.get_program_settings(db)
        self.configure()
        # Bonus coins would change wallet totals; tests that need them enable it.
        default = db.scalar(select(BonusCampaign).where(BonusCampaign.campaign_code.is_(None)))
        if default is not None:
            default.enabled = False
        db.flush()

    def configure(self, **values):
        defaults = {
            "enabled": True, "referrer_reward_coins": 100, "referred_user_reward_coins": 50,
            "max_referrals_per_user": 50, "minimum_account_age_days": 0,
            "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60,
            "claim_window_hours": 24, "qualification_window_days": 30, "campaign_start_at": None,
            "campaign_end_at": None, "max_attributions_per_ip_per_day": 5, "max_referrals_per_referrer_per_day": 10,
        }
        for name, value in {**defaults, **values}.items():
            setattr(self.cfg, name, value)
        self.db.flush()

    def new_user(self, name="Asha Menon"):
        user, created = get_or_create_google_user(self.db, {
            "google_id": f"g-{uuid4().hex}", "email": f"ref-{uuid4().hex}@example.test", "name": name,
        })
        assert created
        return user

    def referrer(self, name="Ravi Kumar", age_days=60):
        user = User(email=f"old-{uuid4().hex}@example.test", name=name, is_active=True,
                    created_at=datetime.now(timezone.utc) - timedelta(days=age_days))
        self.db.add(user)
        self.db.flush()
        return user

    def code(self, user):
        return rs.get_user_code(self.db, user.id).referral_code

    def claim(self, referrer, referred, **kwargs):
        referral = rs.claim_referral(self.db, referred.id, self.code(referrer), **kwargs)
        referral.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.db.flush()
        return referral

    def call(self, caller, *, seconds=65, opening=("credit", 100), debit=10):
        host_user = self.referrer(name="Host")
        host = Host(user_id=host_user.id)
        self.db.add(host)
        self.db.flush()
        connected = datetime.now(timezone.utc) - timedelta(seconds=seconds + 5)
        call = Call(caller_id=caller.id, host_id=host.id, room_name=uuid4().hex, call_type="audio",
                    coins_per_minute=10, status="accepted", connected_at=connected)
        self.db.add(call)
        self.db.flush()
        wallet = get_or_create_wallet(self.db, caller.id)
        if opening:
            record_locked_wallet_change(self.db, wallet, opening[1], opening[0], uuid4().hex, description="Test funds")
        record_locked_wallet_change(self.db, wallet, debit, "debit", uuid4().hex, call_id=call.id)
        call.coins_charged, call.host_earnings_coins, call.platform_revenue_coins = debit, debit // 2, debit - debit // 2
        call.status = "ended"
        call.ended_at = connected + timedelta(seconds=seconds)
        call.duration_seconds = seconds
        call.billing_reconciled_at = datetime.now(timezone.utc)
        self.db.flush()
        return call

    def balance(self, user):
        self.db.expire_all()
        return self.db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id)) or 0

    def rewards(self, referral):
        return self.db.scalars(select(ReferralReward).where(ReferralReward.referral_id == referral.id)).all()

    def events(self, kind, **where):
        query = select(func.count()).select_from(ReferralEvent).where(ReferralEvent.event_type == kind)
        for name, value in where.items():
            query = query.where(getattr(ReferralEvent, name) == value)
        return self.db.scalar(query)

    def as_user(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Growth", role=role)
        self.db.add(admin)
        self.db.flush()
        app.dependency_overrides[get_current_admin] = lambda: admin
        return admin


@pytest.fixture
def env(pg_engine, monkeypatch):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield Env(db, monkeypatch)
        finally:
            for dependency in (get_db, get_current_user, get_current_admin):
                app.dependency_overrides.pop(dependency, None)
            db.close()
            outer.rollback()


# --- settings drive rewards -------------------------------------------------

def test_settings_row_is_seeded_and_amounts_come_from_it(env):
    env.configure(referrer_reward_coins=150, referred_user_reward_coins=70)
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    call = env.call(referred)

    assert rs.reward_qualified_call(env.db, call.id)

    assert env.balance(referrer) == 150
    assert env.balance(referred) == 90 + 70
    assert sorted(r.coins for r in env.rewards(referral)) == [70, 150]
    env.db.refresh(referral)
    assert referral.status == "rewarded" and referral.rewarded_at is not None
    # Each credit has its ledger row; replays never pay again.
    assert not rs.reward_qualified_call(env.db, call.id)
    keys = env.db.scalars(select(WalletTransaction.idempotency_key).where(
        WalletTransaction.idempotency_key.like(f"referral:{referral.id}:%"))).all()
    assert sorted(keys) == [f"referral:{referral.id}:referred", f"referral:{referral.id}:referrer"]
    assert env.events("reward_credited", referral_id=referral.id) == 2
    notified = env.db.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == referral.id)).all()
    assert {(e.event_type, e.payload["role"], e.payload["coins"]) for e in notified} == {
        ("referral.reward_credited", "referrer", 150), ("referral.reward_credited", "referred", 70)}


def test_promo_only_call_does_not_qualify_in_purchased_mode(env):
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    # Welcome-bonus coins only: debit is fully promotional.
    from app.services import registration_bonus_service as rb
    default = env.db.scalar(select(BonusCampaign).where(BonusCampaign.campaign_code.is_(None)))
    default.enabled, default.bonus_coins, default.validity_days = True, 100, 30
    env.db.flush()
    rb.record_signup_attribution(env.db, referred, campaign_code=None, app_version=None,
                                 registered_at=datetime.now(timezone.utc))
    env.db.flush()
    assert rb.process_registration_bonus(env.db, referred.id) is not None
    call = env.call(referred, opening=None, debit=10)
    debit = env.db.scalar(select(WalletTransaction).where(WalletTransaction.call_id == call.id))
    assert debit.promo_coins == 10

    assert not rs.reward_qualified_call(env.db, call.id)
    assert env.rewards(referral) == []

    env.configure(qualification_event="paid_call")
    assert rs.reward_qualified_call(env.db, call.id)
    assert len(env.rewards(referral)) == 2


def test_min_call_seconds_and_window_come_from_settings(env):
    env.configure(min_call_seconds=120)
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    assert not rs.reward_qualified_call(env.db, env.call(referred, seconds=90).id)
    env.configure(min_call_seconds=60, qualification_window_days=1)
    referral.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    env.db.flush()
    assert not rs.reward_qualified_call(env.db, env.call(referred, seconds=90).id)
    assert env.rewards(referral) == []


def test_first_purchase_mode_qualifies_from_worker_sweep(env):
    env.configure(qualification_event="first_purchase")
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    call = env.call(referred)
    assert not rs.reward_qualified_call(env.db, call.id)  # calls do not count in this mode
    assert rs.qualify_first_purchases(env.db) == 0

    wallet = get_or_create_wallet(env.db, referred.id)
    record_locked_wallet_change(env.db, wallet, 200, "purchase", uuid4().hex, description="Coin pack")
    env.db.flush()
    assert rs.qualify_first_purchases(env.db) == 1
    assert rs.qualify_first_purchases(env.db) == 0
    env.db.refresh(referral)
    assert referral.status == "rewarded" and len(env.rewards(referral)) == 2


# --- attribution rules --------------------------------------------------------

def test_disabled_program_blocks_new_claims_but_existing_still_reward(env):
    referrer, first, second = env.referrer(), env.new_user(), env.new_user()
    referral = env.claim(referrer, first)
    env.configure(enabled=False)
    with pytest.raises(Exception) as exc:
        rs.claim_referral(env.db, second.id, env.code(referrer))
    assert exc.value.status_code == 403 and exc.value.message_key == "referral.program_unavailable"
    assert rs.reward_qualified_call(env.db, env.call(first).id)
    env.db.refresh(referral)
    assert referral.status == "rewarded"


def test_campaign_window_and_limits_use_generic_error(env):
    referrer = env.referrer(age_days=2)
    env.configure(minimum_account_age_days=7)
    with pytest.raises(Exception) as exc:
        rs.claim_referral(env.db, env.new_user().id, env.code(referrer))
    assert exc.value.message_key == "referral.claim_invalid_code"

    env.configure(max_referrals_per_user=1)
    old = env.referrer()
    env.claim(old, env.new_user())
    with pytest.raises(Exception) as exc:
        rs.claim_referral(env.db, env.new_user().id, env.code(old))
    assert exc.value.message_key == "referral.claim_invalid_code"


def test_same_google_identity_is_referred_once(env):
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    assert referral.referred_identity_hash is not None
    # Same Google account under a new user row (e.g. after anonymisation).
    clone = User(email=f"clone-{uuid4().hex}@example.test", is_active=True, google_id=referred.google_id + "-x",
                 referral_claim_expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    env.db.add(clone)
    env.db.flush()
    env.monkeypatch.setattr(rs, "identity_hash", lambda google_id: referral.referred_identity_hash)
    with pytest.raises(Exception) as exc:
        rs.claim_referral(env.db, clone.id, env.code(env.referrer()))
    assert exc.value.status_code == 409


def test_velocity_flags_hold_reward_for_admin_review(env):
    env.configure(max_attributions_per_ip_per_day=1)
    referrer = env.referrer()
    env.claim(referrer, env.new_user(), ip="198.51.100.7")
    referred = env.new_user()
    referral = env.claim(referrer, referred, ip="198.51.100.7")
    assert referral.flagged and referral.flag_reasons == ["ip_velocity"]

    assert not rs.reward_qualified_call(env.db, env.call(referred).id)
    env.db.refresh(referral)
    assert referral.status == "qualified" and env.rewards(referral) == []

    admin = env.as_admin()
    approved = env.client.post(f"{ADMIN}/{referral.id}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "rewarded" and len(approved.json()["rewards"]) == 2
    assert env.client.post(f"{ADMIN}/{referral.id}/approve").status_code == 409
    assert env.client.post(f"{ADMIN}/{referral.id}/reject", json={"reason": "late_reject"}).status_code == 409
    assert len(env.rewards(referral)) == 2
    audits = env.db.scalars(select(AdminAuditLog.action).where(AdminAuditLog.admin_id == admin.id)).all()
    assert audits == ["referrals.approve"]


def test_admin_rejects_unrewarded_referral(env):
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred)
    env.as_admin()
    response = env.client.post(f"{ADMIN}/{referral.id}/reject", json={"reason": "duplicate_device"})
    assert response.status_code == 200 and response.json()["rejection_reason"] == "duplicate_device"
    assert not rs.reward_qualified_call(env.db, env.call(referred).id)
    assert env.rewards(referral) == []


def test_lenient_install_attribution_never_raises(env):
    referrer, referred = env.referrer(), env.new_user()
    assert rs.attribute_signup(env.db, referred.id, "bad code!", source="install_referrer") == "rejected"
    assert rs.attribute_signup(env.db, referred.id, "ZZZZZZZZZZ", source="install_referrer") == "rejected"
    assert rs.attribute_signup(env.db, referred.id, None, source="install_referrer") == "skipped"
    assert env.events("rejected", user_id=referred.id) == 2
    assert rs.attribute_signup(env.db, referred.id, env.code(referrer).lower(), source="install_referrer",
                               campaign="DIWALI") == "attributed"
    referral = env.db.scalar(select(Referral).where(Referral.referred_user_id == referred.id))
    assert (referral.attribution_source, referral.attribution_campaign) == ("install_referrer", "DIWALI")
    assert env.events("install_attributed", referral_id=referral.id) == 1


def test_google_sign_in_with_install_referral_code(env):
    referrer = env.referrer()
    code = env.code(referrer)

    def sign_in(google_id, **body):
        env.monkeypatch.setattr(auth, "verify_google_token", lambda token: {
            "google_id": google_id, "email": f"{google_id}@example.test", "name": "Neha", "profile_picture": None,
        })
        return env.client.post("/api/v1/auth/google", json={"id_token": "t", **body})

    bad = sign_in(f"g-{uuid4().hex}", install_referral_code="NOTACODE!!")
    assert bad.status_code == 201  # invalid referrer never blocks registration
    good = sign_in(f"g-{uuid4().hex}", install_referral_code=code)
    assert good.status_code == 201
    referral = env.db.scalar(select(Referral).where(Referral.referred_user_id == good.json()["user"]["id"]))
    assert referral.referrer_user_id == referrer.id and referral.attribution_source == "install_referrer"
    # Existing accounts are never attributed at login.
    existing = f"g-{uuid4().hex}"
    user_id = sign_in(existing).json()["user"]["id"]
    assert sign_in(existing, install_referral_code=code).status_code == 200
    assert env.db.scalar(select(Referral).where(Referral.referred_user_id == user_id)) is None


def test_expiry_and_ip_purge_sweeps(env):
    env.configure(qualification_window_days=7)
    referrer, referred = env.referrer(), env.new_user()
    referral = env.claim(referrer, referred, ip="192.0.2.1")
    referral.created_at = datetime.now(timezone.utc) - timedelta(days=40)
    env.db.flush()
    assert rs.expire_stale_referrals(env.db) >= 1
    assert rs.purge_ip_hashes(env.db) >= 1
    env.db.refresh(referral)
    assert referral.status == "expired" and referral.expired_at is not None and referral.ip_hash is None
    assert not rs.reward_qualified_call(env.db, env.call(referred).id)


# --- app API ---------------------------------------------------------------------

def test_v1_overview_history_validate_and_share(env):
    env.configure(referrer_reward_coins=120, referred_user_reward_coins=60)
    referrer, referred = env.referrer(name="Ravi Kumar"), env.new_user(name="Asha Menon")
    env.as_user(referrer)
    me = env.client.get(f"{V1}/me", headers={"Accept-Language": "en"})
    assert me.status_code == 200, me.text
    data = me.json()["data"]
    assert data["referral_link"].endswith("/" + data["referral_code"]) or "referral_code=" in data["referral_link"]
    assert data["program"]["referrer_reward_coins"] == 120 and "60" in data["share_message"]
    assert data["claim"]["can_claim"] is False
    env.client.get(f"{V1}/me")
    assert env.events("link_created", user_id=referrer.id) == 1

    env.as_user(referred)
    assert env.client.get(f"{V1}/me").json()["data"]["claim"]["can_claim"] is True
    valid = env.client.post(f"{V1}/validate", json={"referral_code": data["referral_code"].lower()})
    assert valid.json()["data"] == {"valid": True, "referrer_name": "Ravi"}
    claimed = env.client.post(f"{V1}/claim", json={"referral_code": data["referral_code"]})
    assert claimed.status_code == 201, claimed.text
    assert env.client.get(f"{V1}/me").json()["data"]["claim"]["referred_status"] == "pending"

    env.as_user(referrer)
    history = env.client.get(f"{V1}/history").json()["data"]
    item, = history["items"]
    assert item["friend_name"] == "Asha" and item["status"] == "pending" and item["role"] == "referrer"
    assert "email" not in item
    assert env.client.post(f"{V1}/share-events", json={"channel": "whatsapp"}).status_code == 200
    assert env.events("link_shared", user_id=referrer.id, channel="whatsapp") == 1
    assert env.client.post(f"{V1}/share-events", json={"channel": "sms-blast"}).status_code == 422


def test_flagged_status_is_not_exposed_to_users(env):
    env.configure(max_referrals_per_referrer_per_day=1)
    referrer = env.referrer()
    env.claim(referrer, env.new_user())
    referred = env.new_user()
    referral = env.claim(referrer, referred)
    rs.reward_qualified_call(env.db, env.call(referred).id)
    env.db.refresh(referral)
    assert referral.flagged and referral.status == "qualified"
    env.as_user(referred)
    body = env.client.get(f"{V1}/history").text
    assert "flag" not in body and "velocity" not in body
    assert '"status":"qualified"' in body


def test_worker_click_tracking_requires_secret(env):
    referrer = env.referrer()
    code = env.code(referrer)
    env.monkeypatch.setattr(settings, "REFERRAL_WORKER_SECRET", SecretStr(""))
    assert env.client.post(f"{V1}/link-opened", json={"referral_code": code}).status_code == 503
    env.monkeypatch.setattr(settings, "REFERRAL_WORKER_SECRET", SecretStr("s3cret-value"))
    assert env.client.post(f"{V1}/link-opened", json={"referral_code": code},
                           headers={"X-Referral-Worker-Secret": "wrong"}).status_code == 401
    ok = env.client.post(f"{V1}/link-opened", json={"referral_code": code.lower()},
                         headers={"X-Referral-Worker-Secret": "s3cret-value"})
    assert ok.json()["data"] == {"recorded": True}
    unknown = env.client.post(f"{V1}/link-opened", json={"referral_code": "NOPE000000"},
                              headers={"X-Referral-Worker-Secret": "s3cret-value"})
    assert unknown.json()["data"] == {"recorded": False}
    assert env.events("link_opened", referral_code=code) == 1
    # A click is not an install.
    assert env.events("install_attributed", referral_code=code) == 0


def test_rate_limit_rejects_when_exceeded(env):
    class FakeRedis:
        async def eval(self, *args):
            return [0, 30]

    referred = env.new_user()
    env.as_user(referred)
    app.state.redis, previous = FakeRedis(), getattr(app.state, "redis", None)
    try:
        response = env.client.post(f"{V1}/validate", json={"referral_code": "A1B2C3D4E5"})
    finally:
        app.state.redis = previous
    assert response.status_code == 429 and response.headers["Retry-After"] == "30"


# --- admin -------------------------------------------------------------------------

def test_admin_settings_update_is_audited(env):
    admin = env.as_admin()
    before = env.client.get(f"{ADMIN}/settings").json()
    response = env.client.patch(f"{ADMIN}/settings", json={"referrer_reward_coins": 250, "max_referrals_per_user": None})
    assert response.status_code == 200, response.text
    assert response.json()["referrer_reward_coins"] == 250 and response.json()["max_referrals_per_user"] is None
    audit = env.db.scalar(select(AdminAuditLog).where(AdminAuditLog.admin_id == admin.id))
    assert audit.action == "referrals.settings.update"
    assert audit.before_json["referrer_reward_coins"] == before["referrer_reward_coins"]
    assert audit.after_json["referrer_reward_coins"] == 250
    bad = env.client.patch(f"{ADMIN}/settings", json={
        "campaign_start_at": "2027-02-01T00:00:00Z", "campaign_end_at": "2027-01-01T00:00:00Z"})
    assert bad.status_code == 422


def test_admin_permissions(env):
    env.as_admin(role="support")
    assert env.client.get(f"{ADMIN}/settings").status_code == 403
    env.as_admin(role="finance")
    assert env.client.get(f"{ADMIN}/settings").status_code == 200
    assert env.client.patch(f"{ADMIN}/settings", json={"enabled": False}).status_code == 403


def test_admin_list_detail_export_and_stats(env):
    referrer = env.referrer(name="Ravi Kumar")
    rewarded = env.new_user(name="Asha Menon")
    referral = env.claim(referrer, rewarded)
    rs.reward_qualified_call(env.db, env.call(rewarded).id)
    pending = env.claim(referrer, env.new_user(name="=HYPERLINK(1)"))
    env.as_admin()

    listing = env.client.get(ADMIN, params={"search": env.code(referrer), "limit": 1})
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 2 and len(listing.json()["items"]) == 1
    only_rewarded = env.client.get(ADMIN, params={"search": str(referrer.id), "status": "rewarded"}).json()
    assert [i["id"] for i in only_rewarded["items"]] == [str(referral.id)]
    assert only_rewarded["items"][0]["referrer_coins"] == 100

    detail = env.client.get(f"{ADMIN}/{referral.id}").json()
    assert {e["event_type"] for e in detail["events"]} >= {"registration_completed", "qualified", "reward_credited"}
    assert env.client.get(f"{ADMIN}/{uuid4()}").status_code == 404

    export = env.client.get(f"{ADMIN}/export.csv", params={"search": str(referrer.id)})
    assert export.status_code == 200 and export.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(export.text)))
    assert {r["id"] for r in rows} == {str(referral.id), str(pending.id)}
    assert all(not r["referred_name"].startswith("=") for r in rows)

    stats = env.client.get(f"{ADMIN}/stats")
    assert stats.status_code == 200, stats.text
    funnel = stats.json()["funnel"]
    assert funnel["registrations"] >= 2 and funnel["rewarded"] >= 1 and funnel["coins_awarded"] >= 150
    assert len(stats.json()["daily"]) in (30, 31)
    assert env.client.get(f"{ADMIN}/stats", params={
        "date_from": "2026-01-01T00:00:00Z", "date_to": "2025-01-01T00:00:00Z"}).status_code == 422
