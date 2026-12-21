"""Authenticated referral API contract."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ReferralCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"referral_code": "A1B2C3D4E5"}]})
    referral_code: str = Field(pattern=r"^[A-Z0-9]{10}$", description="Ten-character referral code. Whitespace is trimmed and letters are normalized to uppercase.")

    @field_validator("referral_code", mode="before")
    @classmethod
    def normalize_code(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class MyReferralData(BaseModel):
    referral_code: str
    referral_link: str
    is_active: bool


class MyReferralResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "referral_code": "A1B2C3D4E5", "referral_link": "https://talkbee.app/referral?referral_code=A1B2C3D4E5", "is_active": True,
    }}]})
    success: bool = True
    data: MyReferralData


class ReferralStatsData(BaseModel):
    total_referrals: int
    successful_referrals: int
    coins_earned: int


class ReferralStatsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "total_referrals": 2, "successful_referrals": 1, "coins_earned": 100,
    }}]})
    success: bool = True
    data: ReferralStatsData


class ReferralValidationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"valid": True}}]})
    success: bool = True
    data: dict[str, bool]


class ReferralData(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    referrer_user_id: UUID
    referred_user_id: UUID
    referral_code: str
    status: Literal["pending", "registered", "qualified", "rewarded", "rejected", "expired"]
    created_at: datetime
    qualified_at: datetime | None


_REFERRAL_EXAMPLE = {
    "id": "11111111-1111-4111-8111-111111111111", "referrer_user_id": "22222222-2222-4222-8222-222222222222",
    "referred_user_id": "33333333-3333-4333-8333-333333333333", "referral_code": "A1B2C3D4E5",
    "status": "registered", "created_at": "2026-12-01T10:00:00Z", "qualified_at": None,
}


class ReferralClaimResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _REFERRAL_EXAMPLE}]})
    success: bool = True
    data: ReferralData


class ReferralHistoryItem(ReferralData):
    role: Literal["referrer", "referred"]
    coins_earned: int
    wallet_transaction_id: UUID | None


class ReferralHistoryData(BaseModel):
    items: list[ReferralHistoryItem]
    total: int
    page: int
    limit: int


class ReferralHistoryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "items": [{**_REFERRAL_EXAMPLE, "role": "referred", "coins_earned": 0, "wallet_transaction_id": None}],
        "total": 1, "page": 1, "limit": 20,
    }}]})
    success: bool = True
    data: ReferralHistoryData
