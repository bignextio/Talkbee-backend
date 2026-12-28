"""Referral program contract: /api/v1/referrals and /api/v1/admin/referrals."""
import re
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.referral import CLICK_DEVICES, CLICK_FIELDS, CLICK_SOURCES

QualificationEvent = Literal["paid_call_purchased_coins", "paid_call", "first_purchase"]
ReferralStatus = Literal["pending", "registered", "qualified", "rewarded", "rejected", "expired"]
UserReferralStatus = Literal["pending", "qualified", "rewarded", "rejected", "expired"]
ShareChannel = Literal["whatsapp", "copy", "system_share", "other"]


# --------------------------------------------------
# User API
# --------------------------------------------------

class ReferralProgramInfo(BaseModel):
    enabled: bool = Field(description="False when new referrals are not accepted.")
    referrer_reward_coins: int = Field(description="Coins the referrer receives per successful referral.")
    referred_user_reward_coins: int = Field(description="Coins the invited friend receives.")
    qualification_event: QualificationEvent = Field(description="What the friend must do to qualify.")
    min_call_seconds: int = Field(description="Minimum call length for call-based qualification.")
    qualification_window_days: int = Field(description="Days after signup in which the friend must qualify.")
    campaign_end_at: datetime | None = Field(description="When the current referral campaign ends, if set.")


class ReferralSummaryStats(BaseModel):
    total_referrals: int
    pending_referrals: int
    rewarded_referrals: int
    unsuccessful_referrals: int
    coins_earned: int


class ReferralClaimState(BaseModel):
    can_claim: bool = Field(description="True while this new account may still enter a friend's code.")
    claim_expires_at: datetime | None
    referred_by_code: str | None = Field(description="The code this account was referred with, if any.")
    referred_status: UserReferralStatus | None


class MyReferralProgramData(BaseModel):
    referral_code: str
    referral_link: str
    is_active: bool
    share_message: str
    program: ReferralProgramInfo
    stats: ReferralSummaryStats
    claim: ReferralClaimState


_PROGRAM_EXAMPLE = {
    "enabled": True, "referrer_reward_coins": 100, "referred_user_reward_coins": 50,
    "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60,
    "qualification_window_days": 30, "campaign_end_at": None,
}


class MyReferralProgramResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "referral_code": "A1B2C3D4E5", "referral_link": "https://emotalker.com/go/ref/A1B2C3D4E5", "is_active": True,
        "share_message": "Join me on EmoTalker and get 50 bonus coins: https://emotalker.com/go/ref/A1B2C3D4E5",
        "program": _PROGRAM_EXAMPLE,
        "stats": {"total_referrals": 3, "pending_referrals": 1, "rewarded_referrals": 2,
                  "unsuccessful_referrals": 0, "coins_earned": 200},
        "claim": {"can_claim": False, "claim_expires_at": None, "referred_by_code": None, "referred_status": None},
    }}]})
    success: bool = True
    data: MyReferralProgramData


class ReferralHistoryV1Item(BaseModel):
    id: UUID
    role: Literal["referrer", "referred"]
    status: UserReferralStatus
    friend_name: str | None = Field(description="First name of the other person only.")
    created_at: datetime
    qualified_at: datetime | None
    rewarded_at: datetime | None
    coins_earned: int


class ReferralHistoryV1Data(BaseModel):
    items: list[ReferralHistoryV1Item]
    total: int
    page: int
    limit: int


class ReferralHistoryV1Response(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "items": [{"id": "11111111-1111-4111-8111-111111111111", "role": "referrer", "status": "rewarded",
                   "friend_name": "Asha", "created_at": "2026-12-01T10:00:00Z",
                   "qualified_at": "2026-12-02T10:00:00Z", "rewarded_at": "2026-12-02T10:00:00Z", "coins_earned": 100}],
        "total": 1, "page": 1, "limit": 20,
    }}]})
    success: bool = True
    data: ReferralHistoryV1Data


class ReferralValidationV1Data(BaseModel):
    valid: bool
    referrer_name: str | None = Field(description="First name of the code owner when the code is valid.")


class ReferralValidationV1Response(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "data": {"valid": True, "referrer_name": "Ravi"}},
    ]})
    success: bool = True
    data: ReferralValidationV1Data


class ReferralShareEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"channel": "whatsapp"}]})
    channel: ShareChannel = Field(description="Where the user shared their link: whatsapp, copy, system_share or other.")


_UTM_DESCRIPTION = "Optional UTM tag from the opened link. Treated as a label only; malformed values are ignored."


class ReferralLinkOpenedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [
        {"referral_code": "A1B2C3D4E5"},
        {"referral_code": "TEACUP2027", "utm_source": "qr", "utm_medium": "offline", "utm_campaign": "tea-cup",
         "utm_content": "chennai-batch-1", "visitor_key": "<hashed visitor key>", "click_source": "instagram",
         "device": "android", "country": "IN", "region": "Tamil Nadu", "city": "Chennai"},
    ]})
    referral_code: str = Field(max_length=64, description="Code from the opened /go/ref/<code> link, as typed in the URL.")
    utm_source: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_medium: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_campaign: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_content: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    visitor_key: str | None = Field(
        default=None, max_length=128,
        description="Opaque per-visitor key computed by the Worker (a hash, never a raw IP). Hashed again before storage.",
    )
    click_source: str | None = Field(
        default=None, max_length=40,
        description="Where the visitor came from, worked out by the Worker from the in-app browser or referring "
                    "page: " + ", ".join(CLICK_SOURCES) + ". Unknown values are ignored.",
    )
    referrer_host: str | None = Field(
        default=None, max_length=255, description="Host name of the referring website (no path), if any.")
    device: str | None = Field(
        default=None, max_length=20, description="android, ios, desktop or other. Unknown values are ignored.")
    country: str | None = Field(
        default=None, max_length=8, description="ISO 3166-1 alpha-2 country from Cloudflare, e.g. IN.")
    region: str | None = Field(default=None, max_length=200, description="Region or state from Cloudflare.")
    city: str | None = Field(default=None, max_length=200, description="City from Cloudflare, when it has one.")

    def utm(self) -> dict:
        return {key: getattr(self, key) for key in ("utm_source", "utm_medium", "utm_campaign", "utm_content")}

    def click(self) -> dict:
        """Click context, cleaned: anything malformed is dropped, never rejected."""
        return clean_click({key: getattr(self, key) for key in CLICK_FIELDS})


_HOST_RE = re.compile(r"^(?=.{1,100}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


def _place(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch for ch in value if ch.isprintable()).split())[:80]
    return text or None


def clean_click(raw: dict) -> dict:
    source = (raw.get("click_source") or "").strip().lower()
    host = (raw.get("referrer_host") or "").strip().lower().rstrip(".")
    device = (raw.get("device") or "").strip().lower()
    country = (raw.get("country") or "").strip().upper()
    cleaned = {
        "click_source": source if source in CLICK_SOURCES else None,
        "referrer_host": host if _HOST_RE.fullmatch(host) else None,
        "device": device if device in CLICK_DEVICES else None,
        # XX: unknown, T1: Tor (Cloudflare's codes).
        "country": country if _COUNTRY_RE.fullmatch(country) and country not in ("XX", "T1") else None,
        "region": _place(raw.get("region")),
        "city": _place(raw.get("city")),
    }
    return {key: value for key, value in cleaned.items() if value is not None}


class ReferralFirstOpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [
        {"referral_code": "TEACUP2027", "install_id": "6f1c0e8a-1d2b-4c3d-9e8f-0a1b2c3d4e5f",
         "utm_source": "qr", "utm_medium": "offline", "utm_campaign": "tea-cup", "utm_content": "chennai-batch-1"},
    ]})
    referral_code: str = Field(max_length=64, description="Campaign code read from the Play install referrer.")
    install_id: str = Field(
        min_length=8, max_length=128,
        description="Random id the app creates once per install. Hashed before storage; counts the install once.",
    )
    utm_source: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_medium: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_campaign: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)
    utm_content: str | None = Field(default=None, max_length=200, description=_UTM_DESCRIPTION)

    def utm(self) -> dict:
        return {key: getattr(self, key) for key in ("utm_source", "utm_medium", "utm_campaign", "utm_content")}


class ReferralAckResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {"recorded": True}}]})
    success: bool = True
    data: dict[str, bool]


# --------------------------------------------------
# Admin API
# --------------------------------------------------

_SETTINGS_EXAMPLE = {
    "enabled": True, "referrer_reward_coins": 100, "referred_user_reward_coins": 50,
    "max_referrals_per_user": 50, "minimum_account_age_days": 0,
    "qualification_event": "paid_call_purchased_coins", "min_call_seconds": 60, "claim_window_hours": 24,
    "qualification_window_days": 30, "campaign_start_at": None, "campaign_end_at": None,
    "max_attributions_per_ip_per_day": 5, "max_referrals_per_referrer_per_day": 10,
    "updated_at": "2026-12-21T10:00:00Z",
}


class ReferralSettingsData(BaseModel):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [_SETTINGS_EXAMPLE]})
    enabled: bool
    referrer_reward_coins: int
    referred_user_reward_coins: int
    max_referrals_per_user: int | None
    minimum_account_age_days: int
    qualification_event: QualificationEvent
    min_call_seconds: int
    claim_window_hours: int
    qualification_window_days: int
    campaign_start_at: datetime | None
    campaign_end_at: datetime | None
    max_attributions_per_ip_per_day: int
    max_referrals_per_referrer_per_day: int
    updated_at: datetime




class ReferralSettingsUpdate(BaseModel):
    """Only the fields sent are changed. Use null to clear optional limits and dates."""
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [
        {"referrer_reward_coins": 150, "referred_user_reward_coins": 75},
        {"enabled": False},
    ]})
    enabled: bool | None = Field(default=None, description="Turn new referrals on or off. Existing referrals can still qualify.")
    referrer_reward_coins: int | None = Field(default=None, ge=1, le=100000, description="Coins for the referrer per successful referral.")
    referred_user_reward_coins: int | None = Field(default=None, ge=1, le=100000, description="Coins for the invited friend.")
    max_referrals_per_user: int | None = Field(default=None, ge=1, le=100000, description="Lifetime cap of successful or open referrals per referrer; null for no cap.")
    minimum_account_age_days: int | None = Field(default=None, ge=0, le=3650, description="Referrer account age required before their code is accepted.")
    qualification_event: QualificationEvent | None = Field(default=None, description="What a friend must do to qualify the referral.")
    min_call_seconds: int | None = Field(default=None, ge=0, le=86400, description="Minimum call length for call-based qualification.")
    claim_window_hours: int | None = Field(default=None, ge=1, le=720, description="Hours after signup in which a code can be entered; applies to new signups.")
    qualification_window_days: int | None = Field(default=None, ge=1, le=365, description="Days after attribution in which the friend must qualify.")
    campaign_start_at: datetime | None = Field(default=None, description="Optional campaign start (ISO 8601 with timezone).")
    campaign_end_at: datetime | None = Field(default=None, description="Optional campaign end (ISO 8601 with timezone).")
    max_attributions_per_ip_per_day: int | None = Field(default=None, ge=1, le=10000, description="Signups from one network per day before referrals are held for review.")
    max_referrals_per_referrer_per_day: int | None = Field(default=None, ge=1, le=10000, description="Referrals per referrer per day before they are held for review.")

    @model_validator(mode="after")
    def _no_null_for_required(self):
        nullable = {"max_referrals_per_user", "campaign_start_at", "campaign_end_at"}
        for name in self.model_fields_set - nullable:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        for name in ("campaign_start_at", "campaign_end_at"):
            value = getattr(self, name)
            if value is not None and value.tzinfo is None:
                raise ValueError(f"{name} must include a timezone")
        return self


class AdminReferralParty(BaseModel):
    user_id: UUID
    name: str | None
    email: str | None


class AdminReferralItem(BaseModel):
    id: UUID
    kind: Literal["organic", "campaign"] = Field(description="organic for a friend's code, campaign for a marketing campaign code.")
    referral_code: str = Field(description="The friend's code, or the campaign code that was used.")
    status: ReferralStatus
    referrer: AdminReferralParty | None = Field(
        description="Who earns the referrer reward: the friend, or the campaign's beneficiary. Null when the campaign rewards only the new user.",
    )
    referred: AdminReferralParty
    campaign_id: UUID | None = None
    campaign_name: str | None = None
    campaign_batch_id: UUID | None = None
    snapshot_referrer_coins: int | None = Field(default=None, description="Campaign referrals: referrer coins fixed at sign-up.")
    snapshot_friend_coins: int | None = Field(default=None, description="Campaign referrals: new-user coins fixed at sign-up.")
    snapshot_qualification_event: str | None = Field(default=None, description="Campaign referrals: qualification rule fixed at sign-up.")
    attribution_source: str | None
    attribution_campaign: str | None
    flagged: bool
    flag_reasons: list[str]
    created_at: datetime
    qualified_at: datetime | None
    rewarded_at: datetime | None
    rejected_at: datetime | None
    rejection_reason: str | None
    expired_at: datetime | None
    referrer_coins: int
    referred_coins: int


_ITEM_EXAMPLE = {
    "id": "11111111-1111-4111-8111-111111111111", "kind": "organic", "referral_code": "A1B2C3D4E5", "status": "qualified",
    "campaign_id": None, "campaign_name": None, "campaign_batch_id": None, "snapshot_referrer_coins": None,
    "snapshot_friend_coins": None, "snapshot_qualification_event": None,
    "referrer": {"user_id": "22222222-2222-4222-8222-222222222222", "name": "Ravi K", "email": "ravi@example.com"},
    "referred": {"user_id": "33333333-3333-4333-8333-333333333333", "name": "Asha M", "email": "asha@example.com"},
    "attribution_source": "install_referrer", "attribution_campaign": None, "flagged": True,
    "flag_reasons": ["ip_velocity"], "created_at": "2026-12-01T10:00:00Z", "qualified_at": "2026-12-02T10:00:00Z",
    "rewarded_at": None, "rejected_at": None, "rejection_reason": None, "expired_at": None,
    "referrer_coins": 0, "referred_coins": 0,
}


class AdminReferralList(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"items": [_ITEM_EXAMPLE], "total": 1, "page": 1, "limit": 25}]})
    items: list[AdminReferralItem]
    total: int
    page: int
    limit: int


class AdminReferralReward(BaseModel):
    user_id: UUID
    reward_type: Literal["referrer", "referred"]
    coins: int
    status: str
    wallet_transaction_id: UUID | None
    created_at: datetime


class AdminReferralEvent(BaseModel):
    event_type: str
    channel: str | None
    created_at: datetime


class AdminReferralDetail(AdminReferralItem):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        **_ITEM_EXAMPLE, "rewards": [], "events": [{"event_type": "registration_completed", "channel": None,
                                                     "created_at": "2026-12-01T10:00:00Z"}],
        "reviewed_by_admin_id": None, "reviewed_at": None,
    }]})
    rules_snapshot: dict | None = Field(default=None, description="Campaign referrals: every rule and amount fixed at sign-up.")
    rewards: list[AdminReferralReward]
    events: list[AdminReferralEvent]
    reviewed_by_admin_id: UUID | None
    reviewed_at: datetime | None


class AdminReferralRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"reason": "duplicate_device"}]})
    reason: str = Field(min_length=3, max_length=60, description="Short internal reason, stored and shown only to admins.")


class ReferralFunnel(BaseModel):
    links_created: int
    links_shared: int
    links_opened: int
    installs_attributed: int
    registrations: int
    qualified: int
    rewarded: int
    rejected: int
    expired: int
    held_for_review: int
    coins_awarded: int
    registration_to_reward_rate: float = Field(description="Rewarded referrals divided by registrations, 0 to 1.")


class ReferralDailyPoint(BaseModel):
    date: date
    links_opened: int
    registrations: int
    rewarded: int


class ReferralTopReferrer(BaseModel):
    user_id: UUID
    name: str | None
    referrals: int
    rewarded: int
    coins_earned: int


class AdminReferralStats(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "date_from": "2026-11-21T00:00:00Z", "date_to": "2026-12-21T00:00:00Z",
        "funnel": {"links_created": 120, "links_shared": 300, "links_opened": 800, "installs_attributed": 90,
                   "registrations": 110, "qualified": 45, "rewarded": 40, "rejected": 3, "expired": 10,
                   "held_for_review": 2, "coins_awarded": 6000, "registration_to_reward_rate": 0.36},
        "daily": [{"date": "2026-12-20", "links_opened": 30, "registrations": 5, "rewarded": 2}],
        "top_referrers": [{"user_id": "22222222-2222-4222-8222-222222222222", "name": "Ravi K",
                           "referrals": 12, "rewarded": 8, "coins_earned": 800}],
    }]})
    date_from: datetime
    date_to: datetime
    funnel: ReferralFunnel
    daily: list[ReferralDailyPoint]
    top_referrers: list[ReferralTopReferrer]
