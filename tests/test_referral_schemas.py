
"""Validation tests for TalkBee referral API schemas."""

import pytest
from pydantic import ValidationError

from app.schemas.referral import (
    ReferralValidateRequest,
    ReferralClaimRequest,
    ReferralStatsData,
    ReferralHistoryPage,
)


@pytest.mark.parametrize(
    "schema",
    [ReferralValidateRequest, ReferralClaimRequest],
)
class TestReferralCodeInput:

    def test_valid_code(self, schema):
        result = schema(referral_code="TB8K4M2XP")

        assert result.referral_code == "TB8K4M2XP"

    def test_lowercase_normalization(self, schema):
        result = schema(referral_code="tb8k4m2xp")

        assert result.referral_code == "TB8K4M2XP"

    def test_whitespace_normalization(self, schema):
        result = schema(referral_code=" TB8K4M2XP ")

        assert result.referral_code == "TB8K4M2XP"

    def test_combined_normalization(self, schema):
        result = schema(referral_code=" tb8k4m2xp ")

        assert result.referral_code == "TB8K4M2XP"

    @pytest.mark.parametrize(
        "invalid_code",
        [
            "",
            "   ",
            "ABC123",
            "TB123",
            "TBABCDEFGH",
            "XX8K4M2XP",
            "TB0000000",
            "TB1111111",
            "TBIIIIIII",
            "TBOOOOOOO",
            "TBABC@123",
            "TB8K4 M2X",
            None,
            123456789,
        ],
    )
    def test_invalid_code_rejected(
        self, schema, invalid_code
    ):
        with pytest.raises(ValidationError):
            schema(referral_code=invalid_code)

    def test_missing_code_rejected(self, schema):
        with pytest.raises(ValidationError):
            schema()

    @pytest.mark.parametrize(
        "extra_field",
        [
            "referrer_user_id",
            "referred_user_id",
            "coins",
            "reward_coins",
            "status",
            "wallet_transaction_id",
            "qualified_at",
        ],
    )
    def test_unauthorized_fields_rejected(
        self, schema, extra_field
    ):
        with pytest.raises(ValidationError):
            schema(
                referral_code="TB8K4M2XP",
                **{extra_field: "unauthorized"},
            )


# Referral statistics validation


def test_valid_referral_statistics():
    result = ReferralStatsData(
        total_referrals=5,
        successful_referrals=2,
        total_coins_earned=20,
    )

    assert result.total_referrals == 5
    assert result.successful_referrals == 2
    assert result.total_coins_earned == 20


def test_zero_referral_statistics():
    result = ReferralStatsData(
        total_referrals=0,
        successful_referrals=0,
        total_coins_earned=0,
    )

    assert result.total_referrals == 0
    assert result.successful_referrals == 0
    assert result.total_coins_earned == 0


@pytest.mark.parametrize(
    "field",
    [
        "total_referrals",
        "successful_referrals",
        "total_coins_earned",
    ],
)
def test_negative_statistics_rejected(field):
    values = {
        "total_referrals": 0,
        "successful_referrals": 0,
        "total_coins_earned": 0,
    }

    values[field] = -1

    with pytest.raises(ValidationError):
        ReferralStatsData(**values)


# Referral history pagination validation


def test_empty_referral_history():
    result = ReferralHistoryPage(
        items=[],
        total=0,
        page=1,
        limit=20,
    )

    assert result.items == []
    assert result.total == 0
    assert result.page == 1
    assert result.limit == 20


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("total", -1),
        ("page", 0),
        ("page", -1),
        ("limit", 0),
        ("limit", -1),
        ("limit", 101),
    ],
)
def test_invalid_pagination_rejected(field, value):
    values = {
        "items": [],
        "total": 0,
        "page": 1,
        "limit": 20,
    }

    values[field] = value

    with pytest.raises(ValidationError):
        ReferralHistoryPage(**values)


@pytest.mark.parametrize("limit", [1, 20, 100])
def test_valid_pagination_limits(limit):
    result = ReferralHistoryPage(
        items=[],
        total=0,
        page=1,
        limit=limit,
    )

    assert result.limit == limit
