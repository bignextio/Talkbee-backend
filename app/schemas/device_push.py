"""Request and response schemas for device push tokens."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_EXAMPLE = {"platform": "android", "kind": "fcm", "token": "fcm-registration-token", "app_version": "1.0.0+52"}


class PushTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [_EXAMPLE]})

    platform: Literal["android", "ios"] = Field(description="The phone's operating system.")
    kind: Literal["fcm", "voip"] = Field(
        description="fcm: Firebase Cloud Messaging token (both platforms). voip: Apple PushKit token (iPhone only)."
    )
    token: str = Field(min_length=8, max_length=4096, description="The token Firebase or Apple issued to this app install.")
    app_version: str | None = Field(default=None, max_length=40, description="App version, for support.")

    @model_validator(mode="after")
    def _voip_is_ios(self) -> "PushTokenRequest":
        if self.kind == "voip" and self.platform != "ios":
            raise ValueError("VoIP tokens exist only on iOS")
        return self


class PushTokenDeleteRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"kind": "fcm", "token": "fcm-registration-token"}]}
    )

    kind: Literal["fcm", "voip"] = Field(description="Which token to remove.")
    token: str = Field(min_length=8, max_length=4096, description="The token to remove from this account.")


class PushTokenResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"success": True, "message": "Push token saved", "data": {"can_ring": True}}]}
    )

    class Data(BaseModel):
        can_ring: bool = Field(
            description="Whether calls can now ring this account's phones while the app is closed."
        )

    success: bool = True
    message: str
    data: Data
