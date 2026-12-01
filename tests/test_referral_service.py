
"""Unit tests for TalkBee referral code generation."""

import re
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.models.referral_code import ReferralCode
from app.models.user import User
from app.services.referral_service import (
    REFERRAL_CODE_ALPHABET,
    REFERRAL_CODE_LENGTH,
    REFERRAL_CODE_PREFIX,
    ReferralUserNotFoundError,
    ReferralUserInactiveError,
    generate_referral_code,
    get_referral_code,
    get_or_create_referral_code,
)


def test_generate_referral_code_length():
    code = generate_referral_code()

    assert len(code) == (
        len(REFERRAL_CODE_PREFIX) + REFERRAL_CODE_LENGTH
    )


def test_generate_referral_code_prefix():
    assert generate_referral_code().startswith("TB")


def test_generate_referral_code_format():
    pattern = r"TB[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{7}"

    for _ in range(100):
        assert re.fullmatch(pattern, generate_referral_code())


def test_generate_referral_code_allowed_characters():
    code = generate_referral_code()
    suffix = code[len(REFERRAL_CODE_PREFIX):]

    assert all(
        char in REFERRAL_CODE_ALPHABET
        for char in suffix
    )


def test_generate_referral_code_excludes_confusing_characters():
    for _ in range(100):
        code = generate_referral_code()

        assert not any(
            char in code for char in "OI01"
        )


def test_get_existing_referral_code():
    db = MagicMock()
    user_id = uuid4()

    existing = ReferralCode(
        user_id=user_id,
        referral_code="TBABCDEFG",
        is_active=True,
    )

    db.scalar.return_value = existing

    result = get_referral_code(db, user_id)

    assert result is existing
    db.scalar.assert_called_once()


def test_get_missing_referral_code():
    db = MagicMock()
    db.scalar.return_value = None

    assert get_referral_code(db, uuid4()) is None


def test_nonexistent_user_rejected():
    db = MagicMock()
    db.scalar.return_value = None

    with pytest.raises(ReferralUserNotFoundError):
        get_or_create_referral_code(db, uuid4())

    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_inactive_user_rejected():
    db = MagicMock()

    user = User(
        id=uuid4(),
        email="inactive@example.test",
        is_active=False,
    )

    db.scalar.return_value = user

    with pytest.raises(ReferralUserInactiveError):
        get_or_create_referral_code(db, user.id)

    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_existing_code_is_reused():
    db = MagicMock()

    user = User(
        id=uuid4(),
        email="existing@example.test",
        is_active=True,
    )

    existing = ReferralCode(
        user_id=user.id,
        referral_code="TBABCDEFG",
        is_active=True,
    )

    db.scalar.side_effect = [user, existing]

    result = get_or_create_referral_code(db, user.id)

    assert result is existing
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_new_referral_code_created():
    db = MagicMock()

    user = User(
        id=uuid4(),
        email="new@example.test",
        is_active=True,
    )

    db.scalar.side_effect = [user, None]

    result = get_or_create_referral_code(db, user.id)

    assert isinstance(result, ReferralCode)
    assert result.user_id == user.id
    assert result.referral_code.startswith("TB")
    assert result.is_active is True

    db.add.assert_called_once_with(result)
    db.flush.assert_called_once()
    db.begin_nested.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_inactive_code_is_not_reactivated():
    db = MagicMock()

    user = User(
        id=uuid4(),
        email="disabled-code@example.test",
        is_active=True,
    )

    existing = ReferralCode(
        user_id=user.id,
        referral_code="TBABCDEFG",
        is_active=False,
    )

    db.scalar.side_effect = [user, existing]

    result = get_or_create_referral_code(db, user.id)

    assert result is existing
    assert result.is_active is False

    db.add.assert_not_called()
    db.commit.assert_not_called()
