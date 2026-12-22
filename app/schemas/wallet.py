"""Authenticated wallet and earnings responses."""
from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_serializer
from decimal import Decimal


class WalletBalanceData(BaseModel):
    wallet_id: UUID = Field(description="Wallet identifier for the authenticated user.")
    user_id: UUID = Field(description="Authenticated account that owns this wallet.")
    balance_coins: int = Field(description="Current integer coin balance for the authenticated user.")
    promo_balance_coins: int = Field(default=0, description="Promotional (bonus) coins inside balance_coins; spent first on calls and may expire.")
    purchased_balance_coins: int = Field(default=0, description="Non-promotional coins: balance_coins minus promo_balance_coins.")
    promo_expires_at: datetime | None = Field(default=None, description="When the soonest-expiring promotional coins expire, or null.")

class WalletBalanceResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"wallet_id": "55555555-5555-4555-8555-555555555555", "user_id": "33333333-3333-4333-8333-333333333333", "balance_coins": 2500, "promo_balance_coins": 100, "purchased_balance_coins": 2400, "promo_expires_at": "2027-01-20T10:00:00Z"}}]})
    success: bool = True
    data: WalletBalanceData

class WalletTransactionItem(BaseModel):
    id: UUID
    type: str
    amount_coins: int
    promo_coins: int = Field(default=0, description="How many of amount_coins were promotional (bonus) coins.")
    description: str | None
    call_id: UUID | None
    created_at: datetime
    invoice_id: UUID | None = Field(default=None, description="Issued invoice for the coin purchase this credit came from; null for every other entry. Download it with GET /api/v1/invoices/{invoice_id}/download.")
    invoice_number: str | None = Field(default=None, description="That invoice's number, for display; null when invoice_id is null.")

class WalletTransactionPage(BaseModel):
    items: list[WalletTransactionItem]
    total: int
    page: int
    limit: int

class WalletTransactionResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"items": [{"id": "55555555-5555-4555-8555-555555555555", "type": "debit", "amount_coins": 10, "promo_coins": 10, "description": "TalkBee audio call", "call_id": "22222222-2222-4222-8222-222222222222", "created_at": "2026-11-18T10:30:00Z", "invoice_id": None, "invoice_number": None}], "total": 1, "page": 1, "limit": 20}}]})
    success: bool = True
    data: WalletTransactionPage

class HostEarningsData(BaseModel):
    total_earned_coins: int = Field(description="Legacy: host share in coins, all time.")
    available_coins: int = Field(description="Legacy: withdrawable balance expressed in coins.")
    pending_coins: int = Field(description="Legacy: coins still in the hold period.")
    currency: Literal["INR"] = "INR"
    total_earned_paise: int = Field(description="All-time host earnings in paise (1/100 rupee).")
    on_hold_paise: int = Field(description="Earnings still inside the hold period.")
    available_paise: int = Field(description="Withdrawable now: matured earnings minus open and paid payouts.")
    in_payout_paise: int = Field(description="Held by payouts awaiting approval or being transferred.")
    withdrawn_paise: int = Field(description="Paid out to the host.")
    total_earned_inr: Decimal
    on_hold_inr: Decimal
    available_inr: Decimal
    in_payout_inr: Decimal
    withdrawn_inr: Decimal
    earnings_hold_days: int = Field(description="Days after a call before its earnings can be withdrawn.")
    payout_minimum_inr: Decimal = Field(description="Smallest payout a host can request.")


_EARNINGS_EXAMPLE = {
    "total_earned_coins": 1500, "available_coins": 600, "pending_coins": 300,
    "currency": "INR",
    "total_earned_paise": 150000, "on_hold_paise": 30000, "available_paise": 60000,
    "in_payout_paise": 0, "withdrawn_paise": 60000,
    "total_earned_inr": "1500.00", "on_hold_inr": "300.00", "available_inr": "600.00",
    "in_payout_inr": "0.00", "withdrawn_inr": "600.00",
    "earnings_hold_days": 7, "payout_minimum_inr": "500.00",
}


class HostEarningsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _EARNINGS_EXAMPLE}]})
    success: bool = True
    data: HostEarningsData

class CoinPackageData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str
    coin_amount: int
    bonus_coins: int
    price: Decimal
    currency: str
    is_popular: bool

    @computed_field
    @property
    def total_coins(self) -> int:
        return self.coin_amount + self.bonus_coins

    @field_serializer("price", when_used="json")
    def serialize_price(self, value: Decimal) -> float:
        return float(value)


_PACKAGE_EXAMPLE = {
    "id": "55555555-5555-4555-8555-555555555555", "name": "Starter",
    "description": "Starter coin package", "coin_amount": 100, "bonus_coins": 0,
    "total_coins": 100, "price": 49.0, "currency": "INR", "is_popular": False,
}


class CoinPackageListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Coin packages retrieved successfully", "data": [_PACKAGE_EXAMPLE],
    }]})
    success: bool = True
    message: str
    data: list[CoinPackageData]


class CoinPackageResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Coin package retrieved successfully", "data": _PACKAGE_EXAMPLE,
    }]})
    success: bool = True
    message: str
    data: CoinPackageData


class CoinPurchaseCreate(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"examples": [{"package_id": "55555555-5555-4555-8555-555555555555"}]},
    )
    package_id: UUID = Field(description="Active coin package to purchase. Pricing and coin quantities come from the database.")
    offer_id: UUID | None = Field(
        default=None,
        description=(
            "Optional personalized offer to apply. Its price and bonus come from the server's offer "
            "snapshot; the offer must belong to the user, be unexpired and be for `package_id`."
        ),
    )


class CoinPurchaseOfferData(BaseModel):
    offer_id: UUID
    original_price: Decimal = Field(description="Package price before the offer.")
    final_price: Decimal = Field(description="Price charged for this purchase.")
    offer_bonus_coins: int = Field(description="Extra coins credited with this purchase.")
    total_coins: int = Field(description="All coins credited once the payment is verified.")
    expires_at: datetime

    @field_serializer("original_price", "final_price", when_used="json")
    def serialize_price(self, value: Decimal) -> float:
        return float(value)


class CoinPurchaseData(BaseModel):
    purchase_id: UUID
    purchase_reference: str
    payment_status: str
    package: CoinPackageData
    razorpay_order_id: str | None = Field(
        default=None, description="Razorpay order to pass to Checkout as `order_id`.",
    )
    razorpay_key_id: str | None = Field(
        default=None, description="Public Razorpay key id to pass to Checkout as `key`.",
    )
    amount: int | None = Field(
        default=None, description="Order amount in the currency's minor unit (paise for INR).",
    )
    currency: str | None = None
    offer: CoinPurchaseOfferData | None = Field(
        default=None, description="Present when the purchase applies a personalized offer.",
    )


class CoinPurchaseResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Coin purchase initiated successfully", "data": {
            "purchase_id": "66666666-6666-4666-8666-666666666666",
            "purchase_reference": "TB-66666666666646668666666666666666",
            "payment_status": "pending", "package": _PACKAGE_EXAMPLE,
            "razorpay_order_id": "order_PZ5mXx1Hc2yQ3T", "razorpay_key_id": "rzp_test_1DP5mmOlF5G5ag",
            "amount": 4900, "currency": "INR",
        },
    }]})
    success: bool = True
    message: str
    data: CoinPurchaseData


class CoinPurchaseVerifyRequest(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"examples": [{
            "purchase_id": "66666666-6666-4666-8666-666666666666",
            "razorpay_order_id": "order_PZ5mXx1Hc2yQ3T",
            "razorpay_payment_id": "pay_PZ5nA9cH1wq2Lk",
            "razorpay_signature": "9ef4dffbfd84f1318f6739a3ce19f9d85851857ae648f114332d8401e0949a3d",
        }]},
    )
    purchase_id: UUID = Field(description="Purchase id returned by /purchase/initiate.")
    razorpay_order_id: str = Field(
        min_length=1, max_length=64, description="`razorpay_order_id` from the Checkout success response.",
    )
    razorpay_payment_id: str = Field(
        min_length=1, max_length=64, description="`razorpay_payment_id` from the Checkout success response.",
    )
    razorpay_signature: str = Field(
        min_length=1, max_length=256, description="`razorpay_signature` from the Checkout success response.",
    )


class CoinPurchaseVerifyData(BaseModel):
    purchase_id: UUID = Field(description="The verified purchase.")
    payment_status: str = Field(description="`paid` once the coins are credited.")
    coins_credited: int = Field(description="Coins this purchase added to the wallet.")
    balance_coins: int = Field(description="Wallet balance after crediting.")
    offer_bonus_coins: int = Field(default=0, description="Part of coins_credited that came from an offer.")
    personalized_offer_id: UUID | None = Field(default=None, description="Offer this purchase converted, if any.")


class CoinPurchaseVerifyResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Coin purchase confirmed", "data": {
            "purchase_id": "66666666-6666-4666-8666-666666666666",
            "payment_status": "paid", "coins_credited": 100, "balance_coins": 1020,
        },
    }]})
    success: bool = True
    message: str
    data: CoinPurchaseVerifyData
