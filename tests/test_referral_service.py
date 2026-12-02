"""Unit tests for consolidated referral code services."""

from unittest.mock import MagicMock
from uuid import uuid4

from app.models.referral import ReferralCode
from app.services.referral_service import (
    get_user_code,
    active_code,
)


def test_get_existing_referral_code():
    db = MagicMock()
    user_id = uuid4()

    existing = ReferralCode(
        user_id=user_id,
        referral_code="AB12345678",
        is_active=True,
    )

    db.scalar.return_value = existing

    result = get_user_code(db, user_id)

    assert result is existing

    db.scalar.assert_called_once()
    db.execute.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_existing_inactive_code_is_not_reactivated():
    db = MagicMock()
    user_id = uuid4()

    existing = ReferralCode(
        user_id=user_id,
        referral_code="AB12345678",
        is_active=False,
    )

    db.scalar.return_value = existing

    result = get_user_code(db, user_id)

    assert result is existing
    assert result.is_active is False

    db.execute.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_missing_code_uses_database_function():
    db = MagicMock()
    user_id = uuid4()

    generated = ReferralCode(
        user_id=user_id,
        referral_code="AB12345678",
        is_active=True,
    )

    db.scalar.side_effect = [
        None,
        generated,
    ]

    result = get_user_code(db, user_id)

    assert result is generated
    assert result.user_id == user_id
    assert result.is_active is True

    assert db.scalar.call_count == 2

    db.execute.assert_called_once()

    args = db.execute.call_args.args

    assert "fn_ensure_referral_code" in str(args[0])

    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_active_code_returns_matching_code():
    db = MagicMock()

    existing = ReferralCode(
        user_id=uuid4(),
        referral_code="AB12345678",
        is_active=True,
    )

    db.scalar.return_value = existing

    result = active_code(db, "AB12345678")

    assert result is existing

    db.scalar.assert_called_once()
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_active_code_returns_none_when_not_found():
    db = MagicMock()

    db.scalar.return_value = None

    result = active_code(db, "ZZZZZZZZZZ")

    assert result is None

    db.scalar.assert_called_once()
    db.add.assert_not_called()
    db.commit.assert_not_called()