from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.localization import SUPPORTED_LANGUAGES
from app.schemas.call_history import CallHistoryPagination


UserStatus = Literal["active", "inactive", "blocked", "deleted"]


class AdminAppUserListItem(BaseModel):
    id: UUID
    name: str | None
    email: str
    phone: str | None
    status: UserStatus
    preferred_language: str
    created_at: datetime = Field(description="When the user signed up.")
    has_wallet_balance: bool = Field(
        description="True when the user's wallet contains more than zero coins."
    )


class AdminAppUserListData(BaseModel):
    items: list[AdminAppUserListItem]
    pagination: CallHistoryPagination


class AdminAppUserListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Users retrieved successfully",
        "data": {"items": [], "pagination": {"page": 1, "limit": 20, "total": 0, "pages": 0}},
    }]})

    success: bool = True
    message: str
    data: AdminAppUserListData


class AdminUserReferralSummary(BaseModel):
    active_codes: list[str]
    referred_by_user_id: UUID | None
    referred_users_count: int


class AdminAppUserDetail(AdminAppUserListItem):
    username: str | None
    profile_picture: str | None
    date_of_birth: str | None
    gender: str | None
    bio: str | None
    wallet_balance_coins: int
    call_count: int
    call_minutes: float = Field(
        description="Total recorded call duration in minutes."
    )
    referral: AdminUserReferralSummary
    reports_against_user_count: int = Field(
        description="Number of reports filed against this user."
    )
    last_login_at: datetime | None


class AdminAppUserDetailResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "User retrieved successfully",
        "data": {
            "id": "c7336bb1-34e9-4f39-a6ca-087bf90cb936", "name": "Asha", "email": "asha@example.com",
            "phone": None, "status": "active", "preferred_language": "en", "created_at": "2026-01-01T00:00:00Z",
            "has_wallet_balance": True, "username": "asha", "profile_picture": None, "date_of_birth": None,
            "gender": None, "bio": None, "wallet_balance_coins": 120, "call_count": 3, "call_minutes": 24.5,
            "referral": {"active_codes": [], "referred_by_user_id": None, "referred_users_count": 0},
            "reports_against_user_count": 0, "last_login_at": "2026-01-01T00:00:00Z",
        },
    }]})

    success: bool = True
    message: str
    data: AdminAppUserDetail


class AdminUserBlockRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"reason": "Repeated abuse of other users"}]}
    )

    reason: str = Field(
        min_length=1,
        max_length=1000,
        description="Meaningful reason for blocking this account.",
        examples=["Repeated abuse of other users"],
    )


class AdminUserUpdateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"name": "Asha K", "language": "en"}]},
    )

    name: str | None = Field(default=None, max_length=255, description="Updated display name.", examples=["Asha K"])
    language: str | None = Field(default=None, min_length=2, max_length=10, description="Supported preferred-language code.", examples=["en"])
    status: Literal["active", "inactive", "blocked"] | None = Field(default=None, description="Account status. Use block/unblock endpoints for blocked state.", examples=["inactive"])

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("name cannot be blank")
        return normalized

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("language cannot be null")
        normalized = value.strip().lower()
        if normalized not in SUPPORTED_LANGUAGES:
            raise ValueError("Unsupported language")
        return normalized

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("status cannot be null")
        return value


class AdminUserCallItem(BaseModel):
    id: UUID
    call_type: str
    status: str
    caller_id: UUID
    host_id: UUID = Field(description="Host profile UUID referenced by the call.")
    duration_seconds: int
    coins_charged: int
    started_at: datetime | None
    connected_at: datetime | None
    ended_at: datetime | None
    created_at: datetime
    end_reason: str | None
    diagnostic_line_count: int = Field(default=0, description="Diagnostic log lines uploaded by both phones.")
    diagnostic_error_count: int = Field(default=0, description="Error lines among them.")


class AdminUserCallPage(BaseModel):
    items: list[AdminUserCallItem]
    pagination: CallHistoryPagination


class AdminUserCallResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "User calls retrieved successfully",
        "data": {"items": [], "pagination": {"page": 1, "limit": 20, "total": 0, "pages": 0}},
    }]})

    success: bool = True
    message: str
    data: AdminUserCallPage


class AdminUserTransactionItem(BaseModel):
    id: UUID
    wallet_id: UUID
    call_id: UUID | None
    transaction_type: str
    amount_coins: int
    balance_before: int
    balance_after: int
    description: str | None
    created_at: datetime


class AdminUserTransactionPage(BaseModel):
    items: list[AdminUserTransactionItem]
    pagination: CallHistoryPagination


class AdminUserTransactionResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "User transactions retrieved successfully",
        "data": {"items": [], "pagination": {"page": 1, "limit": 20, "total": 0, "pages": 0}},
    }]})

    success: bool = True
    message: str
    data: AdminUserTransactionPage


class AdminUserMutationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "User updated.",
        "data": {
            "id": "c7336bb1-34e9-4f39-a6ca-087bf90cb936", "name": "Asha", "email": "asha@example.com",
            "phone": None, "status": "active", "preferred_language": "en", "created_at": "2026-01-01T00:00:00Z",
            "has_wallet_balance": True,
        },
    }]})

    success: bool = True
    message: str
    data: AdminAppUserListItem


class AdminUserDeleteResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "User anonymised; financial and call records retained.",
    }]})

    success: bool = Field(description="Whether the soft deletion succeeded.")
    message: str = Field(description="Result of anonymising the app user.")
