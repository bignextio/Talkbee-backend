"""Validation tests for consolidated TalkBee referral schemas."""

import pytest
from pydantic import ValidationError

from app.schemas.referral import (
    ReferralCodeRequest,
    ReferralStatsData,
    ReferralHistoryData,
)


@pytest.mark.parametrize(
    "code",
    [
        "AB12345678",
        "ab12345678",
        " AB12345678 ",
        " ab12345678 ",
    ],
)
def test_referral_code_normalization(code):
    result = ReferralCodeRequest(referral_code=code)

    assert result.referral_code == "AB12345678"


@pytest.mark.parametrize(
    "code",
    [
        "ABCDEFGHIJ",
        "0123456789",
        "TB12345678",
        "OI01ABCDEF",
    ],
)
def test_valid_referral_codes(code):
    result = ReferralCodeRequest(referral_code=code)

    assert result.referral_code == code


@pytest.mark.parametrize(
    "invalid_code",
    [
        "",
        "   ",
        "ABC123",
        "TB123",
        "TB8K4M2XP",
        "ABCDEFGHIJK",
        "AB123@5678",
        "AB123 5678",
        None,
        1234567890,
    ],
)
def test_invalid_code_rejected(invalid_code):
    with pytest.raises(ValidationError):
        ReferralCodeRequest(
            referral_code=invalid_code
        )


def test_missing_code_rejected():
    with pytest.raises(ValidationError):
        ReferralCodeRequest()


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
def test_unauthorized_fields_rejected(extra_field):
    with pytest.raises(ValidationError):
        ReferralCodeRequest(
            referral_code="AB12345678",
            **{extra_field: "unauthorized"},
        )


@pytest.mark.parametrize(
    ("total", "successful", "coins"),
    [
        (5, 2, 100),
        (0, 0, 0),
    ],
)
def test_referral_statistics(
    total, successful, coins
):
    result = ReferralStatsData(
        total_referrals=total,
        successful_referrals=successful,
        coins_earned=coins,
    )

    assert result.total_referrals == total
    assert result.successful_referrals == successful
    assert result.coins_earned == coins


def test_referral_statistics_serialization():
    result = ReferralStatsData(
        total_referrals=5,
        successful_referrals=2,
        coins_earned=100,
    )

    assert result.model_dump() == {
        "total_referrals": 5,
        "successful_referrals": 2,
        "coins_earned": 100,
    }


@pytest.mark.parametrize("limit", [1, 20, 100])
def test_empty_referral_history(limit):
    result = ReferralHistoryData(
        items=[],
        total=0,
        page=1,
        limit=limit,
    )

    assert result.items == []
    assert result.total == 0
    assert result.page == 1
    assert result.limit == limit