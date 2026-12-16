"""Request and response bodies for account deletion."""

from pydantic import BaseModel, ConfigDict, Field


class DeletionCodeRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "you@gmail.com"}]})

    email: str = Field(max_length=254, description="The Google (Gmail) address the account signs in with.")


class DeletionCodeAccepted(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "sent_if_exists", "resend_after": 60}]})

    status: str = Field(description="Always `sent_if_exists`, whether or not the email has an account.")
    resend_after: int = Field(description="Seconds before another code can be sent.")


class DeletionConfirmRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "you@gmail.com", "otp": "123456"}]})

    email: str = Field(max_length=254, description="The same email address used to request the code.")
    otp: str = Field(min_length=6, max_length=6, description="The 6-digit code from the email.")


class AccountDeletedResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "status": "deleted"}]})

    success: bool = Field(default=True, description="True when the account was deleted.")
    status: str = Field(description="Always `deleted`.")
