"""Authenticated wallet and earnings responses."""
from datetime import datetime
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field


class WalletBalanceData(BaseModel):
    wallet_id: UUID = Field(description="Wallet identifier for the authenticated user.")
    user_id: UUID = Field(description="Authenticated account that owns this wallet.")
    balance_coins: int = Field(description="Current integer coin balance for the authenticated user.")

class WalletBalanceResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"wallet_id": "55555555-5555-4555-8555-555555555555", "user_id": "33333333-3333-4333-8333-333333333333", "balance_coins": 2500}}]})
    success: bool = True
    data: WalletBalanceData

class WalletTransactionItem(BaseModel):
    id: UUID
    type: str
    amount_coins: int
    description: str | None
    call_id: UUID | None
    created_at: datetime

class WalletTransactionPage(BaseModel):
    items: list[WalletTransactionItem]
    total: int
    page: int
    limit: int

class WalletTransactionResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"items": [{"id": "55555555-5555-4555-8555-555555555555", "type": "debit", "amount_coins": 10, "description": "TalkBee audio call", "call_id": "22222222-2222-4222-8222-222222222222", "created_at": "2026-11-18T10:30:00Z"}], "total": 1, "page": 1, "limit": 20}}]})
    success: bool = True
    data: WalletTransactionPage

class HostEarningsData(BaseModel):
    total_earned_coins: int
    available_coins: int
    pending_coins: int

class HostEarningsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"total_earned_coins": 1500, "available_coins": 1200, "pending_coins": 300}}]})
    success: bool = True
    data: HostEarningsData
