
"""Schemas for account deletion and account recovery."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    SecretStr,
)


class AccountDeletionReason(StrEnum):
    """Supported reasons for requesting account deletion."""

    INSUFFICIENT_COINS = "insufficient_coins"
    PRIVACY_CONCERN = "privacy_concern"
    NOT_INTERESTED = "not_interested"
    HIGH_COST = "high_cost"
    BAD_EXPERIENCE = "bad_experience"
    SAFETY_CONCERN = "safety_concern"
    TAKING_A_BREAK = "taking_a_break"
    OTHER = "other"


class AccountDeletionStatus(StrEnum):
    """Current account deletion lifecycle status."""

    ACTIVE = "active"
    PENDING_DELETION = "pending_deletion"
    RECOVERY_EXPIRED = "recovery_expired"
    DELETED = "deleted"


FeedbackText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=2000,
    ),
]


class AccountDeletionRequest(BaseModel):
    """Request to schedule account deletion."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={'examples': [{'reason': 'insufficient_coins',
                       'feedback': 'I do not have enough coins.',
                       'deletion_authorization_token': 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'}]},
    )

    deletion_authorization_token: SecretStr = Field(
        min_length=43,
        max_length=43,
        description=(
            "Single-use authorization obtained after "
            "successful email OTP verification."
        ),
    )

    reason: AccountDeletionReason = Field(
        description="Reason for deleting the account."
    )

    feedback: FeedbackText | None = Field(
        default=None,
        description="Optional additional feedback.",
    )


class AccountDeletionData(BaseModel):
    """Account deletion status information."""

    status: AccountDeletionStatus

    is_deletion_requested: bool

    deletion_requested_at: AwareDatetime | None = None

    scheduled_deletion_at: AwareDatetime | None = None

    deletion_reason: AccountDeletionReason | None = None

    deleted_at: AwareDatetime | None = None

    days_remaining: int | None = Field(
        default=None,
        ge=0,
        le=30,
        description="Remaining days in the recovery period.",
    )

    can_recover: bool = False


class AccountDeletionResponse(BaseModel):
    """Response after requesting account deletion."""

    model_config = ConfigDict(
        json_schema_extra={'examples': [{'success': True,
                       'message': 'Account deletion requested successfully.',
                       'data': {'status': 'pending_deletion',
                                'is_deletion_requested': True,
                                'deletion_requested_at': '2026-12-15T10:00:00Z',
                                'scheduled_deletion_at': '2027-01-14T10:00:00Z',
                                'deletion_reason': 'insufficient_coins',
                                'deleted_at': None,
                                'days_remaining': 30,
                                'can_recover': True}}]},
    )

    success: bool

    message: str

    data: AccountDeletionData


class AccountDeletionStatusResponse(BaseModel):
    """Response containing the current deletion status."""

    model_config = ConfigDict(
        json_schema_extra={'examples': [{'success': True,
                       'message': 'Account deletion status retrieved '
                                  'successfully.',
                       'data': {'status': 'active',
                                'is_deletion_requested': False,
                                'deletion_requested_at': None,
                                'scheduled_deletion_at': None,
                                'deletion_reason': None,
                                'deleted_at': None,
                                'days_remaining': None,
                                'can_recover': False}}]},
    )

    success: bool

    message: str

    data: AccountDeletionData


class AccountRecoveryRequest(BaseModel):
    """Request to verify identity and check recovery status."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={'examples': [{'id_token': 'example-google-id-token'}]},
    )

    id_token: str = Field(
        min_length=1,
        max_length=16384,
        description="Google ID token used to verify account ownership.",
    )


class AccountRecoveryStatusData(AccountDeletionData):
    """Deletion status with optional recovery authorization."""

    recovery_token: str | None = Field(
        default=None,
        description=(
            "Short-lived token authorizing cancellation "
            "of the current deletion request."
        ),
    )

    recovery_token_expires_in: int | None = Field(
        default=None,
        gt=0,
        le=300,
        description="Recovery token lifetime in seconds.",
    )


class AccountRecoveryStatusResponse(BaseModel):
    """Response after checking account recovery eligibility."""

    model_config = ConfigDict(
        json_schema_extra={'examples': [{'success': True,
                       'message': 'Account recovery status retrieved '
                                  'successfully.',
                       'data': {'status': 'pending_deletion',
                                'is_deletion_requested': True,
                                'deletion_requested_at': '2026-12-15T10:00:00Z',
                                'scheduled_deletion_at': '2027-01-14T10:00:00Z',
                                'deletion_reason': 'privacy_concern',
                                'deleted_at': None,
                                'days_remaining': 30,
                                'can_recover': True,
                                'recovery_token': 'example-recovery-token',
                                'recovery_token_expires_in': 300}}]},
    )

    success: bool

    message: str

    data: AccountRecoveryStatusData


class AccountCancelDeletionRequest(BaseModel):
    """Request to cancel deletion using recovery authorization."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={'examples': [{'recovery_token': 'example-recovery-token'}]},
    )

    recovery_token: str = Field(
        min_length=1,
        max_length=4096,
        description=(
            "Recovery token obtained from the "
            "account recovery status endpoint."
        ),
    )


class AccountRecoveryData(BaseModel):
    """Information returned after successful account recovery."""

    is_deletion_requested: bool = False

    recovered_at: AwareDatetime

    requires_login: bool = True


class AccountRecoveryResponse(BaseModel):
    """Response after cancelling account deletion."""

    model_config = ConfigDict(
        json_schema_extra={'examples': [{'success': True,
                       'message': 'Account recovered successfully.',
                       'data': {'is_deletion_requested': False,
                                'recovered_at': '2026-12-16T10:00:00Z',
                                'requires_login': True}}]},
    )

    success: bool

    message: str

    data: AccountRecoveryData
