"""Requests and responses for admin push notifications."""
import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Audience = Literal["everyone", "hosts", "callers", "user"]
Platform = Literal["all", "android", "ios"]

# Screens a notification may open in the app. Anything else is refused, so a
# tap can never take someone to a call, a payment or a page outside the app.
LINKS: dict[str, str] = {
    "/dashboard": "Home",
    "/hosts": "Hosts list",
    "/coins": "Buy coins",
    "/refer": "Refer and earn",
    "/histories": "Call history",
    "/transactions": "Wallet transactions",
    "/support": "Help and support",
    "/host-earnings": "Host earnings",
    "/host-settings": "Host settings",
}
_HOST_PROFILE = re.compile(r"^/hosts/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def valid_link(value: str) -> bool:
    return value in LINKS or bool(_HOST_PROFILE.match(value))


class PushAudience(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"audience": "hosts", "platform": "all", "user_id": None}]})

    audience: Audience = Field(
        description="everyone: all app users. hosts: users with a host profile. callers: users without one. "
        "user: one user, given in user_id."
    )
    platform: Platform = Field(default="all", description="Only phones of this platform: all, android or ios.")
    user_id: UUID | None = Field(default=None, description="The user to send to when audience is user.")

    @model_validator(mode="after")
    def _user_needs_id(self):
        if self.audience == "user" and self.user_id is None:
            raise ValueError("user_id is required when audience is user")
        if self.audience != "user":
            self.user_id = None
        return self


class PushBroadcastCreate(PushAudience):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "title": "Weekend offer",
        "body": "Get 20% extra coins on every pack until Sunday.",
        "link": "/coins",
        "audience": "callers",
        "platform": "all",
        "user_id": None,
    }]})

    title: str = Field(min_length=1, max_length=65, description="Bold first line of the notification, up to 65 characters.")
    body: str = Field(min_length=1, max_length=240, description="The message, up to 240 characters.")
    link: str | None = Field(
        default=None,
        description="App screen to open on tap, for example /coins or /hosts/{host_id}. Leave empty to open the app.",
    )

    @field_validator("title", "body")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("link")
    @classmethod
    def _link(cls, value: str | None) -> str | None:
        value = (value or "").strip() or None
        if value is not None and not valid_link(value):
            raise ValueError("link must be one of the app screens the admin panel offers")
        return value


class PushAudienceCount(BaseModel):
    users: int = Field(description="Users who will get it on at least one phone.")
    devices: int = Field(description="Phones it will be sent to.")
    android_devices: int = Field(description="Of those, Android phones.")
    ios_devices: int = Field(description="Of those, iPhones.")


class PushAudienceResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Audience counted",
        "data": {"users": 1200, "devices": 1350, "android_devices": 1100, "ios_devices": 250},
    }]})

    success: bool = True
    message: str = "Audience counted"
    data: PushAudienceCount


class PushBroadcastItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    body: str
    link: str | None
    audience: str
    platform: str
    target_user_id: UUID | None
    status: str = Field(description="sending, sent or failed.")
    user_count: int
    device_count: int
    sent_count: int
    failed_count: int
    dead_count: int = Field(description="Phones whose app was uninstalled; their tokens were removed.")
    error: str | None
    created_by_admin_id: UUID | None
    created_by_admin_name: str | None = None
    created_at: datetime
    completed_at: datetime | None


_ITEM_EXAMPLE = {
    "id": "77777777-7777-4777-8777-777777777777",
    "title": "Weekend offer",
    "body": "Get 20% extra coins on every pack until Sunday.",
    "link": "/coins",
    "audience": "callers",
    "platform": "all",
    "target_user_id": None,
    "status": "sent",
    "user_count": 1200,
    "device_count": 1350,
    "sent_count": 1290,
    "failed_count": 4,
    "dead_count": 56,
    "error": None,
    "created_by_admin_id": "88888888-8888-4888-8888-888888888888",
    "created_by_admin_name": "Support Admin",
    "created_at": "2026-12-25T10:00:00Z",
    "completed_at": "2026-12-25T10:01:30Z",
}


class PushBroadcastResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Notification is being sent", "data": _ITEM_EXAMPLE,
    }]})

    success: bool = True
    message: str = "Notification retrieved"
    data: PushBroadcastItem


class PushBroadcastPage(BaseModel):
    items: list[PushBroadcastItem]
    total: int
    page: int
    limit: int
    total_pages: int


class PushBroadcastListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Notifications retrieved",
        "data": {"items": [_ITEM_EXAMPLE], "total": 1, "page": 1, "limit": 20, "total_pages": 1},
    }]})

    success: bool = True
    message: str = "Notifications retrieved"
    data: PushBroadcastPage


class PushLinkOption(BaseModel):
    path: str
    label: str


class PushLinksResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Links retrieved",
        "data": [{"path": "/coins", "label": "Buy coins"}],
    }]})

    success: bool = True
    message: str = "Links retrieved"
    data: list[PushLinkOption]
