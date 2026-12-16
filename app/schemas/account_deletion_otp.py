
"""Schemas for mandatory account deletion email verification."""

from typing import Annotated

from app.services.account_deletion_otp_security import OTP_TTL_SECONDS, OTP_RESEND_SECONDS

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
)


DeletionEmailAddress = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=3,
        max_length=255,
    ),
]


class SendDeletionOTPRequest(BaseModel):
    """Request an OTP for the registered email address."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"email": "user@example.com"}
            ]
        },
    )

    email: DeletionEmailAddress = Field(
        description="Email address registered to the account."
    )


class SendDeletionOTPData(BaseModel):
    """Information about the issued OTP challenge."""

    @classmethod
    def from_remaining_ms(cls, remaining_ms: int) -> "SendDeletionOTPData":
        elapsed_ms = OTP_TTL_SECONDS * 1000 - remaining_ms
        return cls(
            expires_in=remaining_ms // 1000,
            resend_after=max(0, OTP_RESEND_SECONDS - elapsed_ms // 1000),
        )

    expires_in: int = Field(
        description="Whole seconds remaining when the code is activated.",
        gt=0,
        le=300,
    )

    resend_after: int = Field(
        description="Seconds until the resend interval ends. Hourly limits still apply.",
        ge=0,
    )


class SendDeletionOTPResponse(BaseModel):
    """Response after successful OTP submission."""

    model_config = ConfigDict(json_schema_extra={
        "examples": [{
            "success": True,
            "message": "A verification code has been submitted for delivery to your registered email address.",
            "data": {"expires_in": 298, "resend_after": 58},
        }],
    })

    success: bool
    message: str
    data: SendDeletionOTPData


class VerifyDeletionOTPRequest(BaseModel):
    """Verify the account deletion email OTP."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"otp": "123456"}
            ]
        },
    )

    otp: SecretStr = Field(
        min_length=6,
        max_length=6,
        description="Six-digit email verification code.",
    )

    @staticmethod
    def validate_digits(value: SecretStr) -> SecretStr:
        code = value.get_secret_value()

        if not code.isascii() or not code.isdigit():
            raise ValueError("OTP must contain six ASCII digits.")

        return value

    from pydantic import field_validator

    _validate_otp = field_validator("otp")(validate_digits)


class VerifyDeletionOTPData(BaseModel):
    """Short-lived authorization for account deletion."""

    deletion_authorization_token: str = Field(
        repr=False,
        min_length=43,
        max_length=43,
    )

    expires_in: int = Field(
        default=300,
        gt=0,
        le=300,
    )


class VerifyDeletionOTPResponse(BaseModel):
    """Response after successful email verification."""

    model_config = ConfigDict(json_schema_extra={
        "examples": [{
            "success": True,
            "message": "Email verification successful.",
            "data": {
                "deletion_authorization_token": "a" * 43,
                "expires_in": 300,
            },
        }],
    })

    success: bool
    message: str
    data: VerifyDeletionOTPData
