"""Pricing, host payout and admin payout schemas."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

PayoutStatus = Literal["PENDING_APPROVAL", "PROCESSING", "PAID", "FAILED", "REJECTED", "CANCELLED", "REVERSED"]
BlockedReason = Literal["PAYOUTS_DISABLED", "KYC_REQUIRED", "PAYOUT_IN_PROGRESS", "BELOW_MINIMUM"]


# --- Pricing ---------------------------------------------------------------

class PricingData(BaseModel):
    currency: Literal["INR"] = "INR"
    coin_value_inr: Decimal = Field(description="Rupee value of one coin.")
    audio_coins_per_minute: int = Field(description="Audio call price per minute, same for every host.")
    video_coins_per_minute: int = Field(description="Video call price per minute, same for every host.")
    audio_inr_per_minute: Decimal
    video_inr_per_minute: Decimal
    host_earnings_percent: int | None = Field(default=None, description="Hosts only: share of each minute credited to the host.")
    audio_host_inr_per_minute: Decimal | None = Field(default=None, description="Hosts only: rupees a host earns per audio minute.")
    video_host_inr_per_minute: Decimal | None = Field(default=None, description="Hosts only: rupees a host earns per video minute.")
    earnings_hold_days: int | None = Field(default=None, description="Hosts only: days before earnings can be withdrawn.")


class PricingResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "currency": "INR", "coin_value_inr": "1.00",
        "audio_coins_per_minute": 10, "video_coins_per_minute": 20,
        "audio_inr_per_minute": "10.00", "video_inr_per_minute": "20.00",
        "host_earnings_percent": 50, "audio_host_inr_per_minute": "5.00",
        "video_host_inr_per_minute": "10.00", "earnings_hold_days": 7,
    }}]})
    success: bool = True
    data: PricingData


# --- Host payouts ----------------------------------------------------------

_PAYOUT_EXAMPLE = {
    "id": "11111111-1111-4111-8111-111111111111", "status": "PROCESSING",
    "amount_paise": 75000, "amount_inr": "750.00", "currency": "INR",
    "destination_vpa": "jo***@okaxis", "utr": None, "failure_reason": None, "rejection_reason": None,
    "created_at": "2026-12-21T10:30:00Z", "reviewed_at": "2026-12-21T11:00:00Z",
    "processing_started_at": "2026-12-21T11:00:00Z", "completed_at": None,
    "updated_at": "2026-12-21T11:00:01Z",
}


class PayoutData(BaseModel):
    id: UUID
    status: PayoutStatus = Field(description="PENDING_APPROVAL, PROCESSING, PAID, FAILED, REJECTED, CANCELLED or REVERSED.")
    amount_paise: int
    amount_inr: Decimal
    currency: Literal["INR"] = "INR"
    destination_vpa: str | None = Field(description="Masked UPI ID the money is sent to.")
    utr: str | None = Field(description="Bank reference once Cashfree reports one.")
    failure_reason: str | None = Field(description="Cashfree status code when the transfer failed or was reversed.")
    rejection_reason: str | None = Field(description="Admin's reason when rejected.")
    created_at: datetime
    reviewed_at: datetime | None
    processing_started_at: datetime | None
    completed_at: datetime | None
    updated_at: datetime


class PayoutResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _PAYOUT_EXAMPLE}]})
    success: bool = True
    data: PayoutData


class Pagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class PayoutListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": [_PAYOUT_EXAMPLE],
        "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1}}]})
    success: bool = True
    data: list[PayoutData]
    pagination: Pagination


class PayoutOverviewData(BaseModel):
    currency: Literal["INR"] = "INR"
    available_paise: int = Field(description="Withdrawable now.")
    available_inr: Decimal
    on_hold_paise: int = Field(description="Earned but still inside the hold period.")
    on_hold_inr: Decimal
    in_payout_paise: int = Field(description="Held by a payout awaiting approval or being transferred.")
    in_payout_inr: Decimal
    withdrawn_paise: int
    withdrawn_inr: Decimal
    minimum_paise: int
    minimum_inr: Decimal
    maximum_paise: int
    maximum_inr: Decimal
    earnings_hold_days: int
    kyc_status: str = Field(description="VERIFIED is required to request a payout.")
    destination_vpa: str | None = Field(description="Masked verified UPI ID payouts go to.")
    can_request: bool
    blocked_reason: BlockedReason | None = Field(description="Why a payout cannot be requested right now.")
    open_payout: PayoutData | None


class PayoutOverviewResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "currency": "INR", "available_paise": 75000, "available_inr": "750.00",
        "on_hold_paise": 12000, "on_hold_inr": "120.00", "in_payout_paise": 0, "in_payout_inr": "0.00",
        "withdrawn_paise": 50000, "withdrawn_inr": "500.00", "minimum_paise": 50000, "minimum_inr": "500.00",
        "maximum_paise": 10000000, "maximum_inr": "100000.00", "earnings_hold_days": 7,
        "kyc_status": "VERIFIED", "destination_vpa": "jo***@okaxis",
        "can_request": True, "blocked_reason": None, "open_payout": None,
    }}]})
    success: bool = True
    data: PayoutOverviewData


class PayoutCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"amount_inr": "750.00"}, {}]})

    amount_inr: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
        description="Rupees to withdraw (up to 2 decimals). Omit to withdraw the whole available balance.",
    )


# --- Admin -----------------------------------------------------------------

class AdminPayoutData(PayoutData):
    host_id: UUID
    user_id: UUID
    transfer_id: str
    cf_transfer_id: str | None
    provider_status: str | None
    provider_status_code: str | None
    environment: str
    vpa: str = Field(description="Full destination UPI ID.")
    beneficiary_name: str
    reviewed_by_admin_id: UUID | None
    last_checked_at: datetime | None


_ADMIN_EXAMPLE = {**_PAYOUT_EXAMPLE, "host_id": "22222222-2222-4222-8222-222222222222",
    "user_id": "33333333-3333-4333-8333-333333333333", "transfer_id": "hp0123456789abcdef0123456789abcdef",
    "cf_transfer_id": "123456", "provider_status": "PENDING", "provider_status_code": "SENT_TO_BANK",
    "environment": "sandbox", "vpa": "john@okaxis", "beneficiary_name": "JOHN DOE",
    "reviewed_by_admin_id": "44444444-4444-4444-8444-444444444444", "last_checked_at": "2026-12-21T11:00:01Z"}


class AdminPayoutResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _ADMIN_EXAMPLE}]})
    success: bool = True
    data: AdminPayoutData


class AdminPayoutListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": [_ADMIN_EXAMPLE],
        "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1}}]})
    success: bool = True
    data: list[AdminPayoutData]
    pagination: Pagination


class PayoutRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"reason": "UPI name does not match the host's PAN."}]})
    reason: str = Field(min_length=3, max_length=500, description="Shown to the host.")


class PayoutErrorResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": "A payout is already in progress."}]})
    detail: str


class WebhookAckResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True}]})
    success: bool = True
