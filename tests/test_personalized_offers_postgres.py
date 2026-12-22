"""Personalized offers against a migrated disposable PostgreSQL database.

Needs CALLS_TEST_DATABASE_URL (a database ending in _test) migrated to head;
skips otherwise. Every test runs inside a rolled-back transaction, and the
worker's SessionLocal is bound to the same connection.
"""
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core import security
from app.core.config import settings as app_settings
from app.core.database import get_db
from app.main import app
from app.models import Call, Host, User, Wallet
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_user import AdminUser
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import (
    OfferRuleConfig,
    OfferSettings,
    PersonalizedOfferEvent,
    PromotionalOffer,
    UserPersonalizedOffer,
)
from app.models.wallet_transaction import WalletTransaction
from app.services import razorpay_service
from tests.payment_fakes import mock_checkout, payment_for
from app.services.offer_behavior_service import build_user_profile
from app.services.personalized_offer_service import DEFAULT_RULES, PersonalizedOfferService
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change
from app.workers import offer_worker

SECRET = "rzp_test_secret"
NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable PostgreSQL database ending in _test")
    if "user_personalized_offers" not in inspect(engine).get_table_names():
        engine.dispose()
        pytest.fail("Test database must be migrated through 20261216_0001")
    yield engine
    engine.dispose()


@pytest.fixture
def razorpay(monkeypatch):
    monkeypatch.setattr(app_settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(app_settings, "RAZORPAY_KEY_SECRET", SECRET)
    monkeypatch.setattr(app_settings, "RAZORPAY_WEBHOOK_SECRET", "whsec_test")
    orders = []
    payments = mock_checkout(monkeypatch)

    def create_order(*, amount, currency, receipt, notes=None):
        orders.append({"amount": amount, "notes": notes})
        suffix = uuid4().hex[:14]
        order_id, payment_id = f"order_{suffix}", f"pay_{suffix}"
        paise = razorpay_service.to_minor_units(amount)
        payments[payment_id] = payment_for(order_id, payment_id, paise, currency)
        return razorpay_service.RazorpayOrder(order_id, paise, currency)

    monkeypatch.setattr(razorpay_service, "create_order", create_order)
    return orders


class World:
    def __init__(self, db, client):
        self.db, self.client = db, client
        self.packages = [
            self.package("Starter", 100, 0, "49.00"),
            self.package("Value", 250, 25, "99.00"),
            self.package("Mega", 600, 100, "199.00"),
        ]
        host_user = User(email=f"host-{uuid4().hex}@example.com")
        db.add(host_user)
        db.flush()
        self.host = Host(user_id=host_user.id, display_name="Host", is_active=True, audio_enabled=True,
                         video_enabled=True)
        db.add(self.host)
        db.flush()

    def package(self, name, coins, bonus, price):
        package = CoinPackage(name=name, description=name, coin_amount=coins, bonus_coins=bonus,
                              price=Decimal(price), currency="INR", is_active=True)
        self.db.add(package)
        self.db.flush()
        return package

    def user(self, balance=0):
        user = User(email=f"offers-{uuid4().hex}@example.com", is_active=True)
        self.db.add(user)
        self.db.flush()
        wallet = get_or_create_wallet(self.db, user.id)
        if balance:
            record_locked_wallet_change(self.db, wallet, balance, "credit", f"seed-{uuid4().hex}")
        return user

    def headers(self, user):
        return {"Authorization": f"Bearer {security.create_access_token(user.id)}"}

    def paid_purchase(self, user, package, days_ago=1):
        purchase = CoinPurchase(
            user_id=user.id, package_id=package.id, purchase_reference=f"TB-{uuid4().hex}",
            coin_amount=package.coin_amount, bonus_coins=package.bonus_coins,
            total_coins=package.coin_amount + package.bonus_coins, amount=package.price, currency="INR",
            payment_status="paid", payment_provider="razorpay", provider_order_id=f"order_{uuid4().hex[:14]}",
            paid_at=NOW - timedelta(days=days_ago),
        )
        self.db.add(purchase)
        self.db.flush()
        return purchase

    def spend(self, user, coins, days_ago=0.5):
        # The ledger is immutable, so the historical timestamp is set on insert.
        wallet = self.db.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update())
        before = wallet.balance_coins
        self.db.add(WalletTransaction(
            wallet_id=wallet.id, user_id=user.id, transaction_type="debit", amount_coins=coins,
            balance_before=before, balance_after=before - coins, idempotency_key=f"spend-{uuid4().hex}",
            created_at=NOW - timedelta(days=days_ago),
        ))
        self.db.flush()  # the balance trigger needs the ledger row first
        wallet.balance_coins = before - coins
        self.db.flush()

    def call(self, user, call_type="audio", seconds=120, coins=20, days_ago=1):
        connected = NOW - timedelta(days=days_ago)
        call = Call(
            caller_id=user.id, host_id=self.host.id, room_name=f"offer-{uuid4().hex}", call_type=call_type,
            status="ended", coins_per_minute=10, coins_charged=coins, host_earnings_coins=coins,
            platform_revenue_coins=0, duration_seconds=seconds, started_at=connected, connected_at=connected,
            ended_at=connected + timedelta(seconds=seconds),
        )
        self.db.add(call)
        self.db.flush()
        return call

    def low_balance_user(self):
        """Bought before, spends ~50 coins/day, has almost nothing left."""
        user = self.user(balance=150)
        self.paid_purchase(user, self.packages[0], days_ago=10)
        self.call(user, days_ago=2)
        self.spend(user, 140, days_ago=2.5)  # 140 coins over ~3 days
        return user

    def generate(self, user, now=None):
        return PersonalizedOfferService(self.db, now).generate_for_user(user)

    def admin(self, role="super_admin"):
        admin = AdminUser(email=f"admin-{uuid4().hex}@example.com", hashed_password="x", name="Admin",
                          role=role, is_active=True)
        self.db.add(admin)
        self.db.flush()
        return {"Authorization": f"Bearer {security.create_admin_access_token(admin.id)}"}


@pytest.fixture
def world(pg_engine, monkeypatch):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        monkeypatch.setattr(offer_worker, "SessionLocal",
                            sessionmaker(bind=connection, join_transaction_mode="create_savepoint"))
        previous = app.dependency_overrides.copy()
        try:
            # Isolate from seeded data inside this rolled-back transaction.
            db.execute(update(CoinPackage).values(is_active=False))
            db.execute(update(OfferSettings).values(
                is_enabled=True, max_offers_per_user_per_day=2, max_active_offers_per_user=1,
                max_conversions_per_user_per_30_days=4, max_bonus_coins=2000, max_discount_percentage=30,
                min_final_price=Decimal("1.00"), min_calls_for_eligibility=1, generation_interval_minutes=60,
                last_generation_started_at=None,
            ))
            for key, defaults in DEFAULT_RULES.items():
                db.execute(update(OfferRuleConfig).where(OfferRuleConfig.rule_key == key).values(
                    is_enabled=True, discount_percentage=0, eligible_package_ids=None, title_template=None,
                    description_template=None, **{**defaults, "thresholds": defaults["thresholds"]},
                ))
            app.dependency_overrides[get_db] = lambda: db
            yield World(db, TestClient(app))
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous)
            db.close()
            outer.rollback()


def sign(order_id, payment_id):
    return hmac.new(SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


def verify(w, user, purchase):
    payment_id = purchase["razorpay_order_id"].replace("order_", "pay_", 1)
    return w.client.post("/api/v1/wallet/purchase/verify", headers=w.headers(user), json={
        "purchase_id": purchase["purchase_id"], "razorpay_order_id": purchase["razorpay_order_id"],
        "razorpay_payment_id": payment_id,
        "razorpay_signature": sign(purchase["razorpay_order_id"], payment_id),
    })


def balance(w, user):
    w.db.expire_all()
    return w.db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id))


# --- analysis ------------------------------------------------------------------------


def test_profile_uses_real_wallet_purchase_and_call_data(world):
    w = world
    user = w.user(balance=500)
    w.paid_purchase(user, w.packages[0], days_ago=40)
    w.paid_purchase(user, w.packages[1], days_ago=5)
    w.paid_purchase(user, w.packages[1], days_ago=2)
    w.call(user, "audio", 60, 10, days_ago=1)
    w.call(user, "video", 180, 30, days_ago=10)
    w.spend(user, 90, days_ago=1)
    profile = build_user_profile(w.db, user.id, NOW)
    assert profile.paid_purchase_count == 3
    assert profile.purchases_last_7_days == 2 and profile.purchases_last_30_days == 2
    assert profile.purchases_last_90_days == 3
    assert profile.total_amount_spent == Decimal("247.00")
    assert profile.most_frequent_package_id == w.packages[1].id
    assert profile.last_purchase_package_id == w.packages[1].id and profile.last_purchase_total_coins == 275
    assert profile.total_audio_calls == 1 and profile.total_video_calls == 1
    assert profile.total_call_seconds == 240 and profile.average_call_seconds == 120
    assert profile.coins_consumed_by_calls == 40
    assert profile.coins_spent_since_last_purchase == 90
    assert profile.calls_last_7_days == 1 and profile.calls_last_30_days == 2
    assert round(profile.days_since_last_call) == 1 and round(profile.days_since_last_purchase) == 2
    assert profile.balance_coins == 410


# --- generation ----------------------------------------------------------------------


def test_generates_one_snapshotted_offer_and_respects_caps(world):
    w = world
    user = w.low_balance_user()
    result = w.generate(user)
    offer = result.offer
    assert offer is not None and offer.target_rule == "low_balance"
    assert offer.status == "active" and offer.expires_at - offer.generated_at == timedelta(minutes=60)
    package = w.db.get(CoinPackage, offer.package_id)
    assert offer.coin_amount == package.coin_amount and offer.original_price == package.price
    assert offer.bonus_coins == package.coin_amount * 20 // 100
    assert offer.total_coins == package.coin_amount + package.bonus_coins + offer.bonus_coins
    assert offer.offer_metadata["reason"]["balance_coins"] == 10
    campaign = w.db.get(PromotionalOffer, offer.promotional_offer_id)
    assert (campaign.target_rule, campaign.package_id) == ("low_balance", package.id)
    events = w.db.scalars(select(PersonalizedOfferEvent.event_type).where(
        PersonalizedOfferEvent.user_offer_id == offer.id)).all()
    assert events == ["generated"]

    # One open offer at a time; regenerating does nothing.
    assert w.generate(user).skipped_reason == "active_offer_limit"
    # After dismissal, the rule's cooldown still blocks a new low-balance offer.
    PersonalizedOfferService(w.db).dismiss(user.id, offer.id)
    assert w.generate(user).offer is None


def test_daily_cap_and_open_campaign_uniqueness(world):
    w = world
    user = w.low_balance_user()
    w.db.execute(update(OfferRuleConfig).values(cooldown_hours=0))
    w.db.execute(update(OfferSettings).values(max_offers_per_user_per_day=1))
    first = w.generate(user).offer
    PersonalizedOfferService(w.db).dismiss(user.id, first.id)
    assert w.generate(user).skipped_reason == "daily_limit"

    duplicate = UserPersonalizedOffer(**{
        column: getattr(first, column) for column in (
            "user_id", "promotional_offer_id", "package_id", "target_rule", "offer_title", "offer_description",
            "package_name", "coin_amount", "package_bonus_coins", "bonus_coins", "total_coins", "original_price",
            "currency", "generated_at", "expires_at", "offer_metadata",
        )
    }, status="active")
    other = UserPersonalizedOffer(**{**{c: getattr(duplicate, c) for c in ("user_id", "promotional_offer_id",
        "package_id", "target_rule", "offer_title", "offer_description", "package_name", "coin_amount",
        "package_bonus_coins", "bonus_coins", "total_coins", "original_price", "currency", "generated_at",
        "expires_at", "offer_metadata")}}, status="viewed")
    w.db.add(duplicate)
    w.db.flush()
    with pytest.raises(IntegrityError):
        with w.db.begin_nested():
            w.db.add(other)
            w.db.flush()


def test_first_purchase_offer_for_callers_without_purchases(world):
    w = world
    user = w.user()
    w.call(user)
    offer = w.generate(user).offer
    assert offer.target_rule == "first_purchase" and offer.package_id == w.packages[0].id


def test_suspended_or_disabled_users_get_nothing(world):
    w = world
    user = w.low_balance_user()
    user.suspended_until = NOW + timedelta(days=1)
    assert w.generate(user).skipped_reason == "account_unavailable"
    user.suspended_until = None
    w.db.execute(update(OfferSettings).values(is_enabled=False))
    w.db.expire_all()
    assert w.generate(user).skipped_reason == "disabled"


# --- user API ------------------------------------------------------------------------


def test_list_detail_and_tracking(world):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    response = w.client.get("/api/v1/wallet/offers", headers={**w.headers(user), "Accept-Language": "hi"})
    assert response.status_code == 200, response.text
    [item] = response.json()["data"]
    assert item["id"] == str(offer.id) and item["status"] == "active"
    assert item["title"] == "कॉइन कम हो रहे हैं?"
    assert 0 < item["seconds_remaining"] <= 3600 and item["final_price"] == float(offer.original_price)
    assert item["bonus_percentage"] == 20.0 and item["total_coins"] == offer.total_coins

    viewed = w.client.post(f"/api/v1/wallet/offers/{offer.id}/view", headers=w.headers(user)).json()["data"]
    assert viewed["status"] == "viewed" and viewed["viewed_at"]
    again = w.client.post(f"/api/v1/wallet/offers/{offer.id}/view", headers=w.headers(user)).json()["data"]
    assert again["viewed_at"] == viewed["viewed_at"]
    clicked = w.client.post(f"/api/v1/wallet/offers/{offer.id}/click", headers=w.headers(user)).json()["data"]
    assert clicked["status"] == "clicked"
    detail = w.client.get(f"/api/v1/wallet/offers/{offer.id}", headers=w.headers(user))
    assert detail.json()["data"]["status"] == "clicked"
    events = w.db.scalars(select(PersonalizedOfferEvent.event_type).where(
        PersonalizedOfferEvent.user_offer_id == offer.id).order_by(PersonalizedOfferEvent.created_at)).all()
    assert events == ["generated", "viewed", "clicked"]


def test_other_users_cannot_see_or_use_an_offer(world, razorpay):
    w = world
    owner = w.low_balance_user()
    stranger = w.user()
    offer = w.generate(owner).offer
    for method, path in [
        ("get", ""), ("post", "/view"), ("post", "/click"), ("post", "/dismiss"), ("post", "/purchase"),
    ]:
        response = getattr(w.client, method)(f"/api/v1/wallet/offers/{offer.id}{path}", headers=w.headers(stranger))
        assert response.status_code == 404, (path, response.text)
    assert w.client.get("/api/v1/wallet/offers", headers=w.headers(stranger)).json()["data"] == []
    assert razorpay == []
    assert w.client.get("/api/v1/wallet/offers").status_code == 401


def test_expired_offers_are_never_active_and_cannot_be_bought(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    offer.expires_at = NOW - timedelta(seconds=1)
    offer.generated_at = NOW - timedelta(hours=1)
    w.db.flush()
    assert w.client.get("/api/v1/wallet/offers", headers=w.headers(user)).json()["data"] == []
    w.db.expire_all()
    assert w.db.get(UserPersonalizedOffer, offer.id).status == "expired"
    response = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user))
    assert response.status_code == 410
    assert response.json()["detail"] == "This offer has expired"
    history = w.client.get("/api/v1/wallet/offers/history", headers=w.headers(user)).json()["data"]
    assert history["total"] == 1 and history["items"][0]["status"] == "expired"
    assert razorpay == []


def test_dismissed_offer_cannot_be_used(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    assert w.client.post(f"/api/v1/wallet/offers/{offer.id}/dismiss", headers=w.headers(user)).status_code == 200
    assert w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).status_code == 409
    assert w.client.get("/api/v1/wallet/offers", headers=w.headers(user)).json()["data"] == []
    history = w.client.get("/api/v1/wallet/offers/history?status=dismissed", headers=w.headers(user)).json()
    assert history["data"]["total"] == 1


# --- purchase and settlement -----------------------------------------------------------


def test_offer_purchase_credits_package_and_bonus_exactly_once(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    before = balance(w, user)

    response = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user),
                             json={"bonus_coins": 999999, "amount": 1})  # ignored
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["offer"]["offer_bonus_coins"] == offer.bonus_coins
    assert data["offer"]["total_coins"] == offer.total_coins
    assert data["amount"] == razorpay_service.to_minor_units(offer.original_price)
    assert razorpay[0]["notes"]["personalized_offer_id"] == str(offer.id)

    # A second tap reuses the same pending order.
    again = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).json()["data"]
    assert again["purchase_id"] == data["purchase_id"] and again["razorpay_order_id"] == data["razorpay_order_id"]
    assert len(razorpay) == 1

    verified = verify(w, user, data)
    assert verified.status_code == 200, verified.text
    body = verified.json()["data"]
    assert body["coins_credited"] == offer.total_coins and body["offer_bonus_coins"] == offer.bonus_coins
    assert body["personalized_offer_id"] == str(offer.id)
    assert balance(w, user) == before + offer.total_coins

    ledger = w.db.scalars(select(WalletTransaction).where(
        WalletTransaction.user_id == user.id,
        WalletTransaction.idempotency_key.like(f"coin-purchase%{data['purchase_id']}"),
    ).order_by(WalletTransaction.transaction_type)).all()
    assert [(row.transaction_type, row.amount_coins) for row in ledger] == [
        ("credit", offer.bonus_coins), ("purchase", offer.total_coins - offer.bonus_coins),
    ]

    # Retries, the webhook and new purchase attempts credit nothing more.
    assert verify(w, user, data).status_code == 200
    w.db.refresh(w.db.get(UserPersonalizedOffer, offer.id))
    assert balance(w, user) == before + offer.total_coins
    stored = w.db.get(UserPersonalizedOffer, offer.id)
    assert stored.status == "converted" and str(stored.purchase_id) == data["purchase_id"]
    assert w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).status_code == 409


def test_discounted_offer_charges_the_snapshot_price(world, razorpay):
    w = world
    w.db.execute(update(OfferRuleConfig).where(OfferRuleConfig.rule_key == "low_balance").values(
        discount_percentage=20, bonus_percentage=0))
    user = w.low_balance_user()
    offer = w.generate(user).offer
    assert offer.discounted_price == (offer.original_price * Decimal("0.8")).quantize(Decimal("0.01"))

    # Changing the package afterwards doesn't change the offer.
    package = w.db.get(CoinPackage, offer.package_id)
    package.price = Decimal("999.00")
    package.bonus_coins = 0
    w.db.flush()
    data = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).json()["data"]
    assert data["offer"]["final_price"] == float(offer.discounted_price)
    assert data["amount"] == razorpay_service.to_minor_units(offer.discounted_price)
    purchase = w.db.get(CoinPurchase, data["purchase_id"])
    assert purchase.amount == offer.discounted_price and purchase.original_amount == offer.original_price
    assert purchase.total_coins == offer.total_coins
    assert verify(w, user, data).status_code == 200


def test_initiate_endpoint_accepts_offer_id_but_validates_package(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    other_package = next(p for p in w.packages if p.id != offer.package_id)
    wrong = w.client.post("/api/v1/wallet/purchase/initiate", headers=w.headers(user),
                          json={"package_id": str(other_package.id), "offer_id": str(offer.id)})
    assert wrong.status_code == 409
    ok = w.client.post("/api/v1/wallet/purchase/initiate", headers=w.headers(user),
                       json={"package_id": str(offer.package_id), "offer_id": str(offer.id)})
    assert ok.status_code == 201 and ok.json()["data"]["offer"]["offer_id"] == str(offer.id)


def test_purchase_without_offer_is_unchanged(world, razorpay):
    w = world
    user = w.user()
    package = w.packages[1]
    data = w.client.post("/api/v1/wallet/purchase/initiate", headers=w.headers(user),
                         json={"package_id": str(package.id)}).json()["data"]
    assert data["offer"] is None and data["amount"] == 9900
    body = verify(w, user, data).json()["data"]
    assert body["coins_credited"] == 275 and body["offer_bonus_coins"] == 0
    assert body["personalized_offer_id"] is None
    rows = w.db.scalars(select(WalletTransaction.transaction_type).where(
        WalletTransaction.idempotency_key.like(f"%{data['purchase_id']}"))).all()
    assert rows == ["purchase"]


def test_paid_order_is_honored_after_the_offer_expires(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    data = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).json()["data"]
    stored = w.db.get(UserPersonalizedOffer, offer.id)
    stored.expires_at = NOW - timedelta(seconds=1)
    stored.generated_at = NOW - timedelta(hours=1)
    PersonalizedOfferService(w.db).expire_due()
    # Persist expiry before verification releases its read transaction.
    w.db.commit()
    assert stored.status == "expired"
    assert verify(w, user, data).status_code == 200
    w.db.expire_all()
    assert w.db.get(UserPersonalizedOffer, offer.id).status == "converted"


def test_paid_purchase_unique_per_offer(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    data = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).json()["data"]
    verify(w, user, data)
    clone = CoinPurchase(
        user_id=user.id, package_id=offer.package_id, purchase_reference=f"TB-{uuid4().hex}",
        coin_amount=offer.coin_amount, bonus_coins=offer.package_bonus_coins, offer_bonus_coins=offer.bonus_coins,
        total_coins=offer.total_coins, amount=offer.original_price, original_amount=offer.original_price,
        currency="INR", payment_status="paid", personalized_offer_id=offer.id, paid_at=NOW,
    )
    with pytest.raises(IntegrityError):
        with w.db.begin_nested():
            w.db.add(clone)
            w.db.flush()


# --- worker --------------------------------------------------------------------------


def test_worker_expires_and_generates_in_batches_once_per_interval(world):
    w = world
    users = [w.low_balance_user() for _ in range(3)]
    stats = offer_worker.run_generation_pass(batch_size=2)
    assert stats["claimed"] and stats["generated"] >= 3 and stats["errors"] == 0
    for user in users:
        assert len(PersonalizedOfferService(w.db).active_offers(user.id)) == 1
    # Within the interval no other pass runs.
    assert offer_worker.run_generation_pass() == {"claimed": False}

    offer = PersonalizedOfferService(w.db).active_offers(users[0].id)[0]
    offer.expires_at = NOW - timedelta(seconds=1)
    offer.generated_at = NOW - timedelta(hours=1)
    w.db.flush()
    assert offer_worker.expire_offers() >= 1
    w.db.expire_all()
    assert w.db.get(UserPersonalizedOffer, offer.id).status == "expired"


# --- admin ---------------------------------------------------------------------------


def test_admin_analytics_after_a_conversion(world, razorpay):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    w.client.post(f"/api/v1/wallet/offers/{offer.id}/view", headers=w.headers(user))
    data = w.client.post(f"/api/v1/wallet/offers/{offer.id}/purchase", headers=w.headers(user)).json()["data"]
    verify(w, user, data)
    other = w.low_balance_user()
    w.generate(other)

    headers = w.admin("finance")
    analytics = w.client.get("/api/v1/admin/offers/analytics", headers=headers)
    assert analytics.status_code == 200, analytics.text
    body = analytics.json()
    assert body["total_generated"] >= 2 and body["converted"] >= 1 and body["active"] >= 1
    assert body["promotional_coins_distributed"] >= offer.bonus_coins
    assert body["revenue"] >= float(offer.original_price)
    low = next(rule for rule in body["rules"] if rule["rule_key"] == "low_balance")
    assert low["converted"] >= 1 and 0 < low["conversion_rate"] <= 1
    assert body["rules"][0]["converted"] >= body["rules"][-1]["converted"]


def test_admin_configuration_is_validated_permissioned_and_audited(world):
    w = world
    finance, root = w.admin("finance"), w.admin()
    assert w.client.patch("/api/v1/admin/offers/settings", headers=finance,
                          json={"max_bonus_coins": 10}).status_code == 403
    response = w.client.patch("/api/v1/admin/offers/settings", headers=root, json={"max_bonus_coins": 10})
    assert response.status_code == 200 and response.json()["max_bonus_coins"] == 10
    assert w.db.scalar(select(AdminAuditLog).where(AdminAuditLog.action == "offers.settings.update")) is not None

    bad = w.client.patch("/api/v1/admin/offers/rules/win_back", headers=root,
                         json={"thresholds": {"min_inactive_days": 9, "max_inactive_days": 2}})
    assert bad.status_code == 422
    unsafe = w.client.patch("/api/v1/admin/offers/rules/win_back", headers=root,
                            json={"title_template": "{bonus_coins.__class__}"})
    assert unsafe.status_code == 422
    ok = w.client.patch("/api/v1/admin/offers/rules/win_back", headers=root, json={
        "bonus_percentage": 30, "validity_minutes": 360, "thresholds": {"max_inactive_days": 10},
        "eligible_package_ids": [str(w.packages[1].id)],
    })
    assert ok.status_code == 200, ok.text
    rule = ok.json()
    assert rule["bonus_percentage"] == 30 and rule["thresholds"]["max_inactive_days"] == 10
    assert rule["thresholds"]["min_inactive_days"] == 3
    assert rule["eligible_package_ids"] == [str(w.packages[1].id)]
    assert w.client.get("/api/v1/admin/offers/rules", headers=finance).status_code == 200


def test_disabling_a_campaign_cancels_its_open_offers(world):
    w = world
    user = w.low_balance_user()
    offer = w.generate(user).offer
    root = w.admin()
    response = w.client.patch(f"/api/v1/admin/offers/campaigns/{offer.promotional_offer_id}", headers=root,
                              json={"is_active": False})
    assert response.status_code == 200 and response.json()["is_active"] is False
    w.db.expire_all()
    assert w.db.get(UserPersonalizedOffer, offer.id).status == "cancelled"
    events = w.client.get(f"/api/v1/admin/offers/user-offers/{offer.id}/events", headers=root).json()
    assert [e["event_type"] for e in events] == ["generated", "cancelled"]
    assert events[1]["actor"].startswith("admin:")


def test_admin_preview_and_manual_generation(world):
    w = world
    user = w.low_balance_user()
    root = w.admin()
    preview = w.client.get(f"/api/v1/admin/offers/users/{user.id}/preview", headers=root).json()
    assert preview["profile"]["paid_purchase_count"] == 1
    assert "low_balance" in [m["rule_key"] for m in preview["matching_rules"]]
    assert w.db.scalar(select(UserPersonalizedOffer).where(UserPersonalizedOffer.user_id == user.id)) is None
    generated = w.client.post(f"/api/v1/admin/offers/users/{user.id}/generate", headers=root).json()
    assert generated["generated"] is True and generated["offer"]["target_rule"] == "low_balance"
    again = w.client.post(f"/api/v1/admin/offers/users/{user.id}/generate", headers=root).json()
    assert again["generated"] is False and again["skipped_reason"] == "active_offer_limit"


@pytest.mark.parametrize("deleted", [False, True])
def test_deletion_blocks_offers_and_recovery_restores_access(world, razorpay, deleted):
    from app.core.recovery_security import create_recovery_token
    from app.services.personalized_offer_service import eligible_user_ids

    w = world
    root = w.admin()
    user = w.low_balance_user()
    user.languages = ["ml", "hi"]
    user.preferred_language = "ta"
    offer = w.generate(user).offer
    detail = f"/api/v1/wallet/offers/{offer.id}"
    admin = f"/api/v1/admin/offers/users/{user.id}"
    requested = datetime.now(timezone.utc) - timedelta(minutes=2)
    if deleted:
        user.is_active = False
        user.deleted_at = requested
    else:
        user.is_deletion_requested = True
        user.deletion_requested_at = requested
        user.scheduled_deletion_at = requested + timedelta(days=30)
        user.deletion_reason = "privacy_concern"
    user.tokens_invalidated_at = requested
    w.db.commit()

    assert user.id not in eligible_user_ids(w.db, None, 1000, NOW)
    assert offer_worker.run_generation_pass(batch_size=2)["errors"] == 0
    assert w.client.get(admin + "/preview", headers=root).status_code == 404
    result = w.client.post(admin + "/generate", headers=root).json()
    assert not result["generated"] and result["skipped_reason"] == "account_unavailable"
    headers = w.headers(user)
    assert w.client.get(detail, headers=headers).status_code in (401, 403)
    assert w.client.post(detail + "/purchase", headers=headers).status_code in (401, 403)
    assert razorpay == []
    if deleted:
        return

    token = create_recovery_token(user.id, requested)
    response = w.client.post("/api/v1/account/cancel-deletion", json={"recovery_token": token})
    assert response.status_code == 200
    w.db.refresh(user)
    assert user.languages == ["ml", "hi"] and user.preferred_language == "ta"
    assert user.id in eligible_user_ids(w.db, None, 1000, NOW)
    assert w.client.get(admin + "/preview", headers=root).status_code == 200
    assert w.generate(user).skipped_reason == "active_offer_limit"
    assert w.client.get(detail, headers=w.headers(user)).status_code == 200
