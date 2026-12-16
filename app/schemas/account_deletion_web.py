"""OpenAPI documentation for the website account deletion endpoints.

The handlers parse request bodies themselves so the website gets its own
{"error": ...} replies; these models only describe the contract.
"""

from pydantic import BaseModel, ConfigDict, Field


class WebDeletionCodeRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "user@example.com"}]})

    email: str = Field(description="Email address of the account to delete.")


class WebDeletionCodeAccepted(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"status": "sent_if_exists", "resend_after": 60}]}
    )

    status: str = Field(description="Always sent_if_exists, whether or not the account exists.")
    resend_after: int = Field(description="Seconds before another code can be requested.")


class WebDeletionConfirmRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"email": "user@example.com", "code": "123456"}]}
    )

    email: str = Field(description="Email address the code was sent to.")
    code: str = Field(description="The 6-digit code from the email.")


class WebDeletionConfirmed(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "success": True,
                    "status": "deleted",
                    "scheduled_deletion_at": "2027-01-15T10:00:00Z",
                    "recovery_days": 30,
                }
            ]
        }
    )

    success: bool = Field(description="True when deletion was scheduled.")
    status: str = Field(description="Always deleted.")
    scheduled_deletion_at: str | None = Field(
        description="When the account is deleted unless the user signs in again to recover it."
    )
    recovery_days: int = Field(description="Days the user can still recover the account.")


class WebDeletionError(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"error": "invalid_or_expired", "attempts_left": 4}]}
    )

    error: str = Field(
        description="invalid_email, invalid_request, invalid_or_expired, active_call, rate_limited or unavailable."
    )
    attempts_left: int | None = Field(default=None, description="Code attempts left, for invalid_or_expired.")
    retry_after: int | None = Field(default=None, description="Seconds to wait, for rate_limited.")


def json_body(model: type[BaseModel]) -> dict:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }
