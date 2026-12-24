"""First-registration bonus coins, promotional wallet balance and bonus analytics.

Pure tests need nothing. Database tests need CALLS_TEST_DATABASE_URL pointing
to a migrated disposable *_test PostgreSQL database. Most run inside a
rolled-back transaction; the concurrency tests commit for real (the ledger
is append-only), using unique users and campaign codes per run.
"""

import os
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.routes import auth
from app.core.admin_dependencies import get_current_admin
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.models import User
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.marketing_campaign import MarketingCampaign
from app.models.registration_bonus import BonusCampaign, BonusGrant, UserSignupAttribution
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.schemas.registration_bonus import BonusCampaignCreate, BonusCampaignUpdate
from app.services import registration_bonus_service as rb
from app.services.wallet_service import (
    expire_due_promo_coins,
    get_or_create_wallet,
    get_wallet_for_update,
    record_locked_wallet_change,
)

GOOGLE = "/api/v1/auth/google"
CONFIG = "/api/v1/admin/marketing/bonus-config"
ANALYTICS = "/api/v1/admin/marketing/bonus-analytics"


# ---------------------------------------------------------------------------
# Pure
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("raw", "code"), [
    ("TEA2027", "TEA2027"), (" tea2027 ", "TEA2027"), ("tea-shop_01", "TEA-SHOP_01"),
    ("", None), ("x", None), ("TEA 2027", None), ("<script>", None), ("A" * 41, None), (None, None),
])
def test_campaign_codes_are_normalized_or_dropped(raw, code):
    assert rb.normalize_campaign_code(raw) == code


@pytest.mark.parametrize(("version", "minimum", "ok"), [
    ("1.4.0", "1.4.0", True), ("1.10.0", "1.9.9", True), ("1.4", "1.4.0", True),
    ("1.3.9+45", "1.4.0", False), ("2.0.0-beta", "1.4.0", True),
])
def test_app_version_comparison(version, minimum, ok):
    assert (rb.version_tuple(version) >= rb.version_tuple(minimum)) is ok


def test_identity_hash_is_stable_and_not_the_raw_id():
    assert rb.identity_hash("1234567890") == rb.identity_hash("1234567890")
    assert "1234567890" not in rb.identity_hash("1234567890")
    assert rb.identity_hash(None) is None


def test_message_template_inserts_amount():
    assert rb.render_message("You received {coins} free coins", 150) == "You received 150 free coins"


def test_config_schema_validation():
    good = {"campaign_code": "tea2027", "name": "Tea", "bonus_coins": 100, "description": "Welcome",
            "notification_message": "Hi {coins}"}
    assert BonusCampaignCreate(**good).campaign_code == "TEA2027"
    for bad in (
        {"campaign_code": "bad code"},
        {"bonus_coins": 0},
        {"campaign_code": None},
        {"starts_at": "2027-01-02T00:00:00Z", "ends_at": "2027-01-01T00:00:00Z"},
        {"starts_at": "2027-01-02T00:00:00"},
        {"min_app_version": "latest"},
        {"name": "   "},
    ):
        with pytest.raises(ValidationError):
            BonusCampaignCreate(**{**good, **bad})
    with pytest.raises(ValidationError):
        BonusCampaignUpdate(enabled=None)
    assert BonusCampaignUpdate(max_recipients=None).model_fields_set == {"max_recipients"}


def test_new_operations_are_fully_documented():
    schema = app.openapi()
    targets = {
        ("get", CONFIG), ("post", CONFIG), ("patch", CONFIG + "/{config_id}"),
        ("get", ANALYTICS), ("get", "/api/v1/admin/marketing/campaigns/{campaign_id}/bonus-analytics"),
        ("get", "/api/v1/wallet/bonus-history"),
    }
    for method, path in targets:
        operation = schema["paths"][path][method]
        assert operation["summary"] and len(operation["description"]) >= 30, path
        assert "Bearer access token" in operation["description"], path
        assert all(p.get("description") for p in operation.get("parameters", [])), path
        code = "201" if method == "post" else "200"
        ref = operation["responses"][code]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
        assert schema["components"]["schemas"][ref].get("examples"), path
    login = schema["paths"][GOOGLE]["post"]
    body = schema["components"]["schemas"][login["requestBody"]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]]
    assert {"campaign_code", "app_version"} <= set(body["properties"])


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
    if "bonus_campaigns" not in inspect(engine).get_table_names():
        pytest.skip("bonus_campaigns is not migrated in the test database")
    yield engine
    engine.dispose()


class Env:
    def __init__(self, db: Session, monkeypatch):
        self.db = db
        self.monkeypatch = monkeypatch
        self.client = TestClient(app)
        self.default = db.scalar(select(BonusCampaign).where(
            BonusCampaign.bonus_type == "registration", BonusCampaign.campaign_code.is_(None)))
        self.default.enabled = False
        db.flush()

    def configure_default(self, **values):
        for name, value in {"enabled": True, "bonus_coins": 50, "validity_days": 30,
                            "starts_at": None, "ends_at": None, "max_recipients": None,
                            "max_total_coins": None, "min_app_version": None, **values}.items():
            setattr(self.default, name, value)
        self.db.flush()
        return self.default

    def campaign(self, code=None, **values):
        fields = {
            "name": "Test campaign", "enabled": True, "bonus_coins": 100, "validity_days": 30,
            "description": "Welcome to EmoTalker", "notification_message": "You received {coins} free coins",
            **values,
        }
        campaign = BonusCampaign(
            bonus_type="registration", campaign_code=code or f"T{uuid4().hex[:10].upper()}", **fields,
        )
        self.db.add(campaign)
        self.db.flush()
        return campaign

    def register(self, google_id=None, **body):
        google_id = google_id or f"g-{uuid4().hex}"
        self.monkeypatch.setattr(auth, "verify_google_token", lambda token: {
            "google_id": google_id, "email": f"{google_id}@example.test", "name": "New User",
            "profile_picture": None,
        })
        response = self.client.post(GOOGLE, json={"id_token": "token", **body})
        assert response.status_code in (200, 201), response.text
        return response

    def user(self, google_id=None) -> User:
        user = User(email=f"bonus-{uuid4().hex}@example.test", google_id=google_id or f"g-{uuid4().hex}", is_active=True)
        self.db.add(user)
        self.db.flush()
        return user

    def attribute(self, user, code=None, *, version=None, registered_at=None):
        rb.record_signup_attribution(
            self.db, user, campaign_code=code, app_version=version,
            registered_at=registered_at or datetime.now(timezone.utc),
        )
        self.db.flush()

    def as_user(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    def as_admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.test", hashed_password="x", name="Marketing", role=role)
        self.db.add(admin)
        self.db.flush()
        app.dependency_overrides[get_current_admin] = lambda: admin
        return admin

    def wallet(self, user_id) -> Wallet:
        self.db.expire_all()
        return self.db.scalar(select(Wallet).where(Wallet.user_id == user_id))

    def grants(self, user_id):
        return self.db.scalars(select(BonusGrant).where(BonusGrant.user_id == user_id)).all()

    def attribution(self, user_id) -> UserSignupAttribution:
        self.db.expire_all()
        return self.db.get(UserSignupAttribution, user_id)


@pytest.fixture
def env(pg_engine, monkeypatch):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield Env(db, monkeypatch)
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)
            app.dependency_overrides.pop(get_current_admin, None)
            db.close()
            outer.rollback()


# 1. First registration receives the bonus.
def test_first_registration_receives_global_bonus(env):
    env.configure_default(bonus_coins=75, notification_message="Welcome! {coins} FREE coins.")

    response = env.register(app_version="1.4.0")

    assert response.status_code == 201
    bonus = response.json()["registration_bonus"]
    assert bonus["coins"] == 75 and bonus["campaign_code"] is None
    assert bonus["message"] == "Welcome! 75 FREE coins."
    user_id = response.json()["user"]["id"]
    wallet = env.wallet(user_id)
    assert (wallet.balance_coins, wallet.promo_balance_coins) == (75, 75)
    grant, = env.grants(user_id)
    assert grant.coins_remaining == 75 and grant.campaign_id == env.default.id
    assert grant.expires_at - grant.created_at == timedelta(days=30)
    ledger = env.db.get(WalletTransaction, grant.wallet_transaction_id)
    assert (ledger.transaction_type, ledger.amount_coins, ledger.promo_coins) == ("registration_bonus", 75, 75)
    assert env.attribution(user_id).bonus_status == "credited"
    assert (env.default.recipients_count, env.default.coins_distributed) == (1, 75)


# 2. Existing user login receives nothing.
def test_existing_user_login_gets_no_bonus(env):
    env.configure_default()
    first = env.register(google_id="existing-user-google")
    user_id = first.json()["user"]["id"]

    second = env.register(google_id="existing-user-google", campaign_code="TEA2027")

    assert second.status_code == 200 and second.json()["registration_bonus"] is None
    assert len(env.grants(user_id)) == 1 and env.wallet(user_id).balance_coins == 50


def test_users_from_before_the_feature_never_qualify(env):
    env.configure_default()
    user = env.user()  # no signup attribution row
    assert rb.process_registration_bonus(env.db, user.id) is None
    assert env.grants(user.id) == []


# 3. Repeated processing does not duplicate.
def test_repeated_processing_is_idempotent(env):
    env.configure_default()
    user = env.user()
    env.attribute(user)

    first = rb.process_registration_bonus(env.db, user.id)
    second = rb.process_registration_bonus(env.db, user.id)

    assert first is not None and second is None
    assert len(env.grants(user.id)) == 1 and env.wallet(user.id).balance_coins == 50


def test_same_google_identity_cannot_claim_again_after_anonymisation(env):
    env.configure_default()
    first = env.user(google_id="recreated-identity")
    env.attribute(first)
    assert rb.process_registration_bonus(env.db, first.id) is not None
    first.google_id = None  # admin anonymisation frees the Google account
    env.db.flush()

    second = env.user(google_id="recreated-identity")
    env.attribute(second)

    assert rb.process_registration_bonus(env.db, second.id) is None
    assert env.attribution(second.id).bonus_reason == "already_claimed"


# 4. Campaign overrides the global default.
def test_campaign_bonus_overrides_global(env):
    env.configure_default(bonus_coins=50)
    campaign = env.campaign(bonus_coins=100)

    response = env.register(campaign_code=campaign.campaign_code.lower())

    bonus = response.json()["registration_bonus"]
    assert (bonus["coins"], bonus["campaign_code"]) == (100, campaign.campaign_code)
    grant, = env.grants(response.json()["user"]["id"])
    assert grant.campaign_id == campaign.id and grant.attributed_campaign_code == campaign.campaign_code
    assert (campaign.recipients_count, env.default.recipients_count) == (1, 0)


def test_unknown_or_malformed_campaign_code_gets_global_bonus(env):
    env.configure_default(bonus_coins=50)
    unknown = env.register(campaign_code="NOSUCHCODE")
    garbage = env.register(campaign_code="<script>alert(1)</script>")
    assert unknown.json()["registration_bonus"]["coins"] == 50
    assert garbage.status_code == 201 and garbage.json()["registration_bonus"]["coins"] == 50
    assert env.attribution(garbage.json()["user"]["id"]).campaign_code is None


# 5. Disabled configuration prevents credit.
def test_disabled_configuration_prevents_credit(env):
    campaign = env.campaign(enabled=False)

    response = env.register(campaign_code=campaign.campaign_code)

    user_id = response.json()["user"]["id"]
    assert response.json()["registration_bonus"] is None
    assert env.grants(user_id) == [] and env.wallet(user_id).balance_coins == 0
    attribution = env.attribution(user_id)
    assert (attribution.bonus_status, attribution.bonus_reason) == ("not_eligible", "disabled")


# 6. Expired campaign prevents the campaign bonus.
def test_expired_campaign_falls_back_to_global(env):
    now = datetime.now(timezone.utc)
    env.configure_default(bonus_coins=50)
    campaign = env.campaign(starts_at=now - timedelta(days=40), ends_at=now - timedelta(days=10))

    response = env.register(campaign_code=campaign.campaign_code)

    assert response.json()["registration_bonus"]["coins"] == 50
    assert campaign.recipients_count == 0


def test_expired_campaign_without_global_gives_nothing(env):
    now = datetime.now(timezone.utc)
    campaign = env.campaign(ends_at=now - timedelta(days=1))
    user = env.user()
    env.attribute(user, campaign.campaign_code)
    assert rb.process_registration_bonus(env.db, user.id) is None
    assert env.attribution(user.id).bonus_reason == "ended"


def test_campaign_dates_use_registration_time(env):
    now = datetime.now(timezone.utc)
    campaign = env.campaign(ends_at=now - timedelta(minutes=5))
    user = env.user()
    env.attribute(user, campaign.campaign_code, registered_at=now - timedelta(minutes=10))
    assert rb.process_registration_bonus(env.db, user.id).coins == 100


def test_min_app_version(env):
    campaign = env.campaign(min_app_version="1.4.0")
    old, new = env.user(), env.user()
    env.attribute(old, campaign.campaign_code, version="1.3.9")
    env.attribute(new, campaign.campaign_code, version="1.4.2")
    assert rb.process_registration_bonus(env.db, old.id) is None
    assert env.attribution(old.id).bonus_reason == "app_version"
    assert rb.process_registration_bonus(env.db, new.id).coins == 100


def test_ineligible_accounts_get_nothing(env):
    env.configure_default()
    suspended = env.user()
    suspended.suspended_until = datetime.now(timezone.utc) + timedelta(days=1)
    inactive = env.user()
    inactive.is_active = False
    for user in (suspended, inactive):
        env.attribute(user)
        assert rb.process_registration_bonus(env.db, user.id) is None
    assert env.attribution(suspended.id).bonus_reason == "account_suspended"
    assert env.attribution(inactive.id).bonus_reason == "account_inactive"


# 7. Recipient and coin limits.
def test_recipient_limit_is_enforced(env):
    campaign = env.campaign(max_recipients=2)
    results = []
    for _ in range(3):
        user = env.user()
        env.attribute(user, campaign.campaign_code)
        results.append(rb.process_registration_bonus(env.db, user.id))
    assert [r is not None for r in results] == [True, True, False]
    assert env.attribution(user.id).bonus_reason == "recipient_limit"
    assert campaign.recipients_count == 2


def test_total_coin_limit_is_enforced(env):
    campaign = env.campaign(bonus_coins=100, max_total_coins=250)
    credited = []
    for _ in range(3):
        user = env.user()
        env.attribute(user, campaign.campaign_code)
        credited.append(rb.process_registration_bonus(env.db, user.id) is not None)
    assert credited == [True, True, False] and campaign.coins_distributed == 200


# 9 & 10. Wallet balance and history.
def test_wallet_shows_promo_balance_history_and_bonus_history(env):
    env.configure_default(bonus_coins=60)
    response = env.register()
    user = env.db.get(User, response.json()["user"]["id"])
    env.as_user(user)

    balance = env.client.get("/api/v1/wallet").json()["data"]
    history = env.client.get("/api/v1/wallet/transactions").json()["data"]["items"]
    bonuses = env.client.get("/api/v1/wallet/bonus-history").json()["data"]

    assert (balance["balance_coins"], balance["promo_balance_coins"], balance["purchased_balance_coins"]) == (60, 60, 0)
    assert balance["promo_expires_at"] is not None
    assert history[0]["type"] == "registration_bonus" and history[0]["promo_coins"] == 60
    assert bonuses["total"] == 1
    item = bonuses["items"][0]
    assert (item["bonus_type"], item["status"], item["grant_status"], item["coins"]) == (
        "REGISTRATION_BONUS", "SUCCESS", "ACTIVE", 60)


def test_promo_coins_are_spent_first_and_tracked(env):
    env.configure_default(bonus_coins=30)
    user = env.user()
    env.attribute(user)
    rb.process_registration_bonus(env.db, user.id)
    wallet = get_wallet_for_update(env.db, user.id)
    record_locked_wallet_change(env.db, wallet, 100, "credit", f"test-credit:{uuid4()}")

    debit = record_locked_wallet_change(env.db, wallet, 40, "debit", f"test-debit:{uuid4()}")

    assert debit.promo_coins == 30
    assert (wallet.balance_coins, wallet.promo_balance_coins) == (90, 0)
    grant, = env.grants(user.id)
    assert grant.coins_remaining == 0
    next_debit = record_locked_wallet_change(env.db, wallet, 10, "debit", f"test-debit:{uuid4()}")
    assert next_debit.promo_coins == 0


def test_expired_promo_coins_are_removed_and_never_spent(env):
    env.configure_default(bonus_coins=30)
    user = env.user()
    env.attribute(user)
    rb.process_registration_bonus(env.db, user.id)
    wallet = get_wallet_for_update(env.db, user.id)
    record_locked_wallet_change(env.db, wallet, 20, "credit", f"test-credit:{uuid4()}")
    grant, = env.grants(user.id)
    grant.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    env.db.flush()

    debit = record_locked_wallet_change(env.db, wallet, 20, "debit", f"test-debit:{uuid4()}")

    assert debit.promo_coins == 0
    assert (wallet.balance_coins, wallet.promo_balance_coins) == (0, 0)
    assert (grant.coins_remaining, grant.coins_expired) == (0, 30)
    expiry = env.db.scalar(select(WalletTransaction).where(
        WalletTransaction.wallet_id == wallet.id, WalletTransaction.transaction_type == "promo_expiry"))
    assert (expiry.amount_coins, expiry.promo_coins, expiry.balance_after) == (30, 30, 20)
    assert expire_due_promo_coins(env.db, user.id) == 0  # nothing left to expire


def test_wallet_read_expires_overdue_promo(env):
    env.configure_default(bonus_coins=30)
    user = env.user()
    env.attribute(user)
    rb.process_registration_bonus(env.db, user.id)
    grant, = env.grants(user.id)
    grant.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    env.db.flush()
    env.as_user(user)

    balance = env.client.get("/api/v1/wallet").json()["data"]
    bonuses = env.client.get("/api/v1/wallet/bonus-history").json()["data"]["items"]

    assert (balance["balance_coins"], balance["promo_balance_coins"]) == (0, 0)
    assert bonuses[0]["grant_status"] == "EXPIRED" and bonuses[0]["coins_expired"] == 30


def test_promo_balance_cannot_change_without_ledger(env):
    user = env.user()
    wallet = get_or_create_wallet(env.db, user.id)
    env.db.flush()
    wallet.promo_balance_coins = 0
    env.db.flush()  # unchanged values are fine
    with pytest.raises(Exception):
        with env.db.begin_nested():
            env.db.execute(
                Wallet.__table__.update().where(Wallet.id == wallet.id)
                .values(balance_coins=10, promo_balance_coins=10)
            )


# 11. A failed bonus transaction rolls back and can be retried.
def test_failed_bonus_rolls_back_and_retries(env, monkeypatch):
    env.configure_default(bonus_coins=40)
    user = env.user()
    env.attribute(user)
    env.db.commit()  # registration commits the account and attribution first
    real = rb.record_locked_wallet_change

    def fail_after_ledger(*args, **kwargs):
        real(*args, **kwargs)
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(rb, "record_locked_wallet_change", fail_after_ledger)
    assert rb.process_registration_bonus(env.db, user.id) is None
    assert env.attribution(user.id).bonus_status == "pending"
    assert env.grants(user.id) == []
    wallet = env.wallet(user.id)
    assert wallet is None or wallet.balance_coins == 0
    assert env.db.scalar(select(func.count()).select_from(WalletTransaction).where(
        WalletTransaction.user_id == user.id)) == 0
    assert env.default.recipients_count == 0

    monkeypatch.setattr(rb, "record_locked_wallet_change", real)
    later = datetime.now(timezone.utc) + timedelta(minutes=2)
    assert user.id in rb.pending_bonus_user_ids(env.db, later)
    assert rb.process_registration_bonus(env.db, user.id).coins == 40
    assert user.id not in rb.pending_bonus_user_ids(env.db, later)


def test_failed_registration_never_creates_bonus(env, monkeypatch):
    env.configure_default()
    monkeypatch.setattr(auth, "register_refresh_token", lambda db, user_id: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(auth, "verify_google_token", lambda token: {
        "google_id": "failing-registration", "email": "failing@example.test", "name": None, "profile_picture": None})

    response = env.client.post(GOOGLE, json={"id_token": "token"})

    assert response.status_code == 500
    assert env.db.scalar(select(User).where(User.google_id == "failing-registration")) is None
    assert env.default.recipients_count == 0


# 12. Admin configuration and analytics.
def test_admin_bonus_config_edits_default_and_retires_campaign_bonuses(env):
    admin = env.as_admin()
    code = f"TEA{uuid4().hex[:6].upper()}"

    # Campaign bonuses are created with their marketing campaign now.
    created = env.client.post(CONFIG, json={
        "campaign_code": code.lower(), "name": "Tea Glass", "bonus_coins": 100, "validity_days": 30,
        "description": "Welcome to EmoTalker", "notification_message": "Congratulations! You received {coins} free coins.",
    })
    assert created.status_code == 409, created.text
    assert env.db.scalar(select(BonusCampaign).where(BonusCampaign.campaign_code == code)) is None

    patched = env.client.patch(f"{CONFIG}/{env.default.id}", json={"enabled": True, "bonus_coins": 150, "max_recipients": None})
    assert patched.status_code == 200, patched.text
    assert (patched.json()["status"], patched.json()["bonus_coins"], patched.json()["max_recipients"]) == ("ACTIVE", 150, None)
    assert env.client.patch(f"{CONFIG}/{env.default.id}", json={"enabled": None}).status_code == 422
    assert env.client.patch(f"{CONFIG}/{uuid4()}", json={"enabled": True}).status_code == 404

    # A bonus that belongs to a marketing campaign is edited with the campaign.
    linked = env.campaign(code=code)
    marketing = MarketingCampaign(name="Tea Glass", slug=f"tea-{uuid4().hex[:8]}")
    env.db.add(marketing)
    env.db.flush()
    linked.marketing_campaign_id = marketing.id
    env.db.flush()
    assert env.client.patch(f"{CONFIG}/{linked.id}", json={"bonus_coins": 1}).status_code == 409
    env.db.refresh(linked)
    assert linked.bonus_coins == 100

    listed = env.client.get(CONFIG).json()["items"]
    assert listed[0]["is_default"] is True and code in {item["campaign_code"] for item in listed}
    actions = env.db.scalars(select(AdminAuditLog.action).where(AdminAuditLog.admin_id == admin.id)).all()
    assert actions == ["marketing.bonus_config.update"]


def test_admin_marketing_requires_permission(env):
    env.as_admin(role="support")
    assert env.client.get(CONFIG).status_code == 403
    assert env.client.get(ANALYTICS).status_code == 403
    env.as_admin(role="finance")
    assert env.client.get(CONFIG).status_code == 200
    assert env.client.post(CONFIG, json={}).status_code in (403, 422)


def test_admin_analytics_reflect_real_distributions(env):
    env.as_admin()
    before = env.client.get(ANALYTICS).json()
    env.configure_default(bonus_coins=50)
    campaign = env.campaign(bonus_coins=100, max_recipients=10)
    package = CoinPackage(name="Test pack", description="Test", coin_amount=100, price=Decimal("99.00"), currency="INR")
    env.db.add(package)
    env.db.flush()

    users = []
    for code in (campaign.campaign_code, campaign.campaign_code, None):
        user = env.user()
        env.attribute(user, code)
        rb.process_registration_bonus(env.db, user.id)
        users.append(user)
    later = datetime.now(timezone.utc) + timedelta(minutes=1)
    for user, paid_at in ((users[0], later), (users[0], later), (users[2], later - timedelta(days=1))):
        env.db.add(CoinPurchase(
            user_id=user.id, package_id=package.id, purchase_reference=f"ref-{uuid4().hex}", coin_amount=100,
            bonus_coins=0, offer_bonus_coins=0, total_coins=100, amount=Decimal("99.00"), currency="INR",
            payment_status="paid", paid_at=paid_at,
        ))
    wallet = get_wallet_for_update(env.db, users[1].id)
    record_locked_wallet_change(env.db, wallet, 30, "debit", f"test-debit:{uuid4()}")
    env.db.flush()

    after = env.client.get(ANALYTICS).json()
    delta = {key: after[key] - before[key] for key in (
        "total_bonuses", "total_coins_credited", "recipients", "paying_users", "coins_spent", "coins_outstanding")}
    assert delta == {"total_bonuses": 3, "total_coins_credited": 250, "recipients": 3, "paying_users": 1,
                     "coins_spent": 30, "coins_outstanding": 220}
    assert Decimal(after["revenue_inr"]) - Decimal(before["revenue_inr"]) == Decimal("198.00")
    row = next(r for r in after["by_campaign"] if r["campaign_id"] == str(campaign.id))
    assert (row["recipients"], row["coins_distributed"], row["paying_users"], row["remaining_recipients"]) == (2, 200, 1, 8)
    assert Decimal(row["revenue_inr"]) == Decimal("198.00")
    today = datetime.now(timezone.utc).date().isoformat()
    assert any(point["date"] == today and point["coins"] >= 250 for point in after["daily"])

    single = env.client.get(f"/api/v1/admin/marketing/campaigns/{campaign.id}/bonus-analytics").json()
    assert single["campaign"]["recipients"] == 2 and single["daily"][-1]["coins"] == 200
    assert env.client.get(f"/api/v1/admin/marketing/campaigns/{uuid4()}/bonus-analytics").status_code == 404
    too_long = env.client.get(ANALYTICS, params={"date_from": "2020-01-01T00:00:00Z", "date_to": "2026-01-01T00:00:00Z"})
    assert too_long.status_code == 422


# ---------------------------------------------------------------------------
# 8. Concurrency (real commits)
# ---------------------------------------------------------------------------

def _committed_setup(engine, *, users: int, max_recipients=None):
    code = f"C{uuid4().hex[:12].upper()}"
    with Session(engine) as db:
        db.add(BonusCampaign(
            bonus_type="registration", campaign_code=code, name="Concurrency", enabled=True,
            bonus_coins=100, validity_days=30, max_recipients=max_recipients,
            description="Welcome", notification_message="{coins} coins",
        ))
        ids = []
        for _ in range(users):
            user = User(email=f"bonus-race-{uuid4().hex}@example.test", google_id=f"g-race-{uuid4().hex}", is_active=True)
            db.add(user)
            db.flush()
            rb.record_signup_attribution(db, user, campaign_code=code, app_version=None,
                                         registered_at=datetime.now(timezone.utc))
            ids.append(user.id)
        db.commit()
    return code, ids


def _race(engine, user_ids):
    barrier = threading.Barrier(len(user_ids))
    results = [None] * len(user_ids)

    def worker(index, user_id):
        with Session(engine) as db:
            barrier.wait()
            results[index] = rb.process_registration_bonus(db, user_id)

    threads = [threading.Thread(target=worker, args=(i, uid)) for i, uid in enumerate(user_ids)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_concurrent_processing_for_one_user_credits_once(pg_engine):
    code, (user_id,) = _committed_setup(pg_engine, users=1)

    results = _race(pg_engine, [user_id] * 4)

    assert sum(result is not None for result in results) == 1
    with Session(pg_engine) as db:
        assert db.scalar(select(func.count()).select_from(BonusGrant).where(BonusGrant.user_id == user_id)) == 1
        wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
        assert (wallet.balance_coins, wallet.promo_balance_coins) == (100, 100)
        campaign = db.scalar(select(BonusCampaign).where(BonusCampaign.campaign_code == code))
        assert campaign.recipients_count == 1


def test_concurrent_registrations_respect_recipient_limit(pg_engine):
    code, user_ids = _committed_setup(pg_engine, users=4, max_recipients=2)

    _race(pg_engine, user_ids)

    with Session(pg_engine) as db:
        campaign = db.scalar(select(BonusCampaign).where(BonusCampaign.campaign_code == code))
        grants = db.scalar(select(func.count()).select_from(BonusGrant).where(BonusGrant.campaign_id == campaign.id))
        assert (campaign.recipients_count, campaign.coins_distributed, grants) == (2, 200, 2)
