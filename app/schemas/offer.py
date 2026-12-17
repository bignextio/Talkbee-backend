"""Personalized offer API schemas (user and admin)."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.models.promotional_offer import OFFER_RULES, OFFER_STATUSES


def _money(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


# --- user ------------------------------------------------------------------------


class OfferPackageData(BaseModel):
    id: UUID
    name: str = Field(description="Package name when the offer was generated.")
    coin_amount: int
    bonus_coins: int = Field(description="Bonus that comes with the package itself.")


class PersonalizedOfferData(BaseModel):
    id: UUID
    title: str = Field(description="Localized with Accept-Language.")
    description: str
    offer_type: str = Field(description="`bonus`, `discount` or `bonus_discount`.")
    target_rule: str
    status: str
    package: OfferPackageData
    currency: str
    original_price: Decimal
    discounted_price: Decimal | None = Field(description="Null when the offer adds coins without a discount.")
    final_price: Decimal = Field(description="Price the user pays for this offer.")
    discount_percentage: Decimal
    bonus_percentage: Decimal = Field(description="Offer bonus as a percentage of the package's coins.")
    bonus_coins: int = Field(description="Extra coins from this offer, on top of the package.")
    total_coins: int = Field(description="Package coins + package bonus + offer bonus.")
    generated_at: datetime
    expires_at: datetime = Field(description="UTC. The backend rejects purchases after this time.")
    server_time: datetime = Field(description="Backend UTC time of this response; use it to correct the countdown.")
    seconds_remaining: int = Field(description="Whole seconds until expires_at at server_time (0 when expired).")
    viewed_at: datetime | None = None
    clicked_at: datetime | None = None
    converted_at: datetime | None = None
    dismissed_at: datetime | None = None
    expired_at: datetime | None = None
    purchase_id: UUID | None = None

    @field_serializer("original_price", "discounted_price", "final_price", "discount_percentage",
                      "bonus_percentage", when_used="json")
    def _serialize_money(self, value):
        return _money(value)


_OFFER_EXAMPLE = {
    "id": "77777777-7777-4777-8777-777777777777",
    "title": "Running low on coins?",
    "description": "Recharge Starter now and get 20% extra coins (+20 bonus).",
    "offer_type": "bonus", "target_rule": "low_balance", "status": "active",
    "package": {"id": "55555555-5555-4555-8555-555555555555", "name": "Starter", "coin_amount": 100,
                "bonus_coins": 0},
    "currency": "INR", "original_price": 49.0, "discounted_price": None, "final_price": 49.0,
    "discount_percentage": 0.0, "bonus_percentage": 20.0, "bonus_coins": 20, "total_coins": 120,
    "generated_at": "2026-12-16T09:00:00Z", "expires_at": "2026-12-16T10:00:00Z",
    "server_time": "2026-12-16T09:00:18Z", "seconds_remaining": 3582,
    "viewed_at": None, "clicked_at": None, "converted_at": None, "dismissed_at": None,
    "expired_at": None, "purchase_id": None,
}


class PersonalizedOfferListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Offers retrieved successfully", "data": [_OFFER_EXAMPLE],
    }]})
    success: bool = True
    message: str
    data: list[PersonalizedOfferData]


class PersonalizedOfferResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Offer retrieved successfully", "data": _OFFER_EXAMPLE,
    }]})
    success: bool = True
    message: str
    data: PersonalizedOfferData


class PersonalizedOfferPage(BaseModel):
    items: list[PersonalizedOfferData]
    total: int
    page: int
    limit: int


class PersonalizedOfferHistoryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Offer history retrieved successfully",
        "data": {"items": [{**_OFFER_EXAMPLE, "status": "expired", "seconds_remaining": 0,
                            "expired_at": "2026-12-16T10:00:00Z"}], "total": 1, "page": 1, "limit": 20},
    }]})
    success: bool = True
    message: str
    data: PersonalizedOfferPage


# --- admin -----------------------------------------------------------------------


class OfferSettingsData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    is_enabled: bool
    max_offers_per_user_per_day: int
    max_active_offers_per_user: int
    max_conversions_per_user_per_30_days: int
    max_bonus_coins: int
    max_discount_percentage: Decimal
    min_final_price: Decimal
    min_calls_for_eligibility: int
    generation_interval_minutes: int
    last_generation_started_at: datetime | None
    last_generation_completed_at: datetime | None

    @field_serializer("max_discount_percentage", "min_final_price", when_used="json")
    def _serialize_money(self, value):
        return _money(value)


class OfferSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "max_offers_per_user_per_day": 2, "max_bonus_coins": 1500, "generation_interval_minutes": 60,
    }]})

    is_enabled: bool | None = None
    max_offers_per_user_per_day: int | None = Field(default=None, ge=0, le=50)
    max_active_offers_per_user: int | None = Field(default=None, ge=1, le=10)
    max_conversions_per_user_per_30_days: int | None = Field(default=None, ge=0, le=100)
    max_bonus_coins: int | None = Field(default=None, ge=1, le=1_000_000)
    max_discount_percentage: Decimal | None = Field(default=None, ge=0, le=90, decimal_places=2)
    min_final_price: Decimal | None = Field(default=None, gt=0, le=100_000, decimal_places=2)
    min_calls_for_eligibility: int | None = Field(default=None, ge=0, le=1000)
    generation_interval_minutes: int | None = Field(default=None, ge=5, le=10080)


class OfferRuleData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rule_key: str
    is_enabled: bool
    priority: int
    bonus_percentage: Decimal
    discount_percentage: Decimal
    max_bonus_coins: int | None
    validity_minutes: int
    cooldown_hours: int
    eligible_package_ids: list[UUID] | None
    thresholds: dict
    title_template: str | None
    description_template: str | None
    updated_at: datetime

    @field_serializer("bonus_percentage", "discount_percentage", when_used="json")
    def _serialize_money(self, value):
        return _money(value)


class OfferRuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "bonus_percentage": 25, "validity_minutes": 360, "cooldown_hours": 48,
        "thresholds": {"min_consumed_ratio": 0.75},
    }]})

    is_enabled: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=1000)
    bonus_percentage: Decimal | None = Field(default=None, ge=0, le=200, decimal_places=2)
    discount_percentage: Decimal | None = Field(default=None, ge=0, le=90, decimal_places=2)
    max_bonus_coins: int | None = Field(default=None, ge=1, le=1_000_000)
    clear_max_bonus_coins: bool = Field(default=False, description="Set true to remove the rule's own bonus cap.")
    validity_minutes: int | None = Field(default=None, ge=5, le=43200, description="5 minutes to 30 days.")
    cooldown_hours: int | None = Field(default=None, ge=0, le=8760)
    eligible_package_ids: list[UUID] | None = Field(
        default=None, description="Packages this rule may recommend. Send [] to allow every active package.",
    )
    thresholds: dict | None = Field(default=None, description="Partial update; unknown keys are rejected.")
    title_template: str | None = Field(default=None, max_length=150)
    description_template: str | None = Field(default=None, max_length=500)
    clear_templates: bool = Field(default=False, description="Set true to go back to the localized default text.")


class PromotionalOfferData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    description: str
    offer_type: str
    package_id: UUID
    original_price: Decimal
    discounted_price: Decimal | None
    bonus_coins: int
    discount_percentage: Decimal
    target_rule: str
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @field_serializer("original_price", "discounted_price", "discount_percentage", when_used="json")
    def _serialize_money(self, value):
        return _money(value)


class PromotionalOfferUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"is_active": False}]})
    is_active: bool = Field(description="False stops new offers for this campaign and cancels its open offers.")


class AdminUserOfferData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    promotional_offer_id: UUID
    package_id: UUID
    target_rule: str
    offer_title: str
    status: str
    original_price: Decimal
    discounted_price: Decimal | None
    bonus_coins: int
    total_coins: int
    generated_at: datetime
    expires_at: datetime
    viewed_at: datetime | None
    clicked_at: datetime | None
    converted_at: datetime | None
    dismissed_at: datetime | None
    expired_at: datetime | None
    purchase_id: UUID | None

    @field_serializer("original_price", "discounted_price", when_used="json")
    def _serialize_money(self, value):
        return _money(value)


class AdminUserOfferPage(BaseModel):
    items: list[AdminUserOfferData]
    total: int
    page: int
    limit: int


class OfferEventData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_type: str
    actor: str
    details: dict
    created_at: datetime


class OfferRuleAnalytics(BaseModel):
    rule_key: str
    generated: int
    viewed: int
    clicked: int
    converted: int
    expired: int
    dismissed: int
    click_through_rate: float
    conversion_rate: float
    revenue: float
    promotional_coins: int


class OfferAnalyticsData(BaseModel):
    date_from: datetime | None
    date_to: datetime | None
    total_generated: int
    active: int
    viewed: int
    clicked: int
    converted: int
    expired: int
    dismissed: int
    cancelled: int
    click_through_rate: float = Field(description="clicked / viewed.")
    conversion_rate: float = Field(description="converted / viewed.")
    generated_conversion_rate: float = Field(description="converted / generated.")
    promotional_coins_distributed: int = Field(description="Offer bonus coins credited by paid offer purchases.")
    revenue: float = Field(description="Amount paid for offer purchases.")
    discount_given: float = Field(description="Original price minus paid price over offer purchases.")
    rules: list[OfferRuleAnalytics] = Field(description="Per rule, most conversions first.")


class OfferRuleMatchData(BaseModel):
    rule_key: str
    package_id: UUID
    package_name: str
    variant: str | None
    reason: dict


class OfferUserPreviewData(BaseModel):
    profile: dict
    matching_rules: list[OfferRuleMatchData]


class OfferGenerationData(BaseModel):
    generated: bool
    skipped_reason: str | None
    matching_rules: list[str]
    offer: AdminUserOfferData | None


class OfferQuery(BaseModel):
    """Shared validation for admin list filters."""

    status: str | None = None
    target_rule: str | None = None

    @field_validator("status")
    @classmethod
    def _status(cls, value):
        if value is not None and value not in OFFER_STATUSES:
            raise ValueError(f"status must be one of {', '.join(OFFER_STATUSES)}")
        return value

    @field_validator("target_rule")
    @classmethod
    def _rule(cls, value):
        if value is not None and value not in OFFER_RULES:
            raise ValueError(f"target_rule must be one of {', '.join(OFFER_RULES)}")
        return value
