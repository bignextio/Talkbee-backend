"""Registration bonus configuration, analytics and wallet bonus history."""

import datetime as dt
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.registration_bonus_service import CAMPAIGN_CODE_RE, normalize_app_version

MAX_BONUS_COINS = 100_000
MAX_VALIDITY_DAYS = 3650

CampaignStatus = Literal["ACTIVE", "SCHEDULED", "ENDED", "DISABLED", "EXHAUSTED"]


def _code(value: str | None) -> str | None:
    if value is None:
        return None
    code = value.strip().upper()
    if not CAMPAIGN_CODE_RE.fullmatch(code):
        raise ValueError("campaign_code must be 2-40 characters: letters, digits, '-' or '_'")
    return code


def _version(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    version = normalize_app_version(value)
    if version is None:
        raise ValueError("min_app_version must look like 1.4.0")
    return version


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


_CONFIG_EXAMPLE = {
    "campaign_code": "TEA2027",
    "name": "Tea Glass 2027",
    "enabled": True,
    "bonus_coins": 100,
    "validity_days": 30,
    "starts_at": "2027-01-01T00:00:00+05:30",
    "ends_at": "2027-01-31T00:00:00+05:30",
    "max_recipients": 10000,
    "max_total_coins": 1000000,
    "min_app_version": "1.4.0",
    "description": "Welcome to EmoTalker",
    "notification_message": "Congratulations! You received {coins} free coins.",
}


class BonusCampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [_CONFIG_EXAMPLE]})

    campaign_code: str = Field(description="Campaign code from the QR install link (utm_campaign), e.g. TEA2027. Stored uppercase.")
    name: str = Field(min_length=1, max_length=120, description="Name shown in the admin dashboard.")
    enabled: bool = Field(default=True, description="Whether new registrations attributed to this campaign receive its bonus.")
    bonus_coins: int = Field(gt=0, le=MAX_BONUS_COINS, description="Promotional coins credited to each new user.")
    validity_days: int = Field(default=30, gt=0, le=MAX_VALIDITY_DAYS, description="Days after crediting before unspent bonus coins expire.")
    starts_at: datetime | None = Field(default=None, description="Registrations from this time qualify; null means immediately.")
    ends_at: datetime | None = Field(default=None, description="Registrations before this time qualify; null means no end date.")
    max_recipients: int | None = Field(default=None, gt=0, description="Most users this campaign credits; null means unlimited.")
    max_total_coins: int | None = Field(default=None, gt=0, description="Most promotional coins this campaign credits in total; null means unlimited.")
    min_app_version: str | None = Field(default=None, description="Optional minimum app version, e.g. 1.4.0.")
    description: str = Field(min_length=1, max_length=255, description="Wallet ledger description of the bonus.")
    notification_message: str = Field(min_length=1, max_length=500, description="Message shown to the user; {coins} is replaced by the amount.")

    @field_validator("campaign_code")
    @classmethod
    def check_code(cls, value):
        return _code(value)

    @field_validator("min_app_version")
    @classmethod
    def check_version(cls, value):
        return _version(value)

    @field_validator("name", "description", "notification_message")
    @classmethod
    def check_text(cls, value):
        return _text(value)

    @model_validator(mode="after")
    def check_dates(self):
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        for value in (self.starts_at, self.ends_at):
            if value is not None and value.tzinfo is None:
                raise ValueError("starts_at and ends_at need a timezone offset")
        return self


class BonusCampaignUpdate(BaseModel):
    """Partial update. The campaign code cannot change; send null to clear an optional limit or date."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [
        {"enabled": False},
        {"bonus_coins": 150, "max_recipients": 20000, "notification_message": "You received {coins} free coins!"},
    ]})

    name: str | None = Field(default=None, min_length=1, max_length=120, description="Name shown in the admin dashboard.")
    enabled: bool | None = Field(default=None, description="Switch the bonus on or off.")
    bonus_coins: int | None = Field(default=None, gt=0, le=MAX_BONUS_COINS, description="Promotional coins credited to each new user from now on.")
    validity_days: int | None = Field(default=None, gt=0, le=MAX_VALIDITY_DAYS, description="Days before unspent bonus coins expire, for new grants.")
    starts_at: datetime | None = Field(default=None, description="Registrations from this time qualify; null clears it.")
    ends_at: datetime | None = Field(default=None, description="Registrations before this time qualify; null clears it.")
    max_recipients: int | None = Field(default=None, gt=0, description="Most users credited; null clears the limit.")
    max_total_coins: int | None = Field(default=None, gt=0, description="Most coins credited in total; null clears the limit.")
    min_app_version: str | None = Field(default=None, description="Minimum app version; null clears it.")
    description: str | None = Field(default=None, min_length=1, max_length=255, description="Wallet ledger description of the bonus.")
    notification_message: str | None = Field(default=None, min_length=1, max_length=500, description="Message shown to the user; {coins} is replaced by the amount.")

    @field_validator("min_app_version")
    @classmethod
    def check_version(cls, value):
        return _version(value)

    @field_validator("name", "description", "notification_message")
    @classmethod
    def check_text(cls, value):
        return _text(value)

    @model_validator(mode="after")
    def check_values(self):
        for name in ("name", "enabled", "bonus_coins", "validity_days", "description", "notification_message"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        for value in (self.starts_at, self.ends_at):
            if value is not None and value.tzinfo is None:
                raise ValueError("starts_at and ends_at need a timezone offset")
        return self


class BonusCampaignData(BaseModel):
    id: UUID = Field(description="Configuration ID.")
    bonus_type: str = Field(description="Bonus type; currently always registration.")
    campaign_code: str | None = Field(description="Campaign code, or null for the global default.")
    is_default: bool = Field(description="True for the global default used when no campaign applies.")
    name: str = Field(description="Name shown in the admin dashboard.")
    enabled: bool = Field(description="Whether this configuration currently credits bonuses.")
    status: CampaignStatus = Field(description="ACTIVE, SCHEDULED, ENDED, DISABLED or EXHAUSTED (a limit was reached).")
    bonus_coins: int = Field(description="Promotional coins per new user.")
    validity_days: int = Field(description="Days before unspent bonus coins expire.")
    starts_at: datetime | None = Field(description="Start of the registration window.")
    ends_at: datetime | None = Field(description="End of the registration window.")
    max_recipients: int | None = Field(description="Recipient limit, or null.")
    max_total_coins: int | None = Field(description="Total coin limit, or null.")
    min_app_version: str | None = Field(description="Minimum app version, or null.")
    description: str = Field(description="Wallet ledger description.")
    notification_message: str = Field(description="Message template shown to the user.")
    recipients_count: int = Field(description="Users credited so far.")
    coins_distributed: int = Field(description="Promotional coins credited so far.")
    remaining_recipients: int | None = Field(description="Recipients left under the limit, or null when unlimited.")
    remaining_coins: int | None = Field(description="Coins left under the limit, or null when unlimited.")
    created_at: datetime = Field(description="When the configuration was created.")
    updated_at: datetime = Field(description="When the configuration last changed.")


_CONFIG_DATA_EXAMPLE = {
    "id": "99999999-9999-4999-8999-999999999999", "bonus_type": "registration", "is_default": False,
    "status": "ACTIVE", "recipients_count": 1000, "coins_distributed": 100000,
    "remaining_recipients": 9000, "remaining_coins": 900000,
    "created_at": "2026-12-21T10:00:00Z", "updated_at": "2026-12-21T10:00:00Z",
    **_CONFIG_EXAMPLE,
}


class BonusCampaignResponse(BonusCampaignData):
    model_config = ConfigDict(json_schema_extra={"examples": [_CONFIG_DATA_EXAMPLE]})


class BonusCampaignList(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"items": [_CONFIG_DATA_EXAMPLE]}]})

    items: list[BonusCampaignData] = Field(description="Global default first, then campaigns newest first.")


class BonusDailyPoint(BaseModel):
    date: dt.date = Field(description="UTC day.")
    recipients: int = Field(description="Bonuses credited that day.")
    coins: int = Field(description="Promotional coins credited that day.")


class CampaignBonusStats(BaseModel):
    campaign_id: UUID = Field(description="Configuration ID.")
    campaign_code: str | None = Field(description="Campaign code, or null for the global default.")
    name: str = Field(description="Configuration name.")
    is_default: bool = Field(description="True for the global default.")
    recipients: int = Field(description="Users credited in the period.")
    coins_distributed: int = Field(description="Promotional coins credited in the period.")
    coins_spent: int = Field(description="Of those, coins already spent on calls.")
    coins_expired: int = Field(description="Of those, coins that expired unspent.")
    coins_outstanding: int = Field(description="Of those, coins still spendable.")
    paying_users: int = Field(description="Recipients with at least one paid coin purchase after their bonus.")
    revenue_inr: Decimal = Field(description="Paid coin purchases by recipients after their bonus, in rupees.")
    remaining_recipients: int | None = Field(description="Recipients left under the limit now, or null when unlimited.")
    remaining_coins: int | None = Field(description="Coins left under the limit now, or null when unlimited.")


class BonusAnalyticsData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "date_from": None, "date_to": None,
        "total_bonuses": 1500, "total_coins_credited": 150000, "recipients": 1500,
        "coins_spent": 90000, "coins_expired": 20000, "coins_outstanding": 40000,
        "paying_users": 225, "revenue_inr": "45000.00",
        "by_campaign": [{
            "campaign_id": "99999999-9999-4999-8999-999999999999", "campaign_code": "TEA2027",
            "name": "Tea Glass 2027", "is_default": False, "recipients": 1000, "coins_distributed": 100000,
            "coins_spent": 60000, "coins_expired": 15000, "coins_outstanding": 25000,
            "paying_users": 150, "revenue_inr": "30000.00", "remaining_recipients": 9000, "remaining_coins": None,
        }],
        "daily": [{"date": "2027-01-02", "recipients": 40, "coins": 4000}],
    }]})

    date_from: datetime | None = Field(description="Start of the period (bonus credit time), if given.")
    date_to: datetime | None = Field(description="End of the period, if given.")
    total_bonuses: int = Field(description="Registration bonuses credited.")
    total_coins_credited: int = Field(description="Promotional coins credited.")
    recipients: int = Field(description="Distinct users credited.")
    coins_spent: int = Field(description="Credited coins already spent.")
    coins_expired: int = Field(description="Credited coins that expired unspent.")
    coins_outstanding: int = Field(description="Credited coins still spendable.")
    paying_users: int = Field(description="Recipients who later made a paid coin purchase.")
    revenue_inr: Decimal = Field(description="Revenue from recipients' paid purchases after their bonus.")
    by_campaign: list[CampaignBonusStats] = Field(description="Per configuration, most recipients first.")
    daily: list[BonusDailyPoint] = Field(description="Credits per UTC day in the period (last 30 days if no period).")


class CampaignBonusAnalyticsData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "campaign": BonusAnalyticsData.model_config["json_schema_extra"]["examples"][0]["by_campaign"][0],
        "date_from": None, "date_to": None,
        "daily": [{"date": "2027-01-02", "recipients": 40, "coins": 4000}],
    }]})

    campaign: CampaignBonusStats = Field(description="Totals for this configuration in the period.")
    date_from: datetime | None = Field(description="Start of the period, if given.")
    date_to: datetime | None = Field(description="End of the period, if given.")
    daily: list[BonusDailyPoint] = Field(description="Credits per UTC day in the period (last 30 days if no period).")


class BonusHistoryItem(BaseModel):
    id: UUID = Field(description="Bonus grant ID.")
    bonus_type: Literal["REGISTRATION_BONUS"] = Field(description="Kind of bonus.")
    transaction_type: Literal["registration_bonus"] = Field(description="Wallet ledger type of the credit.")
    wallet_transaction_id: UUID = Field(description="Wallet ledger entry of the credit.")
    status: Literal["SUCCESS"] = Field(description="Credit status; only successful credits are listed.")
    coins: int = Field(description="Promotional coins credited.")
    coins_remaining: int = Field(description="Coins still spendable.")
    coins_used: int = Field(description="Coins spent on calls.")
    coins_expired: int = Field(description="Coins that expired unspent.")
    grant_status: Literal["ACTIVE", "USED", "EXPIRED"] = Field(description="ACTIVE while coins remain and have not expired.")
    expires_at: datetime = Field(description="When unspent coins expire.")
    description: str = Field(description="Bonus description.")
    message: str = Field(description="Message shown to the user.")
    campaign_code: str | None = Field(description="Campaign that paid the bonus, or null for the global default.")
    created_at: datetime = Field(description="When the bonus was credited.")


class BonusHistoryData(BaseModel):
    items: list[BonusHistoryItem] = Field(description="Bonuses, newest first.")
    total: int = Field(description="Number of bonuses.")


class BonusHistoryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"items": [{
        "id": "77777777-7777-4777-8777-777777777777", "bonus_type": "REGISTRATION_BONUS",
        "transaction_type": "registration_bonus", "wallet_transaction_id": "88888888-8888-4888-8888-888888888888",
        "status": "SUCCESS", "coins": 100, "coins_remaining": 60, "coins_used": 40, "coins_expired": 0,
        "grant_status": "ACTIVE", "expires_at": "2027-01-20T10:00:00Z", "description": "Welcome to EmoTalker",
        "message": "Welcome to EmoTalker! You've received 100 FREE coins for joining us.",
        "campaign_code": "TEA2027", "created_at": "2026-12-21T10:00:00Z",
    }], "total": 1}}]})

    success: bool = True
    data: BonusHistoryData
