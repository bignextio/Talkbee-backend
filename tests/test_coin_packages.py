"""Coin package API checks against a migrated disposable PostgreSQL database.

Uses the existing CALLS_TEST_DATABASE_URL convention and rolls back each test.
Authentication is exercised with real JWTs; only the DB dependency is replaced.
"""
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.orm import Session

from app.core import security
from app.core.database import get_db
from app.main import app
from app.models import User, Wallet
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.wallet_transaction import WalletTransaction
from app.services.wallet_service import record_locked_wallet_change


@pytest.fixture(autouse=True)
def fake_razorpay(monkeypatch):
    """Initiation now creates a Razorpay order; never call the real API."""
    from app.core.config import settings
    from app.services import razorpay_service

    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "rzp_test_secret")
    monkeypatch.setattr(
        razorpay_service, "create_order",
        lambda *, amount, currency, receipt, notes=None: razorpay_service.RazorpayOrder(
            order_id=f"order_{uuid4().hex[:14]}",
            amount_paise=razorpay_service.to_minor_units(amount),
            currency=currency,
        ),
    )


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        engine.dispose()
        pytest.fail("CALLS_TEST_DATABASE_URL must name a disposable PostgreSQL database ending in _test")
    required = {"coin_packages", "coin_purchases", "wallets", "wallet_transactions"}
    if not required.issubset(inspect(engine).get_table_names()):
        engine.dispose()
        pytest.fail("Test database must be migrated through the coin package revision")
    yield engine
    engine.dispose()


@pytest.fixture
def api(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        previous_overrides = app.dependency_overrides.copy()
        try:
            # Hide seeded packages only inside this test's rolled-back transaction.
            db.execute(update(CoinPackage).values(is_active=False))
            user = User(email=f"package-{uuid4().hex}@example.com")
            other = User(email=f"other-{uuid4().hex}@example.com")
            db.add_all([user, other])
            db.flush()
            packages = [
                CoinPackage(name="Later", description="Later package", coin_amount=100,
                            bonus_coins=5, price=Decimal("49.25"), currency="INR", display_order=20),
                CoinPackage(name="First", description="First package", coin_amount=250,
                            bonus_coins=25, price=Decimal("99.50"), currency="INR", display_order=10, is_popular=True),
                CoinPackage(name="Inactive", description="Hidden", coin_amount=10,
                            bonus_coins=0, price=Decimal("10.00"), is_active=False, display_order=0),
            ]
            db.add_all(packages)
            db.commit()
            app.dependency_overrides[get_db] = lambda: db
            client = TestClient(app)
            headers = {"Authorization": f"Bearer {security.create_access_token(user.id)}"}
            yield client, db, user, other, packages, headers
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(previous_overrides)
            db.close()
            outer.rollback()


def expected_package(package):
    return {
        "id": str(package.id), "name": package.name, "description": package.description,
        "coin_amount": package.coin_amount, "bonus_coins": package.bonus_coins,
        "total_coins": package.coin_amount + package.bonus_coins,
        "price": float(package.price), "currency": package.currency, "is_popular": package.is_popular,
    }


def test_list_active_packages_sorted_with_numeric_price(api):
    client, _, _, _, packages, headers = api
    response = client.get("/api/v1/wallet/packages", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "success": True, "message": "Coin packages retrieved successfully",
        "data": [expected_package(packages[1]), expected_package(packages[0])],
    }
    assert all(type(row["price"]) in (int, float) for row in response.json()["data"])


def test_list_without_active_packages_is_empty(api):
    client, db, _, _, _, headers = api
    db.execute(update(CoinPackage).values(is_active=False))
    db.commit()
    response = client.get("/api/v1/wallet/packages", headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == []


def test_package_details(api):
    client, _, _, _, packages, headers = api
    response = client.get(f"/api/v1/wallet/packages/{packages[0].id}", headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == expected_package(packages[0])


@pytest.mark.parametrize("operation", ["details", "purchase"])
@pytest.mark.parametrize(("identifier", "status"), [("missing", 404), ("inactive", 404), ("malformed", 422)])
def test_invalid_package_ids(api, operation, identifier, status):
    client, db, _, _, packages, headers = api
    package_id = {"missing": str(uuid4()), "inactive": str(packages[2].id), "malformed": "not-a-uuid"}[identifier]
    if operation == "details":
        response = client.get(f"/api/v1/wallet/packages/{package_id}", headers=headers)
    else:
        response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": package_id}, headers=headers)
    assert response.status_code == status
    assert db.scalars(select(CoinPurchase)).all() == []


def test_purchase_persists_pending_snapshot_and_distinct_references(api):
    client, db, user, _, packages, headers = api
    results = [client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(packages[0].id)}, headers=headers) for _ in range(2)]
    assert [result.status_code for result in results] == [201, 201]
    data = [result.json()["data"] for result in results]
    assert data[0]["purchase_reference"] != data[1]["purchase_reference"]
    assert data[0]["purchase_id"] != data[1]["purchase_id"]
    db.expire_all()
    purchases = db.scalars(select(CoinPurchase)).all()
    assert len(purchases) == 2
    for item in data:
        purchase = db.get(CoinPurchase, UUID(item["purchase_id"]))
        assert purchase.user_id == user.id
        assert purchase.package_id == packages[0].id
        assert purchase.purchase_reference == item["purchase_reference"]
        assert purchase.payment_status == item["payment_status"] == "pending"
        assert (purchase.amount, purchase.coin_amount, purchase.bonus_coins, purchase.total_coins, purchase.currency) == (Decimal("49.25"), 100, 5, 105, "INR")
        assert purchase.payment_provider == "razorpay"
        assert purchase.provider_order_id.startswith("order_")
        assert item["package"] == expected_package(packages[0])


def test_purchase_ignores_client_values_and_other_user(api):
    client, db, user, other, packages, headers = api
    response = client.post("/api/v1/wallet/purchase/initiate", headers=headers, json={
        "package_id": str(packages[0].id), "user_id": str(other.id),
        "price": 0.01, "amount": 0.01, "coin_amount": 999999,
        "bonus_coins": 999999, "total_coins": 1999998, "currency": "USD",
        "payment_status": "paid", "purchase_reference": "client-reference",
    })
    assert response.status_code == 201
    assert response.json()["data"]["package"] == expected_package(packages[0])
    db.expire_all()
    purchase = db.get(CoinPurchase, UUID(response.json()["data"]["purchase_id"]))
    assert purchase.user_id == user.id != other.id
    assert (purchase.amount, purchase.coin_amount, purchase.bonus_coins, purchase.total_coins, purchase.currency) == (Decimal("49.25"), 100, 5, 105, "INR")
    assert purchase.payment_status == "pending"
    assert purchase.purchase_reference != "client-reference"


def test_catalog_update_preserves_purchase_snapshot(api):
    client, db, _, _, packages, headers = api
    package = packages[0]
    response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(package.id)}, headers=headers)
    assert response.status_code == 201
    package.price, package.coin_amount, package.bonus_coins = Decimal("79.00"), 200, 50
    db.commit()
    db.expire_all()
    purchase = db.get(CoinPurchase, UUID(response.json()["data"]["purchase_id"]))
    assert (purchase.amount, purchase.coin_amount, purchase.bonus_coins, purchase.total_coins) == (Decimal("49.25"), 100, 5, 105)
    details = client.get(f"/api/v1/wallet/packages/{package.id}", headers=headers).json()["data"]
    assert (details["price"], details["total_coins"]) == (79, 250)


@pytest.mark.parametrize("existing_wallet", [True, False])
def test_purchase_does_not_change_wallet_or_ledger(api, existing_wallet):
    client, db, user, _, packages, headers = api
    if existing_wallet:
        wallet = Wallet(user_id=user.id, balance_coins=0)
        db.add(wallet)
        db.flush()
        record_locked_wallet_change(db, wallet, 125, "credit", uuid4().hex, description="Existing credit")
        db.commit()
    def wallet_state():
        return [tuple(row) for row in db.execute(select(Wallet.__table__).order_by(Wallet.id))]
    def ledger_state():
        return [tuple(row) for row in db.execute(select(WalletTransaction.__table__).order_by(WalletTransaction.id))]
    before_wallet, before_ledger = wallet_state(), ledger_state()
    response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(packages[0].id)}, headers=headers)
    assert response.status_code == 201
    db.expire_all()
    assert wallet_state() == before_wallet
    assert ledger_state() == before_ledger


@pytest.mark.parametrize("operation", ["list", "details", "purchase"])
@pytest.mark.parametrize("credential", ["missing", "invalid", "expired", "unknown_user", "inactive_user", "refresh_token"])
def test_all_package_endpoints_require_valid_access_jwt(api, operation, credential):
    client, db, user, _, packages, _ = api
    token = "invalid-token"
    if credential == "expired":
        payload = jwt.decode(security.create_access_token(user.id), options={"verify_signature": False})
        payload["iat"] = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
        payload["exp"] = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp())
        token = jwt.encode(payload, security.JWT_SECRET_KEY, algorithm=security.JWT_ALGORITHM)
    elif credential == "unknown_user":
        token = security.create_access_token(uuid4())
    elif credential == "inactive_user":
        user.is_active = False
        db.commit()
        token = security.create_access_token(user.id)
    elif credential == "refresh_token":
        token = security.create_refresh_token(user.id)
    headers = {} if credential == "missing" else {"Authorization": f"Bearer {token}"}
    if operation == "purchase":
        response = client.post("/api/v1/wallet/purchase/initiate", json={"package_id": str(packages[0].id)}, headers=headers)
    else:
        path = "/api/v1/wallet/packages" + (f"/{packages[0].id}" if operation == "details" else "")
        response = client.get(path, headers=headers)
    assert response.status_code == (403 if credential == "inactive_user" else 401)
    assert db.scalars(select(CoinPurchase)).all() == []
