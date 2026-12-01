
"""Request and response schemas for referral management."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


ReferralStatus = Literal[
    "pending",
    "registered",
    "qualified",
    "rewarded",
    "rejected",
]


# Referral code response


class ReferralCodeData(BaseModel):
    referral_code: str
    referral_link: str | None
    is_active: bool
    created_at: datetime


class ReferralCodeResponse(BaseModel):
    model_config = ConfigDict(
    json_schema_extra={
        "examples": [
            {
                "success": True,
                "message": "Referral code retrieved successfully",
                "data": {
                    "referral_code": "TB8K4M2XP",
                    "referral_link": None,
                    "is_active": True,
                    "created_at": "2026-11-29T10:30:00Z",
                },
            }
        ]
    }
)
    success: bool = True
    message: str
    data: ReferralCodeData


# Referral statistics


class ReferralStatsData(BaseModel):
    total_referrals: int = Field(ge=0)
    successful_referrals: int = Field(ge=0)
    total_coins_earned: int = Field(ge=0)


class ReferralStatsResponse(BaseModel):
    model_config = ConfigDict(
    json_schema_extra={
        "examples": [
            {
                "success": True,
                "message": "Referral statistics retrieved successfully",
                "data": {
                    "total_referrals": 5,
                    "successful_referrals": 2,
                    "total_coins_earned": 0,
                },
            }
        ]
    }
)

    success: bool = True
    message: str
    data: ReferralStatsData


# Referral history


class ReferralHistoryItem(BaseModel):
    id: UUID
    referred_user_id: UUID
    referral_code: str
    status: ReferralStatus
    reward_coins: int = Field(ge=0)
    created_at: datetime
    qualified_at: datetime | None


class ReferralHistoryPage(BaseModel):
    items: list[ReferralHistoryItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    limit: int = Field(ge=1, le=100)


class ReferralHistoryResponse(BaseModel):
    model_config = ConfigDict(
    json_schema_extra={
        "examples": [
            {
                "success": True,
                "message": "Referral history retrieved successfully",
                "data": {
                    "items": [
                        {
                            "id": "55555555-5555-4555-8555-555555555555",
                            "referred_user_id": "33333333-3333-4333-8333-333333333333",
                            "referral_code": "TB8K4M2XP",
                            "status": "registered",
                            "reward_coins": 0,
                            "created_at": "2026-11-29T10:30:00Z",
                            "qualified_at": None,
                        }
                    ],
                    "total": 1,
                    "page": 1,
                    "limit": 20,
                },
            }
        ]
    }
)
    success: bool = True
    message: str
    data: ReferralHistoryPage


# Shared referral code input validation


class ReferralCodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    referral_code: str = Field(
        min_length=9,
        max_length=9,
        pattern=r"^TB[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{7}$",
        description="TalkBee referral code.",
    )

    @field_validator("referral_code", mode="before")
    @classmethod
    def normalize_referral_code(cls, value):
        if isinstance(value, str):
            return value.strip().upper()

        return value


# Referral validation


class ReferralValidateRequest(ReferralCodeInput):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"referral_code": "TB8K4M2XP"}
            ]
        },
    )


class ReferralValidateData(BaseModel):
    referral_code: str
    is_valid: bool


class ReferralValidateResponse(BaseModel):
    model_config = ConfigDict(
    json_schema_extra={
        "examples": [
            {
                "success": True,
                "message": "Referral code is valid",
                "data": {
                    "referral_code": "TB8K4M2XP",
                    "is_valid": True,
                },
            }
        ]
    }
)

    success: bool = True
    message: str
    data: ReferralValidateData

# Referral claim


class ReferralClaimRequest(ReferralCodeInput):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"referral_code": "TB8K4M2XP"}
            ]
        },
    )


class ReferralClaimData(BaseModel):
    referral_id: UUID
    referral_code: str
    status: ReferralStatus
    created_at: datetime


class ReferralClaimResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "data": {
                        "referral_id": "55555555-5555-4555-8555-555555555555",
                        "referral_code": "TB8K4M2XP",
                        "status": "registered",
                        "created_at": "2026-11-29T10:30:00Z",
                    },
                }
            ]
        }
    )

    success: bool = True
    data: ReferralClaimData
