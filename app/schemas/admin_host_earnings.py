"""Admin host earnings schemas: /api/v1/admin/host-earnings."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.host_payout import Pagination, PayoutOverviewData


class Money(BaseModel):
    paise: int = Field(description="Exact amount in paise.")
    inr: Decimal = Field(description="Same amount in rupees, two decimals.")


class HostEarningsRow(BaseModel):
    host_id: UUID
    user_id: UUID = Field(description="App user ID of the host; use it for the other host-earnings routes.")
    display_name: str | None
    name: str | None
    email: str
    total_earned: Money = Field(description="Everything earned, reversed earnings excluded.")
    on_hold: Money = Field(description="Earned but still inside the hold period.")
    available: Money = Field(description="Withdrawable now: past the hold, minus open and paid payouts.")
    in_payout: Money = Field(description="Held by payouts awaiting approval or being transferred.")
    withdrawn: Money = Field(description="Paid out.")
    last_earned_at: datetime | None


class HostEarningsTotals(BaseModel):
    hosts: int = Field(description="Hosts matching the search.")
    total_earned: Money
    on_hold: Money
    available: Money
    in_payout: Money
    withdrawn: Money


class HostEarningsListData(BaseModel):
    items: list[HostEarningsRow]
    totals: HostEarningsTotals
    pagination: Pagination


_M = lambda paise: {"paise": paise, "inr": f"{paise / 100:.2f}"}  # noqa: E731
_ROW = {
    "host_id": "22222222-2222-4222-8222-222222222222", "user_id": "33333333-3333-4333-8333-333333333333",
    "display_name": "Asha", "name": "Asha Nair", "email": "asha@example.com",
    "total_earned": _M(182500), "on_hold": _M(12000), "available": _M(75500), "in_payout": _M(45000),
    "withdrawn": _M(50000), "last_earned_at": "2026-12-21T10:00:00Z",
}


class HostEarningsListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "items": [_ROW],
        "totals": {"hosts": 1, "total_earned": _M(182500), "on_hold": _M(12000), "available": _M(75500),
                   "in_payout": _M(45000), "withdrawn": _M(50000)},
        "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1},
    }}]})
    success: bool = True
    data: HostEarningsListData


class HostEarningsDetailData(PayoutOverviewData):
    host_id: UUID
    user_id: UUID
    display_name: str | None
    name: str | None
    email: str
    total_earned_paise: int = Field(description="Everything earned, reversed earnings excluded.")
    total_earned_inr: Decimal
    last_earned_at: datetime | None


class HostEarningsDetailResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "currency": "INR", "available_paise": 75500, "available_inr": "755.00",
        "on_hold_paise": 12000, "on_hold_inr": "120.00", "in_payout_paise": 45000, "in_payout_inr": "450.00",
        "withdrawn_paise": 50000, "withdrawn_inr": "500.00", "minimum_paise": 50000, "minimum_inr": "500.00",
        "maximum_paise": 10000000, "maximum_inr": "100000.00", "earnings_hold_days": 7,
        "kyc_status": "VERIFIED", "destination_vpa": "as***@okaxis",
        "can_request": False, "blocked_reason": "PAYOUT_IN_PROGRESS", "open_payout": None,
        "host_id": _ROW["host_id"], "user_id": _ROW["user_id"], "display_name": "Asha", "name": "Asha Nair",
        "email": "asha@example.com", "total_earned_paise": 182500, "total_earned_inr": "1825.00",
        "last_earned_at": "2026-12-21T10:00:00Z",
    }}]})
    success: bool = True
    data: HostEarningsDetailData


class HostEarningEntry(BaseModel):
    id: UUID
    call_id: UUID
    billing_interval: int = Field(description="Zero-based billed minute of the call.")
    coins_earned: int = Field(description="Legacy coin share.")
    amount_paise: int
    amount_inr: Decimal
    state: Literal["on_hold", "available", "reversed"] = Field(description="on_hold until available_at; reversed never counts.")
    available_at: datetime
    created_at: datetime


class HostEarningEntriesResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": [{
        "id": "55555555-5555-4555-8555-555555555555", "call_id": "66666666-6666-4666-8666-666666666666",
        "billing_interval": 0, "coins_earned": 5, "amount_paise": 500, "amount_inr": "5.00",
        "state": "on_hold", "available_at": "2026-12-28T10:00:00Z", "created_at": "2026-12-21T10:00:00Z",
    }], "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1}}]})
    success: bool = True
    data: list[HostEarningEntry]
    pagination: Pagination
