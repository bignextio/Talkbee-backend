"""Admin API contract for marketing referral campaigns (/api/v1/admin/marketing/campaigns)."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.marketing_campaign import SLUG_PATTERN, UTM_PATTERN
from app.schemas.registration_bonus import MAX_BONUS_COINS, MAX_VALIDITY_DAYS, _text, _version

CampaignType = Literal["qr_marketing", "influencer", "social_media", "college", "affiliate", "offline", "other"]
CampaignStatus = Literal["draft", "active", "paused", "completed", "archived"]
RecipientMode = Literal["designated_account", "beneficiary_account", "none"]
QualificationEvent = Literal["registration", "first_purchase", "paid_call", "paid_call_purchased_coins"]

MAX_REWARD_COINS = 100_000


def _aware(value: datetime | None, name: str) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return value


def _strip(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


# Columns that hold a value in the database: sending null for them is refused.
_NOT_NULL = {
    "campaign_type", "timezone", "reward_recipient_mode", "reward_type", "referrer_reward_enabled",
    "referrer_reward_coins", "friend_reward_enabled", "friend_reward_coins", "use_global_qualification",
    "qualification_event", "min_call_seconds", "qualification_window_days", "claim_window_hours",
    "minimum_beneficiary_account_age_days", "fraud_checks_enabled", "hold_all_for_review", "signup_bonus_enabled",
    "name", "slug", "signup_bonus",
}


class SignupBonusInput(BaseModel):
    """Promo coins credited to every new user from this campaign at sign-up."""
    model_config = ConfigDict(extra="forbid")

    bonus_coins: int | None = Field(default=None, gt=0, le=MAX_BONUS_COINS, description="Promo coins per new user.")
    validity_days: int | None = Field(default=None, gt=0, le=MAX_VALIDITY_DAYS, description="Days before unspent bonus coins expire.")
    max_recipients: int | None = Field(default=None, gt=0, description="Most users credited; null means unlimited.")
    max_total_coins: int | None = Field(default=None, gt=0, description="Most promo coins in total; null means unlimited.")
    min_app_version: str | None = Field(default=None, description="Optional minimum app version, e.g. 1.4.0.")
    description: str | None = Field(default=None, max_length=255, description="Wallet ledger description.")
    notification_message: str | None = Field(default=None, max_length=500, description="Message to the user; {coins} is replaced by the amount.")

    @field_validator("min_app_version")
    @classmethod
    def check_version(cls, value):
        return _version(value)

    @field_validator("description", "notification_message")
    @classmethod
    def check_text(cls, value):
        return _text(value) if value is not None else None


class _CampaignFields(BaseModel):
    """Settings shared by create and update. All optional here; create adds requirements."""
    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, max_length=500, description="Optional description shown to admins.")
    campaign_type: CampaignType | None = Field(default=None, description="qr_marketing, influencer, social_media, college, affiliate, offline or other. Sets default UTM tags.")
    starts_at: datetime | None = Field(default=None, description="Referrals are accepted from this time; null means on activation.")
    ends_at: datetime | None = Field(default=None, description="No new referrals after this time; null means no end date.")
    timezone: str | None = Field(default=None, max_length=64, description="IANA timezone for daily limits and reports, e.g. Asia/Kolkata.")
    internal_notes: str | None = Field(default=None, max_length=5000, description="Shown only to admins.")
    utm_source: str | None = Field(default=None, max_length=100, pattern=UTM_PATTERN, description="utm_source added to the campaign's links; defaults by campaign type.")
    utm_medium: str | None = Field(default=None, max_length=100, pattern=UTM_PATTERN, description="utm_medium added to the campaign's links; defaults by campaign type.")
    utm_campaign: str | None = Field(default=None, max_length=100, pattern=UTM_PATTERN, description="utm_campaign added to the campaign's links; defaults to the slug.")

    reward_recipient_mode: RecipientMode | None = Field(
        default=None,
        description=(
            "Who receives the referrer reward: designated_account (a company or partner account), "
            "beneficiary_account (e.g. an influencer's own account) or none (only the new user is rewarded)."
        ),
    )
    beneficiary_user_id: UUID | None = Field(default=None, description="App user who receives the referrer reward.")
    reward_type: Literal["fixed_coins"] | None = Field(default=None, description="How rewards are paid. Only fixed_coins today.")
    referrer_reward_enabled: bool | None = Field(default=None, description="Whether the reward account earns coins for each qualified referral.")
    referrer_reward_coins: int | None = Field(default=None, ge=0, le=MAX_REWARD_COINS, description="Coins credited to the reward account per qualified referral.")
    friend_reward_enabled: bool | None = Field(default=None, description="Whether the new user earns coins when their referral qualifies.")
    friend_reward_coins: int | None = Field(default=None, ge=0, le=MAX_REWARD_COINS, description="Coins credited to the new user when their referral qualifies.")

    use_global_qualification: bool | None = Field(
        default=None, description="Copy the organic program's qualification rule at sign-up instead of the values below.",
    )
    qualification_event: QualificationEvent | None = Field(default=None, description="When a referral qualifies: registration, first_purchase, paid_call or paid_call_purchased_coins.")
    min_call_seconds: int | None = Field(default=None, ge=0, le=3600, description="Paid-call rules: shortest call that counts, in seconds.")
    qualification_window_days: int | None = Field(default=None, gt=0, le=365, description="Days after sign-up the referral has to qualify before it expires.")
    claim_window_hours: int | None = Field(default=None, gt=0, le=720, description="Hours after account creation a campaign code can still be applied.")
    minimum_beneficiary_account_age_days: int | None = Field(default=None, ge=0, le=3650, description="Minimum age of the reward account, checked on activation and at each referral.")
    min_purchase_coins: int | None = Field(default=None, gt=0, description="first_purchase: smallest purchase that counts.")
    min_purchased_coins_spent: int | None = Field(default=None, gt=0, description="paid_call_purchased_coins: purchased coins the call must use.")

    fraud_checks_enabled: bool | None = Field(default=None, description="Network and review checks. Platform IP checks always run.")
    max_lifetime_referrals: int | None = Field(default=None, gt=0, description="Most referrals the campaign accepts in total; null means unlimited.")
    max_daily_referrals: int | None = Field(default=None, gt=0, description="Most referrals accepted per day in the campaign timezone; null means unlimited.")
    max_network_signups_per_day: int | None = Field(default=None, gt=0, description="Referrals from one network per day before the rest are held for review.")
    manual_review_threshold_per_day: int | None = Field(default=None, gt=0, description="Referrals past this count per day are held for review.")
    hold_all_for_review: bool | None = Field(default=None, description="Hold every qualified referral for manual approval before paying.")

    signup_bonus_enabled: bool | None = Field(default=None, description="Pay the sign-up bonus while the campaign is active.")
    signup_bonus: SignupBonusInput | None = Field(default=None, description="Optional sign-up bonus settings; created on first use.")

    @field_validator("description", "internal_notes", "utm_source", "utm_medium", "utm_campaign", mode="before")
    @classmethod
    def strip_text(cls, value):
        return _strip(value)

    @model_validator(mode="after")
    def check_values(self):
        _aware(self.starts_at, "starts_at")
        _aware(self.ends_at, "ends_at")
        for name in self.model_fields_set & _NOT_NULL:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


_CREATE_EXAMPLE = {
    "name": "Tea Cup QR - Chennai", "slug": "tea-cup-chennai", "campaign_type": "qr_marketing",
    "reward_recipient_mode": "designated_account", "beneficiary_user_id": "22222222-2222-4222-8222-222222222222",
    "referrer_reward_enabled": True, "referrer_reward_coins": 100, "friend_reward_enabled": True,
    "friend_reward_coins": 50, "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60,
}


class MarketingCampaignCreate(_CampaignFields):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [_CREATE_EXAMPLE]})

    name: str = Field(min_length=1, max_length=120, description="Campaign name shown to admins.")
    slug: str = Field(pattern=SLUG_PATTERN, description="Lowercase id used in links and reports, e.g. tea-cup-chennai.")
    campaign_type: CampaignType = Field(default="other", description="qr_marketing, influencer, social_media, college, affiliate, offline or other. Sets default UTM tags.")
    referral_code: str | None = Field(
        default=None, max_length=40,
        description="Optional custom code (3-40 letters, digits, '-' or '_'). Generated from the slug when omitted.",
    )

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return _strip(value)

    @field_validator("slug", mode="before")
    @classmethod
    def lower_slug(cls, value):
        return value.strip().lower() if isinstance(value, str) else value




class MarketingCampaignUpdate(_CampaignFields):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"friend_reward_coins": 75}]})

    name: str | None = Field(default=None, min_length=1, max_length=120, description="Campaign name shown to admins.")
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN, description="Can change only while the campaign is a draft.")


class CodeChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"referral_code": "TEACUP2028"}]})
    referral_code: str | None = Field(default=None, max_length=40, description="New code; generated when omitted.")


class CodeAvailability(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"code": "TEACUP2027", "available": False, "reason": "taken"}]})
    code: str
    available: bool
    reason: Literal["missing", "format", "looks_like_user_code", "same_as_current", "taken"] | None = Field(default=None, description="Why the expense is voided; kept in the audit log.")


class BatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "name": "Chennai batch 1", "utm_content": "chennai-batch-1", "distribution_location": "T Nagar tea stalls",
        "quantity_distributed": 5000,
    }]})
    name: str = Field(min_length=1, max_length=120, description="Campaign name shown to admins.")
    utm_content: str = Field(max_length=100, pattern=UTM_PATTERN, description="Printed in the batch's link; cannot change later.")
    distribution_location: str | None = Field(default=None, max_length=200, description="Where the batch was distributed, e.g. T Nagar tea stalls.")
    quantity_distributed: int | None = Field(default=None, ge=0, description="How many QR codes or items were handed out.")
    notes: str | None = Field(default=None, max_length=500, description="Optional internal notes.")

    @field_validator("name", "utm_content", "distribution_location", "notes", mode="before")
    @classmethod
    def strip_text(cls, value):
        return _strip(value)


class BatchUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"quantity_distributed": 6000}]})
    name: str | None = Field(default=None, min_length=1, max_length=120, description="Campaign name shown to admins.")
    distribution_location: str | None = Field(default=None, max_length=200, description="Where the batch was distributed, e.g. T Nagar tea stalls.")
    quantity_distributed: int | None = Field(default=None, ge=0, description="How many QR codes or items were handed out.")
    notes: str | None = Field(default=None, max_length=500, description="Optional internal notes.")

    @field_validator("name", "distribution_location", "notes", mode="before")
    @classmethod
    def strip_text(cls, value):
        return _strip(value)

    @model_validator(mode="after")
    def check_name(self):
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        return self


class ExpenseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "amount": "12500.00", "incurred_on": "2026-12-20", "category": "printing", "description": "5,000 printed tea cups",
    }]})
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2, description="Rupees.")
    incurred_on: date = Field(description="Date the money was spent.")
    category: str | None = Field(default=None, max_length=40, description="Optional category, e.g. printing or influencer_fee.")
    description: str = Field(min_length=1, max_length=255, description="Optional description shown to admins.")

    @field_validator("category", "description", mode="before")
    @classmethod
    def strip_text(cls, value):
        return _strip(value)


class ExpenseVoidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"reason": "Entered twice"}]})
    reason: str = Field(min_length=3, max_length=255, description="Why the expense is voided; kept in the audit log.")


# --- responses ---------------------------------------------------------------------

_ID = "44444444-4444-4444-8444-444444444444"
_BATCH_EXAMPLE = {
    "id": "55555555-5555-4555-8555-555555555555", "name": "Chennai batch 1", "utm_content": "chennai-batch-1",
    "distribution_location": "T Nagar tea stalls", "quantity_distributed": 5000, "notes": None,
    "created_at": "2026-12-20T10:00:00Z",
    "link": "https://emotalker.app/go/ref/TEACUP7K3Q?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup-chennai&utm_content=chennai-batch-1",
}
_EXPENSE_EXAMPLE = {
    "id": "66666666-6666-4666-8666-666666666666", "amount": "12500.00", "incurred_on": "2026-12-20",
    "category": "printing", "description": "5,000 printed tea cups", "voided_at": None, "void_reason": None,
    "created_at": "2026-12-20T10:00:00Z",
}
_CAMPAIGN_EXAMPLE = {
    "id": _ID, "name": "Tea Cup QR - Chennai", "slug": "tea-cup-chennai", "description": None,
    "campaign_type": "qr_marketing", "status": "active", "accepting_referrals": True, "referral_code": "TEACUP7K3Q",
    "link": "https://emotalker.app/go/ref/TEACUP7K3Q?utm_source=qr_code&utm_medium=qr&utm_campaign=tea-cup-chennai",
    "code_history": [{"code": "TEACUP7K3Q", "is_active": True, "created_at": "2026-12-20T10:00:00Z", "retired_at": None}],
    "code_change_allowed": False, "starts_at": None, "ends_at": None, "timezone": "Asia/Kolkata", "internal_notes": None,
    "utm_source": "qr_code", "utm_medium": "qr", "utm_campaign": "tea-cup-chennai",
    "reward_recipient_mode": "designated_account", "beneficiary_user_id": "22222222-2222-4222-8222-222222222222",
    "beneficiary": {"user_id": "22222222-2222-4222-8222-222222222222", "name": "EmoTalker Marketing",
                    "email": "marketing@example.com", "is_active": True},
    "reward_type": "fixed_coins", "referrer_reward_enabled": True, "referrer_reward_coins": 100,
    "friend_reward_enabled": True, "friend_reward_coins": 50, "use_global_qualification": False,
    "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60, "qualification_window_days": 30,
    "claim_window_hours": 24, "minimum_beneficiary_account_age_days": 0, "min_purchase_coins": None,
    "min_purchased_coins_spent": None, "fraud_checks_enabled": True, "max_lifetime_referrals": 10000,
    "max_daily_referrals": 500, "max_network_signups_per_day": 5, "manual_review_threshold_per_day": None,
    "hold_all_for_review": False, "signup_bonus_enabled": False, "signup_bonus": None,
    "batches": [_BATCH_EXAMPLE], "expenses": [_EXPENSE_EXAMPLE], "activated_at": "2026-12-20T10:05:00Z",
    "archived_at": None, "created_at": "2026-12-20T10:00:00Z", "updated_at": "2026-12-20T10:05:00Z",
}
_LIST_EXAMPLE = {"items": [{
    "id": _ID, "name": "Tea Cup QR - Chennai", "slug": "tea-cup-chennai", "campaign_type": "qr_marketing",
    "status": "active", "referral_code": "TEACUP7K3Q", "accepting_referrals": True, "starts_at": None, "ends_at": None,
    "referrer_reward_coins": 100, "friend_reward_coins": 50, "clicks": 1200, "first_opens": 310, "registrations": 140,
    "qualified_referrals": 38, "pending_reviews": 2, "reward_coins_distributed": 5700,
    "created_at": "2026-12-20T10:00:00Z",
}], "total": 1, "page": 1, "limit": 25}
_ANALYTICS_EXAMPLE = {
    "campaign_id": _ID, "date_from": None, "date_to": None,
    "observed": {
        "link_clicks": 1200, "first_opens": 310, "registrations": 140, "referrals_accepted": 132,
        "first_purchases": 41, "paying_users": 41, "purchases": 55, "paid_calls": 96, "users_with_paid_call": 39,
        "qualified_referrals": 38, "pending_reviews": 2, "approved_referrals": 36, "rejected_referrals": 3,
        "expired_referrals": 10, "in_progress_referrals": 81, "referrer_coins_distributed": 3600,
        "friend_coins_distributed": 1800, "signup_bonus_coins_distributed": 0, "total_coins_distributed": 5400,
        "gross_purchase_revenue": "20450.00", "campaign_expenses": "12500.00",
    },
    "estimated": {"unique_clicks": 940, "attributable_host_payouts": "6100.00", "net_contribution": "1850.00", "roi": "0.1480"},
    "funnel": [{"step": "link_clicks", "count": 1200}, {"step": "first_opens", "count": 310},
               {"step": "registrations", "count": 140}, {"step": "first_purchases", "count": 41},
               {"step": "paid_calls", "count": 39}, {"step": "qualified_referrals", "count": 38}],
    "daily": [{"date": "2026-12-20", "link_clicks": 400, "first_opens": 96, "registrations": 41}],
    "breakdown": None,
    "definitions": {"link_clicks": "Opens of the campaign link recorded by the link service."},
}
_EVENTS_EXAMPLE = {"items": [{
    "id": "77777777-7777-4777-8777-777777777777", "event_type": "link_opened", "referral_code": "TEACUP7K3Q",
    "referral_id": None, "user_id": None, "batch_id": "55555555-5555-4555-8555-555555555555", "utm_source": "qr_code",
    "utm_medium": "qr", "utm_campaign": "tea-cup-chennai", "utm_content": "chennai-batch-1",
    "click_source": "direct", "referrer_host": None, "device": "android", "country": "IN",
    "region": "Tamil Nadu", "city": "Chennai", "created_at": "2026-12-20T11:00:00Z",
}], "total": 1, "page": 1, "limit": 50}



class UserBrief(BaseModel):
    user_id: UUID
    name: str | None
    email: str | None
    is_active: bool


class CodeHistoryItem(BaseModel):
    code: str
    is_active: bool
    created_at: datetime
    retired_at: datetime | None


class BatchData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_BATCH_EXAMPLE]})
    id: UUID
    name: str
    utm_content: str
    distribution_location: str | None
    quantity_distributed: int | None
    notes: str | None
    created_at: datetime
    link: str | None = Field(description="Campaign link with this batch's utm_content, for its QR code.")


class ExpenseData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_EXPENSE_EXAMPLE]})
    id: UUID
    amount: Decimal
    incurred_on: date
    category: str | None
    description: str
    voided_at: datetime | None
    void_reason: str | None
    created_at: datetime


class SignupBonusData(BaseModel):
    id: UUID
    campaign_code: str | None
    paying: bool = Field(description="True while the bonus is enabled and the campaign is active.")
    bonus_coins: int
    validity_days: int
    max_recipients: int | None
    max_total_coins: int | None
    min_app_version: str | None
    description: str
    notification_message: str
    recipients_count: int
    coins_distributed: int


class MarketingCampaignData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_CAMPAIGN_EXAMPLE]})
    id: UUID
    name: str
    slug: str
    description: str | None
    campaign_type: CampaignType
    status: CampaignStatus
    accepting_referrals: bool = Field(description="Active, inside its dates and holding a live code.")
    referral_code: str | None
    link: str | None = Field(description="Share link with the campaign's UTM tags. Encode it in the QR code.")
    code_history: list[CodeHistoryItem]
    code_change_allowed: bool
    starts_at: datetime | None
    ends_at: datetime | None
    timezone: str
    internal_notes: str | None
    utm_source: str | None
    utm_medium: str | None
    utm_campaign: str | None
    reward_recipient_mode: RecipientMode
    beneficiary_user_id: UUID | None
    beneficiary: UserBrief | None
    reward_type: str
    referrer_reward_enabled: bool
    referrer_reward_coins: int
    friend_reward_enabled: bool
    friend_reward_coins: int
    use_global_qualification: bool
    qualification_event: QualificationEvent
    min_call_seconds: int
    qualification_window_days: int
    claim_window_hours: int
    minimum_beneficiary_account_age_days: int
    min_purchase_coins: int | None
    min_purchased_coins_spent: int | None
    fraud_checks_enabled: bool
    max_lifetime_referrals: int | None
    max_daily_referrals: int | None
    max_network_signups_per_day: int | None
    manual_review_threshold_per_day: int | None
    hold_all_for_review: bool
    signup_bonus_enabled: bool
    signup_bonus: SignupBonusData | None
    batches: list[BatchData]
    expenses: list[ExpenseData]
    activated_at: datetime | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class MarketingCampaignListItem(BaseModel):
    id: UUID
    name: str
    slug: str
    campaign_type: CampaignType
    status: CampaignStatus
    referral_code: str | None
    accepting_referrals: bool
    starts_at: datetime | None
    ends_at: datetime | None
    referrer_reward_coins: int
    friend_reward_coins: int
    clicks: int
    first_opens: int
    registrations: int
    qualified_referrals: int
    pending_reviews: int
    reward_coins_distributed: int
    created_at: datetime


class MarketingCampaignList(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_LIST_EXAMPLE]})
    items: list[MarketingCampaignListItem]
    total: int
    page: int
    limit: int


class AnalyticsObserved(BaseModel):
    link_clicks: int
    first_opens: int
    registrations: int
    referrals_accepted: int
    first_purchases: int
    paying_users: int
    purchases: int
    paid_calls: int
    users_with_paid_call: int
    qualified_referrals: int
    pending_reviews: int
    approved_referrals: int
    rejected_referrals: int
    expired_referrals: int
    in_progress_referrals: int
    referrer_coins_distributed: int
    friend_coins_distributed: int
    signup_bonus_coins_distributed: int
    total_coins_distributed: int
    gross_purchase_revenue: Decimal
    campaign_expenses: Decimal


class AnalyticsEstimated(BaseModel):
    unique_clicks: int
    attributable_host_payouts: Decimal
    net_contribution: Decimal
    roi: Decimal | None


class FunnelStep(BaseModel):
    step: str
    count: int


class DailyPoint(BaseModel):
    date: date
    link_clicks: int
    first_opens: int
    registrations: int


class BreakdownRow(BaseModel):
    key: str | None
    label: str
    link_clicks: int
    unique_clicks_estimated: int
    first_opens: int
    registrations: int
    paying_users: int
    gross_purchase_revenue: Decimal
    qualified_referrals: int


class CampaignAnalytics(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_ANALYTICS_EXAMPLE]})
    campaign_id: UUID
    date_from: datetime | None
    date_to: datetime | None
    observed: AnalyticsObserved = Field(description="Counted from recorded events and ledger rows.")
    estimated: AnalyticsEstimated = Field(description="Derived figures; see definitions.")
    funnel: list[FunnelStep]
    daily: list[DailyPoint]
    breakdown: list[BreakdownRow] | None
    definitions: dict[str, str]


class CampaignEvent(BaseModel):
    id: UUID
    event_type: str
    referral_code: str | None
    referral_id: UUID | None
    user_id: UUID | None
    batch_id: UUID | None
    utm_source: str | None
    utm_medium: str | None
    utm_campaign: str | None
    utm_content: str | None
    click_source: str | None = Field(default=None, description="Link clicks: where the visitor came from.")
    referrer_host: str | None = Field(default=None, description="Link clicks: referring website host, if any.")
    device: str | None = Field(default=None, description="Link clicks: android, ios, desktop or other.")
    country: str | None = Field(default=None, description="Link clicks: ISO country code (approximate).")
    region: str | None = Field(default=None, description="Link clicks: region or state (approximate).")
    city: str | None = Field(default=None, description="Link clicks: city (approximate), when known.")
    created_at: datetime


class CampaignEventList(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [_EVENTS_EXAMPLE]})
    items: list[CampaignEvent]
    total: int
    page: int
    limit: int
