"""Marketing referral campaigns: admin management, codes, attribution, tracking,
independent rewards with snapshots, fraud review, limits and analytics.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database. Most run inside a
rolled-back transaction; the concurrency test commits for real with unique
data per run.
"""
import csv
import io
import os
import threading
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
from app.main import app
from app.models import Call, Host, User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.marketing_campaign import MarketingAttribution, MarketingCampaign, MarketingCampaignCode
from app.models.referral import Referral, ReferralEvent, ReferralReward
from app.models.registration_bonus import BonusCampaign
from app.models.wallet import Wallet
from app.schemas.marketing_campaign import MarketingCampaignCreate, MarketingCampaignUpdate
from app.services import marketing_campaign_service as mc
from app.services import referral_service as rs
from app.services.google_user_service import get_or_create_google_user
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change

CAMPAIGNS = "/api/v1/admin/marketing/campaigns"
GOOGLE = "/api/v1/auth/google"
V1 = "/api/v1/referrals"
SECRET = "worker-secret"


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("raw", "code"), [
    ("teacup", "TEACUP"), (" Tea-Cup_27 ", "TEA-CUP_27"), ("AB", None), ("A" * 41, None),
    ("TEA CUP", None), ("-TEA", None), ("0123456789", None), ("ABCDEF0123", None), (None, None),
])
def test_campaign_codes_never_take_the_user_code_shape(raw, code):
    # User codes are ten hex characters, so a campaign code can never collide with one.
    assert mc.normalize_code(raw) == code


def test_create_schema_validation():
    good = {"name": "Tea Cup", "slug": "Tea-Cup"}
    assert MarketingCampaignCreate(**good).slug == "tea-cup"
    for bad in (
        {"slug": "tea cup"}, {"slug": "-tea"}, {"name": "  "}, {"campaign_type": "tv"},
        {"referrer_reward_coins": -1}, {"utm_source": "a b"}, {"starts_at": "2027-01-01T00:00:00"},
        {"timezone": None}, {"unknown": 1}, {"signup_bonus": {"bonus_coins": 0}},
    ):
        with pytest.raises(ValidationError):
            MarketingCampaignCreate(**{**good, **bad})
    with pytest.raises(ValidationError):
        MarketingCampaignUpdate(friend_reward_coins=None)
    assert MarketingCampaignUpdate(max_daily_referrals=None).model_fields_set == {"max_daily_referrals"}


def test_snapshot_uses_global_rule_only_when_asked():
    cfg = SimpleNamespace(qualification_event="first_purchase", min_call_seconds=30, qualification_window_days=7,
                          claim_window_hours=12)
    campaign = SimpleNamespace(
        id=uuid4(), name="Tea", reward_type="fixed_coins", reward_recipient_mode="none", beneficiary_user_id=None,
        referrer_reward_enabled=False, referrer_reward_coins=0, friend_reward_enabled=True, friend_reward_coins=50,
        use_global_qualification=True, qualification_event="registration", min_call_seconds=60,
        qualification_window_days=30, claim_window_hours=24, min_purchase_coins=None, min_purchased_coins_spent=None,
    )
    code = SimpleNamespace(code="TEACUP")
    now = datetime.now(timezone.utc)
    snap = mc.build_snapshot(campaign, code, cfg, now)
    assert (snap["qualification_event"], snap["qualification_window_days"], snap["friend_coins"]) == ("first_purchase", 7, 50)
    assert snap["referrer_coins"] == 0
    campaign.use_global_qualification = False
    assert mc.build_snapshot(campaign, code, cfg, now)["qualification_event"] == "registration"


def test_rules_for_organic_referrals_follow_live_settings():
    cfg = SimpleNamespace(referrer_reward_coins=100, referred_user_reward_coins=50, qualification_event="paid_call",
                          min_call_seconds=60, qualification_window_days=30)
    organic = SimpleNamespace(rules_snapshot=None, campaign_id=None)
    assert (rs.rules_for(organic, cfg).referrer_coins, rs.rules_for(organic, cfg).referred_coins) == (100, 50)
    campaign = SimpleNamespace(campaign_id=uuid4(), rules_snapshot={"referrer_coins": 7, "friend_coins": 3, "qualification_event": "registration",
                                               "min_call_seconds": 0, "qualification_window_days": 5})
    assert (rs.rules_for(campaign, cfg).referrer_coins, rs.rules_for(campaign, cfg).referred_coins) == (7, 3)


def test_visitor_and_install_hashes_are_keyed():
    assert mc.install_hash("install-1") == mc.install_hash("install-1") != mc.visitor_hash("install-1")
    assert "install-1" not in mc.install_hash("install-1")
    assert mc.install_hash(None) is None and mc.visitor_hash("") is None


def test_campaign_routes_are_documented():
    paths = app.openapi()["paths"]
    for path, method in ((CAMPAIGNS, "post"), (CAMPAIGNS + "/{campaign_id}/analytics", "get"),
                         (V1 + "/first-open", "post"), (V1 + "/link-opened", "post")):
        operation = paths[path][method]
        assert operation["summary"] and len(operation["description"]) >= 30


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
    if "marketing_campaigns" not in inspect(engine).get_table_names():
        pytest.skip("marketing_campaigns is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session, monkeypatch):
        self.db = db
        self.monkeypatch = monkeypatch
        self.client = TestClient(app)
        self.cfg = rs.get_program_settings(db)
        for name, value in {
            "enabled": True, "referrer_reward_coins": 100, "referred_user_reward_coins": 50,
            "max_referrals_per_user": 50, "minimum_account_age_days": 0,
            "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60, "claim_window_hours": 24,
            "qualification_window_days": 30, "campaign_start_at": None, "campaign_end_at": None,
            "max_attributions_per_ip_per_day": 5, "max_referrals_per_referrer_per_day": 10,
        }.items():
            setattr(self.cfg, name, value)
        for bonus in db.scalars(select(BonusCampaign).where(BonusCampaign.campaign_code.is_(None))):
            bonus.enabled = False
        db.flush()
        monkeypatch.setattr(settings, "REFERRAL_WORKER_SECRET", SecretStr(SECRET))
        monkeypatch.setattr(settings, "REFERRAL_LINK_BASE_URL", "https://emotalker.app/go/ref/")
        self.admin = self.as_admin()

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Growth", role=role)
        self.db.add(admin)
        self.db.flush()
        app.dependency_overrides[get_current_admin] = lambda: admin
        return admin

    def account(self, name="EmoTalker Marketing", age_days=90):
        user = User(email=f"acct-{uuid4().hex}@example.test", name=name, is_active=True,
                    created_at=datetime.now(timezone.utc) - timedelta(days=age_days))
        self.db.add(user)
        self.db.flush()
        return user

    def create(self, **values):
        body = {
            "name": "Tea Cup QR", "slug": f"tea-{uuid4().hex[:8]}", "campaign_type": "qr_marketing",
            "reward_recipient_mode": "designated_account", "beneficiary_user_id": str(self.account().id),
            "referrer_reward_enabled": True, "referrer_reward_coins": 100,
            "friend_reward_enabled": True, "friend_reward_coins": 50,
            "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60, **values,
        }
        response = self.client.post(CAMPAIGNS, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def live(self, **values):
        data = self.create(**values)
        response = self.client.post(f"{CAMPAIGNS}/{data['id']}/activate")
        assert response.status_code == 200, response.text
        return response.json()

    def new_user(self):
        user, created = get_or_create_google_user(self.db, {
            "google_id": f"g-{uuid4().hex}", "email": f"new-{uuid4().hex}@example.test", "name": "Asha",
        })
        assert created
        return user

    def join(self, code, user=None, **kwargs):
        """Attribute a fresh account to ``code`` the way sign-in does."""
        user = user or self.new_user()
        result = rs.attribute_signup(self.db, user.id, code, source=kwargs.pop("source", "install_referrer"), **kwargs)
        self.db.flush()
        return user, result

    def referral(self, user) -> Referral | None:
        self.db.expire_all()
        return self.db.scalar(select(Referral).where(Referral.referred_user_id == user.id))

    def attribution(self, user) -> MarketingAttribution | None:
        self.db.expire_all()
        return self.db.get(MarketingAttribution, user.id)

    def call(self, caller, *, seconds=65, debit=10, purchased=True):
        host = Host(user_id=self.account(name="Host").id)
        self.db.add(host)
        self.db.flush()
        connected = datetime.now(timezone.utc) - timedelta(seconds=seconds + 5)
        call = Call(caller_id=caller.id, host_id=host.id, room_name=uuid4().hex, call_type="audio",
                    coins_per_minute=10, status="accepted", connected_at=connected)
        self.db.add(call)
        self.db.flush()
        wallet = get_or_create_wallet(self.db, caller.id)
        if purchased:
            record_locked_wallet_change(self.db, wallet, 100, "credit", uuid4().hex, description="Test funds")
        record_locked_wallet_change(self.db, wallet, debit, "debit", uuid4().hex, call_id=call.id)
        call.coins_charged, call.host_earnings_coins, call.platform_revenue_coins = debit, debit // 2, debit - debit // 2
        call.status = "ended"
        call.ended_at = connected + timedelta(seconds=seconds)
        call.duration_seconds = seconds
        call.billing_reconciled_at = datetime.now(timezone.utc)
        self.db.flush()
        return call

    def backdate(self, user, minutes=5):
        referral = self.referral(user)
        referral.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        attribution = self.db.get(MarketingAttribution, user.id)
        if attribution is not None:
            attribution.registered_at = referral.created_at
        self.db.flush()
        return referral

    def balance(self, user_id):
        self.db.expire_all()
        return self.db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user_id)) or 0

    def rewards(self, referral):
        return self.db.scalars(select(ReferralReward).where(ReferralReward.referral_id == referral.id)).all()

    def audit(self):
        return self.db.scalars(select(AdminAuditLog.action).where(AdminAuditLog.admin_id == self.admin.id)
                               .order_by(AdminAuditLog.created_at)).all()

    def login(self, **body):
        google_id = f"g-{uuid4().hex}"
        self.monkeypatch.setattr(auth, "verify_google_token", lambda token: {
            "google_id": google_id, "email": f"{google_id}@example.test", "name": "New User", "profile_picture": None,
        })
        response = self.client.post(GOOGLE, json={"id_token": "token", **body})
        assert response.status_code in (200, 201), response.text
        return response.json()


@pytest.fixture
def env(pg_engine, monkeypatch):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield Env(db, monkeypatch)
        finally:
            for dependency in (get_db, get_current_admin):
                app.dependency_overrides.pop(dependency, None)
            db.close()
            outer.rollback()


# --- creation, codes and lifecycle ----------------------------------------------------

def test_create_campaign_generates_code_link_and_audit(env):
    data = env.create(slug="tea-cup-chennai")

    assert data["status"] == "draft" and not data["accepting_referrals"]
    assert data["referral_code"].startswith("TEACUPCHEN") and len(data["referral_code"]) == 14
    assert (data["utm_source"], data["utm_medium"], data["utm_campaign"]) == ("qr_code", "qr", "tea-cup-chennai")
    assert data["link"] == (f"https://emotalker.app/go/ref/{data['referral_code']}"
                            "?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup-chennai")
    assert data["beneficiary"]["is_active"] is True
    assert env.audit() == ["marketing.campaign.create"]
    duplicate = env.client.post(CAMPAIGNS, json={"name": "Again", "slug": "tea-cup-chennai"})
    assert duplicate.status_code == 409


def test_custom_codes_are_unique_and_case_insensitive(env):
    first = env.create(referral_code="teacup2027")
    assert first["referral_code"] == "TEACUP2027"

    taken = env.client.post(CAMPAIGNS, json={"name": "Copy", "slug": f"copy-{uuid4().hex[:6]}", "referral_code": "TeaCup2027"})
    assert taken.status_code == 409
    user_shaped = env.client.post(CAMPAIGNS, json={"name": "Hex", "slug": f"hex-{uuid4().hex[:6]}", "referral_code": "ABCDEF0123"})
    assert user_shaped.status_code == 422
    check = env.client.get(f"{CAMPAIGNS}/code-availability", params={"code": "teacup2027"}).json()
    assert check == {"code": "TEACUP2027", "available": False, "reason": "taken"}
    assert env.client.get(f"{CAMPAIGNS}/code-availability", params={"code": "FRESH-CODE"}).json()["available"] is True


def test_activation_requires_a_usable_reward_account(env):
    no_account = env.create(beneficiary_user_id=None)
    response = env.client.post(f"{CAMPAIGNS}/{no_account['id']}/activate")
    assert response.status_code == 422

    blocked = env.account()
    blocked.is_active = False
    env.db.flush()
    inactive = env.create(beneficiary_user_id=str(blocked.id))
    assert env.client.post(f"{CAMPAIGNS}/{inactive['id']}/activate").status_code == 422

    too_new = env.create(beneficiary_user_id=str(env.account(age_days=1).id), minimum_beneficiary_account_age_days=30)
    assert env.client.post(f"{CAMPAIGNS}/{too_new['id']}/activate").status_code == 422

    # Friend-only campaigns need no reward account.
    friend_only = env.create(reward_recipient_mode="none", beneficiary_user_id=None, referrer_reward_enabled=False)
    assert env.client.post(f"{CAMPAIGNS}/{friend_only['id']}/activate").json()["status"] == "active"


def test_lifecycle_transitions_and_code_change(env):
    data = env.live()
    cid, old_code = data["id"], data["referral_code"]

    assert env.client.post(f"{CAMPAIGNS}/{cid}/code", json={}).status_code == 409  # active: not allowed
    assert env.client.post(f"{CAMPAIGNS}/{cid}/pause").json()["status"] == "paused"
    assert env.client.post(f"{CAMPAIGNS}/{cid}/pause").status_code == 409
    changed = env.client.post(f"{CAMPAIGNS}/{cid}/code", json={"referral_code": "TEACUP-NEW"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["referral_code"] == "TEACUP-NEW"
    assert [c["code"] for c in changed.json()["code_history"] if not c["is_active"]] == [old_code]
    assert env.client.post(f"{CAMPAIGNS}/{cid}/activate").json()["accepting_referrals"] is True

    # The retired code no longer creates referrals, and is never reused.
    user, result = env.join(old_code)
    assert result == "rejected" and env.referral(user) is None
    assert env.attribution(user).outcome == "campaign_inactive"
    assert mc.code_problem(env.db, old_code) == "taken"

    assert env.client.post(f"{CAMPAIGNS}/{cid}/archive").json()["status"] == "archived"
    assert env.client.patch(f"{CAMPAIGNS}/{cid}", json={"name": "Renamed"}).status_code == 409
    assert env.client.post(f"{CAMPAIGNS}/{cid}/activate").status_code == 409
    assert {"marketing.campaign.pause", "marketing.campaign.code_change", "marketing.campaign.archive"} <= set(env.audit())


# --- acceptance --------------------------------------------------------------------

def test_paused_and_future_campaigns_accept_nobody(env):
    paused = env.live()
    env.client.post(f"{CAMPAIGNS}/{paused['id']}/pause")
    user, result = env.join(paused["referral_code"])
    assert result == "rejected" and env.referral(user) is None
    assert env.attribution(user).outcome == "campaign_inactive"

    later = env.live(starts_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat())
    user, result = env.join(later["referral_code"])
    assert result == "rejected" and env.referral(user) is None


def test_campaigns_do_not_depend_on_the_organic_program(env):
    env.cfg.enabled = False
    env.db.flush()
    data = env.live()
    user, result = env.join(data["referral_code"])
    assert result == "attributed"
    referral = env.referral(user)
    assert referral.campaign_id is not None and referral.referral_code is None


def test_lifetime_and_daily_limits(env):
    data = env.live(max_lifetime_referrals=1)
    first, _ = env.join(data["referral_code"])
    second, result = env.join(data["referral_code"])
    assert env.referral(first) is not None
    assert result == "rejected" and env.referral(second) is None
    assert env.attribution(second).outcome == "limit_reached"

    daily = env.live(max_daily_referrals=1)
    env.join(daily["referral_code"])
    late, _ = env.join(daily["referral_code"])
    assert env.attribution(late).outcome == "limit_reached"


def test_existing_and_self_referrals_are_refused(env):
    data = env.live()
    campaign = env.db.get(MarketingCampaign, data["id"])
    beneficiary = env.db.get(User, campaign.beneficiary_user_id)
    beneficiary.created_at = datetime.now(timezone.utc)
    env.db.flush()
    _, result = env.join(data["referral_code"], user=beneficiary)
    assert result == "rejected" and env.referral(beneficiary) is None

    user, _ = env.join(data["referral_code"])
    _, again = env.join(data["referral_code"], user=user)
    assert again == "rejected"
    assert env.db.scalar(select(func.count()).select_from(Referral).where(Referral.referred_user_id == user.id)) == 1


def test_tracking_only_campaign_counts_without_a_referral(env):
    data = env.live(reward_recipient_mode="none", beneficiary_user_id=None, referrer_reward_enabled=False,
                    friend_reward_enabled=False, friend_reward_coins=0)
    user, result = env.join(data["referral_code"])
    assert result == "rejected" and env.referral(user) is None
    assert env.attribution(user).outcome == "tracked"

    # The user can still use a friend's code afterwards.
    friend = env.account(name="Friend")
    referral = rs.claim_referral(env.db, user.id, rs.get_user_code(env.db, friend.id).referral_code, source="manual")
    assert referral.campaign_id is None and referral.referrer_user_id == friend.id


# --- rewards ----------------------------------------------------------------------

def test_tea_cup_end_to_end_with_tracking_and_rewards(env):
    data = env.live(slug="tea-cup-e2e", name="Tea Cup")
    cid, code = data["id"], data["referral_code"]
    batch = env.client.post(f"{CAMPAIGNS}/{cid}/batches", json={
        "name": "Chennai batch 1", "utm_content": "chennai-batch-1", "quantity_distributed": 5000})
    assert batch.status_code == 201, batch.text
    assert batch.json()["link"].endswith("utm_campaign=tea-cup-e2e&utm_content=chennai-batch-1")
    utm = {"utm_source": "qr_code", "utm_medium": "qr", "utm_campaign": "tea-cup-e2e", "utm_content": "Chennai-Batch-1"}

    # Click (Worker), then first open (app), then sign-in with the install referrer.
    click = env.client.post(f"{V1}/link-opened", headers={"X-Referral-Worker-Secret": SECRET},
                            json={"referral_code": code.lower(), "visitor_key": "v1", **utm})
    assert click.json()["data"] == {"recorded": True}
    install_id = uuid4().hex
    opened = env.client.post(f"{V1}/first-open", json={"referral_code": code, "install_id": install_id, **utm})
    assert opened.json()["data"] == {"recorded": True}
    again = env.client.post(f"{V1}/first-open", json={"referral_code": code, "install_id": install_id, **utm})
    assert again.json()["data"] == {"recorded": False}
    body = env.login(install_referral_code=code, install_id=install_id, campaign_code="tea-cup-e2e",
                     install_utm_source="qr_code", install_utm_medium="qr", install_utm_content="chennai-batch-1")
    user = env.db.get(User, body["user"]["id"])

    referral = env.backdate(user)
    assert referral.campaign_batch_id == batch.json()["id"] or str(referral.campaign_batch_id) == batch.json()["id"]
    assert (referral.rules_snapshot["referrer_coins"], referral.rules_snapshot["friend_coins"]) == (100, 50)
    attribution = env.attribution(user)
    assert attribution.outcome == "referred" and attribution.first_open_at is not None
    assert attribution.source == "install_referrer"

    beneficiary_id = env.db.get(MarketingCampaign, cid).beneficiary_user_id
    before = env.balance(beneficiary_id)
    assert rs.reward_qualified_call(env.db, env.call(user).id)
    assert env.balance(beneficiary_id) - before == 100
    assert {(r.reward_type, r.coins) for r in env.rewards(referral)} == {("referrer", 100), ("referred", 50)}

    analytics = env.client.get(f"{CAMPAIGNS}/{cid}/analytics", params={"group_by": "batch"}).json()
    observed = analytics["observed"]
    assert (observed["link_clicks"], observed["first_opens"], observed["registrations"]) == (1, 1, 1)
    assert (observed["paid_calls"], observed["qualified_referrals"]) == (1, 1)
    assert (observed["referrer_coins_distributed"], observed["friend_coins_distributed"]) == (100, 50)
    assert analytics["estimated"]["unique_clicks"] == 1
    row, = [r for r in analytics["breakdown"] if r["label"] == "Chennai batch 1"]
    assert (row["link_clicks"], row["first_opens"], row["registrations"], row["qualified_referrals"]) == (1, 1, 1, 1)

    listed = env.client.get(CAMPAIGNS, params={"search": code}).json()["items"]
    assert listed[0]["registrations"] == 1 and listed[0]["reward_coins_distributed"] == 150
    exported = list(csv.DictReader(io.StringIO(env.client.get(f"{CAMPAIGNS}/{cid}/export.csv").text)))
    assert exported[0]["user_id"] == str(user.id) and exported[0]["batch"] == "Chennai batch 1"
    assert exported[0]["referrer_coins"] == "100" and exported[0]["friend_coins"] == "50"
    assert "marketing.campaign.export" in env.audit()


def test_rewards_are_fixed_at_sign_up(env):
    data = env.live()
    user, _ = env.join(data["referral_code"])
    env.backdate(user)

    patched = env.client.patch(f"{CAMPAIGNS}/{data['id']}", json={
        "referrer_reward_coins": 999, "friend_reward_coins": 999, "qualification_event": "registration"})
    assert patched.status_code == 200, patched.text
    rs.qualify_campaign_registrations(env.db)
    assert env.referral(user).status == "registered"  # still waits for a paid call

    referral = env.referral(user)
    assert rs.reward_qualified_call(env.db, env.call(user).id)
    assert {(r.reward_type, r.coins) for r in env.rewards(referral)} == {("referrer", 100), ("referred", 50)}

    later, _ = env.join(data["referral_code"])
    assert env.referral(later).rules_snapshot["friend_coins"] == 999


def test_campaigns_and_organic_referrals_stay_independent(env):
    tea = env.live(name="Tea Cup", referrer_reward_coins=100, friend_reward_coins=50)
    influencer_account = env.account(name="Influencer")
    influencer = env.live(name="Influencer", campaign_type="influencer", reward_recipient_mode="beneficiary_account",
                          beneficiary_user_id=str(influencer_account.id), referrer_reward_coins=250,
                          friend_reward_coins=75, qualification_event="paid_call", min_call_seconds=30)
    friend = env.account(name="Friend")

    tea_user, _ = env.join(tea["referral_code"])
    influencer_user, _ = env.join(influencer["referral_code"])
    organic_user = env.new_user()
    rs.claim_referral(env.db, organic_user.id, rs.get_user_code(env.db, friend.id).referral_code, source="manual")
    for user in (tea_user, influencer_user, organic_user):
        env.backdate(user)
        assert rs.reward_qualified_call(env.db, env.call(user, seconds=65).id)

    def paid(user):
        return {(r.reward_type, r.coins) for r in env.rewards(env.referral(user))}

    assert paid(tea_user) == {("referrer", 100), ("referred", 50)}
    assert paid(influencer_user) == {("referrer", 250), ("referred", 75)}
    assert paid(organic_user) == {("referrer", 100), ("referred", 50)}
    assert env.referral(influencer_user).referrer_user_id == influencer_account.id
    tea_stats = env.client.get(f"{CAMPAIGNS}/{tea['id']}/analytics").json()["observed"]
    assert (tea_stats["registrations"], tea_stats["referrer_coins_distributed"]) == (1, 100)

    # Organic overview lists friends only; campaign referrals are filterable.
    organic = env.client.get("/api/v1/admin/referrals", params={"kind": "organic", "search": friend.email}).json()
    assert organic["total"] == 1 and organic["items"][0]["kind"] == "organic"
    by_campaign = env.client.get("/api/v1/admin/referrals", params={"campaign_id": influencer["id"]}).json()
    assert by_campaign["total"] == 1 and by_campaign["items"][0]["snapshot_referrer_coins"] == 250


def test_friend_only_campaign_qualifies_on_registration(env):
    data = env.live(reward_recipient_mode="none", beneficiary_user_id=None, referrer_reward_enabled=False,
                    friend_reward_coins=40, qualification_event="registration")
    user, _ = env.join(data["referral_code"])
    referral = env.referral(user)
    assert referral.referrer_user_id is None

    assert rs.qualify_campaign_registrations(env.db) >= 1
    assert rs.qualify_campaign_registrations(env.db) == 0
    assert {(r.reward_type, r.coins) for r in env.rewards(referral)} == {("referred", 40)}
    assert env.balance(user.id) == 40

    listed = env.client.get(f"{CAMPAIGNS}/{data['id']}/referrals").json()
    assert listed["items"][0]["referrer"] is None and listed["items"][0]["status"] == "rewarded"


def test_first_purchase_campaign_honours_minimum(env):
    data = env.live(qualification_event="first_purchase", min_purchase_coins=200)
    user, _ = env.join(data["referral_code"])
    env.backdate(user, minutes=30)
    wallet = get_or_create_wallet(env.db, user.id)

    record_locked_wallet_change(env.db, wallet, 100, "purchase", uuid4().hex, description="Small pack")
    rs.qualify_first_purchases(env.db)
    assert env.referral(user).status == "registered"
    record_locked_wallet_change(env.db, wallet, 250, "purchase", uuid4().hex, description="Coin pack")
    assert rs.qualify_first_purchases(env.db) == 1
    assert env.referral(user).status == "rewarded"


def test_crediting_happens_once(env):
    data = env.live(qualification_event="paid_call", min_call_seconds=30)
    user, _ = env.join(data["referral_code"])
    env.backdate(user)
    call = env.call(user)
    assert rs.reward_qualified_call(env.db, call.id)
    assert not rs.reward_qualified_call(env.db, call.id)
    assert not rs.reward_qualified_call(env.db, env.call(user).id)
    assert len(env.rewards(env.referral(user))) == 2


# --- fraud review ------------------------------------------------------------------

def test_held_referrals_need_approval_and_pay_once(env):
    data = env.live(hold_all_for_review=True)
    user, _ = env.join(data["referral_code"])
    referral = env.backdate(user)
    assert referral.flagged and "manual_review" in referral.flag_reasons

    assert not rs.reward_qualified_call(env.db, env.call(user).id)
    assert env.referral(user).status == "qualified" and env.rewards(referral) == []
    listed = env.client.get(CAMPAIGNS, params={"search": data["referral_code"]}).json()["items"][0]
    assert listed["pending_reviews"] == 1

    approved = env.client.post(f"/api/v1/admin/referrals/{referral.id}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["kind"] == "campaign" and approved.json()["rules_snapshot"]["referrer_coins"] == 100
    assert env.client.post(f"/api/v1/admin/referrals/{referral.id}/approve").status_code == 409
    assert {(r.reward_type, r.coins) for r in env.rewards(referral)} == {("referrer", 100), ("referred", 50)}


def test_network_and_threshold_flags(env):
    data = env.live(max_network_signups_per_day=1, manual_review_threshold_per_day=2)
    first, _ = env.join(data["referral_code"], ip="198.51.100.7")
    second, _ = env.join(data["referral_code"], ip="198.51.100.7")
    third, _ = env.join(data["referral_code"], ip="198.51.100.8")
    assert not env.referral(first).flagged
    assert env.referral(second).flag_reasons == ["network_limit"]
    assert env.referral(third).flag_reasons == ["review_threshold"]

    relaxed = env.live(fraud_checks_enabled=False, max_network_signups_per_day=1)
    env.join(relaxed["referral_code"], ip="198.51.100.9")
    other, _ = env.join(relaxed["referral_code"], ip="198.51.100.9")
    assert not env.referral(other).flagged


def test_beneficiary_closed_after_activation_holds_referrals(env):
    data = env.live()
    beneficiary = env.db.get(User, env.db.get(MarketingCampaign, data["id"]).beneficiary_user_id)
    beneficiary.is_active = False
    env.db.flush()
    user, _ = env.join(data["referral_code"])
    assert env.referral(user).flag_reasons == ["beneficiary_ineligible"]


# --- sign-in paths -----------------------------------------------------------------

def test_legacy_utm_campaign_code_is_attributed(env):
    data = env.live(reward_recipient_mode="none", beneficiary_user_id=None, referrer_reward_enabled=False,
                    friend_reward_enabled=False, friend_reward_coins=0, referral_code=f"TEA{uuid4().hex[:5].upper()}X")
    body = env.login(campaign_code=data["referral_code"].lower())
    attribution = env.attribution(env.db.get(User, body["user"]["id"]))
    assert (attribution.source, attribution.outcome) == ("legacy_utm", "tracked")


def test_older_app_builds_are_attributed_by_utm_campaign(env):
    # Builds that only read ten-character codes still send utm_campaign.
    data = env.live(slug=f"tea-old-{uuid4().hex[:6]}", referral_code=f"TEA-OLD-{uuid4().hex[:6].upper()}")
    body = env.login(campaign_code=data["utm_campaign"], app_version="1.3.0")
    user = env.db.get(User, body["user"]["id"])
    referral = env.referral(user)
    assert referral is not None and str(referral.campaign_id) == data["id"]
    assert referral.attribution_source == "legacy_utm"

    # A tag shared by two campaigns attributes nothing.
    env.live(utm_campaign=data["utm_campaign"])
    other = env.login(campaign_code=data["utm_campaign"])
    assert env.referral(env.db.get(User, other["user"]["id"])) is None


def test_campaign_signup_bonus_follows_the_campaign_code(env):
    data = env.create(reward_recipient_mode="none", beneficiary_user_id=None, referrer_reward_enabled=False,
                      friend_reward_enabled=False, friend_reward_coins=0, signup_bonus_enabled=True,
                      signup_bonus={"bonus_coins": 25, "validity_days": 10})
    assert data["signup_bonus"]["paying"] is False  # drafts never pay
    data = env.client.post(f"{CAMPAIGNS}/{data['id']}/activate").json()
    assert data["signup_bonus"]["paying"] is True

    body = env.login(install_referral_code=data["referral_code"], campaign_code="something-else")
    assert body["registration_bonus"]["coins"] == 25
    assert body["registration_bonus"]["campaign_code"] == data["referral_code"]

    env.client.post(f"{CAMPAIGNS}/{data['id']}/pause")
    assert env.db.scalar(select(BonusCampaign.enabled).where(BonusCampaign.marketing_campaign_id == data["id"])) is False


def test_bad_install_codes_never_block_sign_in(env):
    for code in ("NOPE-NOT-REAL", "x", "A" * 64):
        body = env.login(install_referral_code=code, install_id=uuid4().hex)
        assert body["is_new_user"] is True


def test_link_and_first_open_endpoints_ignore_unknown_codes(env):
    assert env.client.post(f"{V1}/link-opened", headers={"X-Referral-Worker-Secret": SECRET},
                           json={"referral_code": "UNKNOWN-CODE"}).json()["data"] == {"recorded": False}
    assert env.client.post(f"{V1}/link-opened", headers={"X-Referral-Worker-Secret": "wrong"},
                           json={"referral_code": "UNKNOWN-CODE"}).status_code == 401
    assert env.client.post(f"{V1}/first-open", json={"referral_code": "UNKNOWN-CODE",
                                                     "install_id": uuid4().hex}).json()["data"] == {"recorded": False}
    assert env.client.post(f"{V1}/first-open", json={"referral_code": "X", "install_id": "short"}).status_code == 422
    # Organic codes still count clicks exactly as before.
    friend = env.account()
    code = rs.get_user_code(env.db, friend.id).referral_code
    before = env.db.scalar(select(func.count()).select_from(ReferralEvent).where(
        ReferralEvent.referral_code == code, ReferralEvent.event_type == "link_opened"))
    env.client.post(f"{V1}/link-opened", headers={"X-Referral-Worker-Secret": SECRET}, json={"referral_code": code})
    after = env.db.scalar(select(func.count()).select_from(ReferralEvent).where(
        ReferralEvent.referral_code == code, ReferralEvent.event_type == "link_opened", ReferralEvent.campaign_id.is_(None)))
    assert after == before + 1


def test_clicks_store_source_device_and_location(env):
    data = env.live(slug="geo-clicks", name="Geo clicks")
    cid, code = data["id"], data["referral_code"]
    worker = {"X-Referral-Worker-Secret": SECRET}
    clicks = [
        {"click_source": "instagram", "device": "ios", "country": "IN", "region": "Kerala", "city": "Kochi",
         "visitor_key": "a"},
        {"click_source": "instagram", "device": "android", "country": "in", "region": "Kerala", "city": "Kochi",
         "visitor_key": "b"},
        {"click_source": "other_website", "referrer_host": "WWW.TeaBlog.in.", "device": "desktop", "country": "AE",
         "region": "Dubai", "city": "Dubai"},
        # Malformed values are dropped; the click still counts.
        {"click_source": "myspace", "device": "fridge", "country": "XX", "city": "  ", "referrer_host": "not a host"},
    ]
    for extra in clicks:
        response = env.client.post(f"{V1}/link-opened", headers=worker, json={"referral_code": code, **extra})
        assert response.json()["data"] == {"recorded": True}, response.text

    events = env.client.get(f"{CAMPAIGNS}/{cid}/events", params={"event_type": "link_opened"}).json()["items"]
    by_city = {e["city"]: e for e in events}
    assert by_city["Kochi"]["country"] == "IN" and by_city["Kochi"]["region"] == "Kerala"
    assert by_city["Dubai"]["referrer_host"] == "www.teablog.in" and by_city["Dubai"]["click_source"] == "other_website"
    bad = by_city[None]
    assert (bad["click_source"], bad["device"], bad["country"], bad["referrer_host"]) == (None, None, None, None)

    def breakdown(group):
        response = env.client.get(f"{CAMPAIGNS}/{cid}/analytics", params={"group_by": group})
        assert response.status_code == 200, response.text
        return {row["label"]: row for row in response.json()["breakdown"]}

    countries = breakdown("country")
    assert countries["IN"]["link_clicks"] == 2 and countries["AE"]["link_clicks"] == 1
    assert countries["(unknown)"]["link_clicks"] == 1
    cities = breakdown("city")
    assert cities["Kochi, Kerala, IN"]["link_clicks"] == 2
    assert cities["Kochi, Kerala, IN"]["unique_clicks_estimated"] == 2
    assert cities["Kochi, Kerala, IN"]["key"] == "Kochi|Kerala|IN"
    assert breakdown("click_source")["instagram"]["link_clicks"] == 2
    assert breakdown("device")["desktop"]["link_clicks"] == 1
    assert env.client.get(f"{CAMPAIGNS}/{cid}/analytics", params={"group_by": "latitude"}).status_code == 422


def test_link_opened_still_accepts_old_worker_bodies(env):
    data = env.live(slug="old-worker", name="Old worker")
    response = env.client.post(f"{V1}/link-opened", headers={"X-Referral-Worker-Secret": SECRET},
                               json={"referral_code": data["referral_code"], "utm_source": "qr"})
    assert response.json()["data"] == {"recorded": True}
    event = env.client.get(f"{CAMPAIGNS}/{data['id']}/events").json()["items"][0]
    assert event["country"] is None and event["click_source"] is None


# --- batches, expenses and permissions -------------------------------------------------

def test_batches_and_expenses(env):
    data = env.create()
    cid = data["id"]
    batch = env.client.post(f"{CAMPAIGNS}/{cid}/batches", json={"name": "B1", "utm_content": "b1"}).json()
    assert env.client.post(f"{CAMPAIGNS}/{cid}/batches", json={"name": "Dup", "utm_content": "b1"}).status_code == 409
    renamed = env.client.patch(f"{CAMPAIGNS}/{cid}/batches/{batch['id']}", json={"name": "Batch one", "quantity_distributed": 10})
    assert renamed.json()["name"] == "Batch one" and renamed.json()["utm_content"] == "b1"
    assert env.client.patch(f"{CAMPAIGNS}/{cid}/batches/{batch['id']}", json={"utm_content": "b2"}).status_code == 422

    expense = env.client.post(f"{CAMPAIGNS}/{cid}/expenses", json={
        "amount": "1200.50", "incurred_on": datetime.now(timezone.utc).date().isoformat(), "description": "Cups"})
    assert expense.status_code == 201, expense.text
    assert env.client.get(f"{CAMPAIGNS}/{cid}/analytics").json()["observed"]["campaign_expenses"] == "1200.50"
    voided = env.client.post(f"{CAMPAIGNS}/{cid}/expenses/{expense.json()['id']}/void", json={"reason": "Entered twice"})
    assert voided.json()["voided_at"] is not None
    assert env.client.post(f"{CAMPAIGNS}/{cid}/expenses/{expense.json()['id']}/void",
                           json={"reason": "Again"}).status_code == 409
    assert env.client.get(f"{CAMPAIGNS}/{cid}/analytics").json()["observed"]["campaign_expenses"] == "0"
    assert {"marketing.campaign.batch_create", "marketing.campaign.batch_update", "marketing.campaign.expense_create",
            "marketing.campaign.expense_void"} <= set(env.audit())


def test_permissions(env):
    data = env.create()
    env.as_admin(role="finance")
    assert env.client.get(CAMPAIGNS).status_code == 200
    assert env.client.get(f"{CAMPAIGNS}/{data['id']}/referrals").status_code == 200
    assert env.client.post(CAMPAIGNS, json={"name": "X", "slug": "x-finance"}).status_code == 403
    assert env.client.patch(f"{CAMPAIGNS}/{data['id']}", json={"name": "X"}).status_code == 403
    assert env.client.post(f"{CAMPAIGNS}/{data['id']}/activate").status_code == 403
    env.as_admin(role="support")
    assert env.client.get(CAMPAIGNS).status_code == 403
    assert env.client.get(f"{CAMPAIGNS}/{data['id']}/analytics").status_code == 403


def test_missing_campaign_is_404(env):
    missing = uuid4()
    assert env.client.get(f"{CAMPAIGNS}/{missing}").status_code == 404
    assert env.client.post(f"{CAMPAIGNS}/{missing}/activate").status_code == 404
    assert env.client.get(f"{CAMPAIGNS}/{missing}/analytics").status_code == 404


def test_migrated_bonus_campaign_codes_resolve(env):
    """Codes moved from bonus_campaigns keep working as campaign codes."""
    moved = env.db.scalars(select(BonusCampaign).where(BonusCampaign.marketing_campaign_id.is_not(None))).all()
    for bonus in moved:
        code = env.db.scalar(select(MarketingCampaignCode).where(
            MarketingCampaignCode.campaign_id == bonus.marketing_campaign_id, MarketingCampaignCode.is_active.is_(True)))
        assert code is not None
        assert mc.bonus_code_for(env.db, code.code) == bonus.campaign_code


# --- concurrency ---------------------------------------------------------------------

def test_concurrent_sign_ups_respect_the_lifetime_limit(pg_engine):
    tag = uuid4().hex[:8]
    with Session(pg_engine) as db:
        campaign = MarketingCampaign(
            name=f"Race {tag}", slug=f"race-{tag}", status="active", reward_recipient_mode="none",
            friend_reward_enabled=True, friend_reward_coins=10, max_lifetime_referrals=1,
            qualification_event="paid_call",
        )
        db.add(campaign)
        db.flush()
        db.add(MarketingCampaignCode(campaign_id=campaign.id, code=f"RACE-{tag.upper()}"))
        campaign_id = campaign.id
        users = [User(email=f"race-{tag}-{i}@example.test", google_id=f"race-{tag}-{i}", is_active=True) for i in range(4)]
        db.add_all(users)
        db.commit()
        user_ids = [u.id for u in users]
        code = f"RACE-{tag.upper()}"

    barrier = threading.Barrier(len(user_ids))
    results = []

    def sign_up(user_id):
        with Session(pg_engine) as db:
            barrier.wait()
            results.append(rs.attribute_signup(db, user_id, code, source="install_referrer"))
            db.commit()

    threads = [threading.Thread(target=sign_up, args=(user_id,)) for user_id in user_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with Session(pg_engine) as db:
        accepted = db.scalar(select(func.count()).select_from(Referral).where(Referral.campaign_id == campaign_id))
        outcomes = sorted(db.scalars(select(MarketingAttribution.outcome).where(
            MarketingAttribution.campaign_id == campaign_id)).all())
    assert accepted == 1 and sorted(results).count("attributed") == 1
    assert outcomes == ["limit_reached"] * 3 + ["referred"]
