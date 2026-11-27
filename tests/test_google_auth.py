from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.models.user import User
from app.services.google_user_service import (
    get_or_create_google_user,
)


def test_existing_google_user_ensures_missing_wallet_without_duplicate_user():
    google_user = {
        "google_id": "google_test_123",
        "email": "john@gmail.com",
        "name": "John David",
        "profile_picture": None,
    }

    existing_user = User(
        id=uuid4(),
        google_id="google_test_123",
        email="john@gmail.com",
        name="John David",
        is_active=True,
    )

    db = MagicMock()
    db.scalar.return_value = existing_user

    with patch("app.services.google_user_service.get_or_create_wallet") as ensure_wallet:
        user, is_new_user = get_or_create_google_user(db, google_user)

    assert user is existing_user
    assert is_new_user is False
    db.add.assert_not_called()
    ensure_wallet.assert_called_once_with(db, existing_user.id)


def test_new_google_user_initializes_wallet_in_registration_transaction():
    google_user = {
        "google_id": "google_new_user",
        "email": "new@example.com",
        "name": "New User",
        "profile_picture": None,
    }
    db = MagicMock()
    db.scalar.side_effect = [None, None]
    db.flush.side_effect = lambda: setattr(db.add.call_args.args[0], "id", uuid4())

    with patch("app.services.google_user_service.get_or_create_wallet") as ensure_wallet:
        user, is_new_user = get_or_create_google_user(db, google_user)

    assert is_new_user is True
    assert user is db.add.call_args.args[0]
    ensure_wallet.assert_called_once_with(db, user.id)


def test_existing_google_user_with_wallet_keeps_wallet_and_balance():
    google_user = {
        "google_id": "google_with_wallet",
        "email": "wallet@example.com",
        "name": "Wallet User",
        "profile_picture": None,
    }
    existing_user = User(id=uuid4(), google_id=google_user["google_id"], email=google_user["email"], is_active=True)
    existing_wallet = MagicMock(user_id=existing_user.id, balance_coins=725)
    db = MagicMock()
    db.scalar.return_value = existing_user

    with patch(
        "app.services.google_user_service.get_or_create_wallet",
        return_value=existing_wallet,
    ) as ensure_wallet:
        user, is_new_user = get_or_create_google_user(db, google_user)

    assert user is existing_user
    assert is_new_user is False
    assert existing_wallet.balance_coins == 725
    ensure_wallet.assert_called_once_with(db, existing_user.id)
