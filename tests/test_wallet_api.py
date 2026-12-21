from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.security import create_access_token
from app.main import app
from app.models.wallet import Wallet
from app.services.wallet_service import get_or_create_wallet


class FakeDB:
    def __init__(self, wallet=None, *, error=None):
        self.wallet = wallet
        self.error = error
        self.added = []
        self.commits = 0
        self.rollbacks = 0

    def scalar(self, _query):
        if self.error:
            raise self.error
        return self.wallet

    def add(self, value):
        self.added.append(value)
        self.wallet = value

    def flush(self):
        if not self.wallet.id:
            self.wallet.id = uuid4()

    @contextmanager
    def begin_nested(self):
        yield

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def get(self, _model, _user_id):
        return None


@pytest.fixture
def wallet_client():
    user = SimpleNamespace(id=uuid4(), is_active=True)
    wallet = Wallet(id=uuid4(), user_id=user.id, balance_coins=125)
    db = FakeDB(wallet)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        yield TestClient(app), db, user, wallet
    finally:
        app.dependency_overrides.clear()


def test_wallet_balance_returns_owner_wallet_and_positive_balance(wallet_client):
    client, db, user, wallet = wallet_client
    response = client.get("/api/v1/wallet")
    assert response.status_code == 200
    assert response.json() == {"success": True, "data": {
        "wallet_id": str(wallet.id), "user_id": str(user.id), "balance_coins": 125,
        "promo_balance_coins": 0, "purchased_balance_coins": 125, "promo_expires_at": None,
    }}
    assert db.commits == 1


def test_wallet_balance_returns_zero_balance(wallet_client):
    client, _db, _user, wallet = wallet_client
    wallet.balance_coins = 0
    response = client.get("/api/v1/wallet")
    assert response.status_code == 200
    assert response.json()["data"]["balance_coins"] == 0


def test_wallet_without_record_creates_empty_wallet_once(wallet_client):
    client, db, user, _wallet = wallet_client
    db.wallet = None
    response = client.get("/api/v1/wallet")
    data = response.json()["data"]
    assert response.status_code == 200
    assert data["user_id"] == str(user.id)
    assert data["balance_coins"] == 0
    assert len(db.added) == 1
    assert db.commits == 1
    assert get_or_create_wallet(db, user.id) is db.wallet
    assert len(db.added) == 1


def test_wallet_balance_requires_authentication():
    db = FakeDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get("/api/v1/wallet")
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_wallet_balance_rejects_valid_token_for_unknown_user():
    db = FakeDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get(
            "/api/v1/wallet",
            headers={"Authorization": f"Bearer {create_access_token(uuid4())}"},
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_wallet_balance_database_error_is_generic_and_rolls_back(wallet_client):
    client, db, _user, _wallet = wallet_client
    db.error = SQLAlchemyError("sensitive database details")
    response = client.get("/api/v1/wallet")
    assert response.status_code == 503
    assert response.json() == {"detail": "Wallet balance is temporarily unavailable"}
    assert db.rollbacks == 1


def test_wallet_balance_query_is_scoped_to_authenticated_user(wallet_client):
    client, _db, user, wallet = wallet_client
    response = client.get("/api/v1/wallet")
    assert response.json()["data"]["user_id"] == str(user.id)
    assert wallet.user_id == user.id
