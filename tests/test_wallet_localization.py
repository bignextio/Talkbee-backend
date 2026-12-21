"""Multilingual wallet API and service tests."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.models.wallet import Wallet

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.exception_handlers import (
    localized_http_exception_handler,
)
from app.core.localization import load_translations, translate
from app.main import app
from app.services.wallet_service import (
    get_wallet_for_update,
    record_locked_wallet_change,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

WALLET_URL = "/api/v1/wallet"

TRANSACTIONS_URL = "/api/v1/wallet/transactions"


@pytest.fixture
def wallet_environment():
    """Mock wallet database operations and authentication."""

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    wallet = SimpleNamespace(
        id=uuid4(),
        user_id=user.id,
        balance_coins=100,
    )

    transaction = SimpleNamespace(
        id=uuid4(),
        wallet_id=wallet.id,
        user_id=user.id,
        transaction_type="debit",
        amount_coins=10,
        description="TalkBee audio call",
        call_id=uuid4(),
        created_at=datetime.now(timezone.utc),
    )

    db = MagicMock()

    db.scalar.return_value = wallet

    db.scalars.return_value.all.return_value = [
        transaction
    ]

    original_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_db] = lambda: db

    app.dependency_overrides[get_current_user] = (
        lambda: user
    )

    client = TestClient(app)

    environment = SimpleNamespace(
        user=user,
        wallet=wallet,
        transaction=transaction,
        db=db,
        client=client,
    )

    try:
        yield environment

    finally:
        client.close()

        app.dependency_overrides.clear()

        app.dependency_overrides.update(
            original_overrides
        )


@pytest.fixture
def wallet_service_environment(wallet_environment):
    """Expose wallet service errors through an isolated test API."""

    env = wallet_environment

    test_app = FastAPI()

    test_app.add_exception_handler(
        LocalizedHTTPException,
        localized_http_exception_handler,
    )

    @test_app.get("/test/wallet/missing")
    def missing_wallet():
        get_wallet_for_update(
            env.db,
            env.user.id,
        )

        return {"success": True}

    @test_app.post("/test/wallet/change")
    def change_wallet():
        record_locked_wallet_change(
            db=env.db,
            wallet=env.wallet,
            amount_coins=10,
            transaction_type="debit",
            idempotency_key="test-wallet-transaction",
        )

        return {"success": True}

    client = TestClient(test_app)

    env.service_client = client

    try:
        yield env

    finally:
        client.close()


def assert_localized_message(
    actual_message,
    message_key,
    language,
):
    """Verify translation availability and response accuracy."""

    translations = load_translations(language)

    assert message_key in translations

    assert actual_message == translations[message_key]

    assert actual_message == translate(
        message_key,
        language,
    )

    if language != "en":
        assert actual_message != load_translations("en")[
            message_key
        ]


def assert_no_financial_writes(db):
    """Ensure read operations and rejected changes do not write."""

    db.add.assert_not_called()

    db.flush.assert_not_called()

    db.commit.assert_not_called()


def get_transaction_response(env, language):
    """Return a mocked transaction history response."""

    env.db.scalar.return_value = 1

    response = env.client.get(
        TRANSACTIONS_URL,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    data = body["data"]

    assert data["total"] == 1

    assert data["page"] == 1

    assert data["limit"] == 20

    assert len(data["items"]) == 1

    item = data["items"][0]

    assert item["id"] == str(env.transaction.id)

    assert item["type"] == "debit"

    assert item["amount_coins"] == 10

    assert item["call_id"] == str(
        env.transaction.call_id
    )

    assert_no_financial_writes(env.db)

    return item


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_balance_response_unchanged(wallet_environment, language):
    env = wallet_environment
    response = env.client.get(WALLET_URL, headers={"Accept-Language": language})
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {
            "wallet_id": str(env.wallet.id),
            "user_id": str(env.user.id),
            "balance_coins": 100,
            "promo_balance_coins": 0,
            "purchased_balance_coins": 100,
            "promo_expires_at": None,
        },
    }
    assert env.wallet.balance_coins == 100
    env.db.add.assert_not_called()
    env.db.flush.assert_not_called()
    env.db.commit.assert_called_once_with()
    env.db.rollback.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_api_creates_missing_wallet(wallet_environment, language):
    env = wallet_environment
    env.db.scalar.return_value = None
    wallet_id = uuid4()

    def simulate_flush():
        created = env.db.add.call_args.args[0]
        assert isinstance(created, Wallet)
        assert created.user_id == env.user.id
        assert created.balance_coins == 0
        created.id = wallet_id

    env.db.flush.side_effect = simulate_flush
    response = env.client.get(WALLET_URL, headers={"Accept-Language": language})
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {
            "wallet_id": str(wallet_id),
            "user_id": str(env.user.id),
            "balance_coins": 0,
            "promo_balance_coins": 0,
            "purchased_balance_coins": 0,
            "promo_expires_at": None,
        },
    }
    env.db.begin_nested.assert_called_once_with()
    env.db.add.assert_called_once()
    env.db.flush.assert_called_once_with()
    env.db.commit.assert_called_once_with()
    env.db.rollback.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_balance_unavailable_localized(wallet_environment, language):
    env = wallet_environment
    env.db.scalar.side_effect = SQLAlchemyError("Database unavailable")
    response = env.client.get(WALLET_URL, headers={"Accept-Language": language})
    assert response.status_code == 503
    assert_localized_message(
        response.json()["detail"], "wallet.balance_unavailable", language
    )
    env.db.rollback.assert_called_once_with()
    assert_no_financial_writes(env.db)


@pytest.mark.parametrize("language", LANGUAGES)
def test_audio_call_description_localized(
    wallet_environment,
    language,
):
    env = wallet_environment

    env.transaction.description = "TalkBee audio call"

    item = get_transaction_response(
        env,
        language,
    )

    assert_localized_message(
        item["description"],
        "wallet.description.audio_call",
        language,
    )

    assert env.transaction.description == (
        "TalkBee audio call"
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_video_call_description_localized(
    wallet_environment,
    language,
):
    env = wallet_environment

    env.transaction.description = "TalkBee video call"

    item = get_transaction_response(
        env,
        language,
    )

    assert_localized_message(
        item["description"],
        "wallet.description.video_call",
        language,
    )

    assert env.transaction.description == (
        "TalkBee video call"
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_unknown_description_preserved(
    wallet_environment,
    language,
):
    env = wallet_environment

    original_description = "Custom transaction reference"

    env.transaction.description = original_description

    item = get_transaction_response(
        env,
        language,
    )

    assert item["description"] == original_description

    assert env.transaction.description == (
        original_description
    )


@pytest.mark.parametrize("language", LANGUAGES)
def test_null_description_preserved(
    wallet_environment,
    language,
):
    env = wallet_environment

    env.transaction.description = None

    item = get_transaction_response(
        env,
        language,
    )

    assert item["description"] is None

    assert env.transaction.description is None


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_service_not_found(
    wallet_service_environment,
    language,
):
    env = wallet_service_environment

    env.db.scalar.return_value = None

    response = env.service_client.get(
        "/test/wallet/missing",
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 404

    assert_localized_message(
        response.json()["detail"],
        "wallet.not_found",
        language,
    )

    assert_no_financial_writes(env.db)


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_idempotency_conflict(
    wallet_service_environment,
    language,
):
    env = wallet_service_environment

    env.db.scalar.return_value = SimpleNamespace(
        wallet_id=env.wallet.id,
        amount_coins=20,
        transaction_type="debit",
    )

    response = env.service_client.post(
        "/test/wallet/change",
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 409

    assert_localized_message(
        response.json()["detail"],
        "wallet.idempotency_conflict",
        language,
    )

    assert env.wallet.balance_coins == 100

    assert_no_financial_writes(env.db)


@pytest.mark.parametrize("language", LANGUAGES)
def test_wallet_insufficient_balance(
    wallet_service_environment,
    language,
):
    env = wallet_service_environment

    env.wallet.balance_coins = 5

    env.db.scalar.return_value = None

    response = env.service_client.post(
        "/test/wallet/change",
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 400

    assert_localized_message(
        response.json()["detail"],
        "wallet.insufficient_balance",
        language,
    )

    assert env.wallet.balance_coins == 5

    assert_no_financial_writes(env.db)


def test_wallet_exception_http_compatibility(
    wallet_environment,
):
    """Existing HTTPException catch blocks must remain compatible."""

    env = wallet_environment

    env.db.scalar.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        get_wallet_for_update(
            env.db,
            env.user.id,
        )

    assert isinstance(
        exc_info.value,
        LocalizedHTTPException,
    )

    assert exc_info.value.status_code == 404

    assert exc_info.value.detail == "Wallet not found"

    assert exc_info.value.message_key == "wallet.not_found"

    assert_no_financial_writes(env.db)
