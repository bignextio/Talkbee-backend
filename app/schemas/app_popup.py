"""Requests and responses for app popups (offers and alerts)."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.push_broadcast import Audience, Platform, valid_link

PopupStyle = Literal["offer", "alert"]
PopupFrequency = Literal["once", "daily", "every_open"]

_POPUP_EXAMPLE = {
    "style": "offer",
    "kicker": "Limited offer",
    "title": "Weekend coin deal",
    "message": "Extra coins on every pack until Sunday night.",
    "highlight": "1,200 coins",
    "image_url": None,
    "button_label": "Buy now",
    "link": "/coins",
    "show_countdown": True,
    "audience": "callers",
    "platform": "all",
    "user_id": None,
    "frequency": "daily",
    "priority": 10,
    "starts_at": "2026-12-26T00:00:00Z",
    "ends_at": "2026-12-28T18:30:00Z",
    "is_active": True,
}


class AppPopupWrite(BaseModel):
    """Everything an admin sets on a popup; used to create and to replace one."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [_POPUP_EXAMPLE]})

    style: PopupStyle = Field(default="alert", description="offer: gold coin card with a highlight line. alert: a plain notice.")
    kicker: str | None = Field(default=None, max_length=30, description="Small line above the title, e.g. Limited offer.")
    title: str = Field(min_length=1, max_length=60, description="Main line, up to 60 characters.")
    message: str | None = Field(default=None, max_length=240, description="Text under the title, up to 240 characters.")
    highlight: str | None = Field(default=None, max_length=40, description="Large line on the card, e.g. 1,200 coins.")
    image_url: str | None = Field(default=None, max_length=500, description="Optional https image shown at the top.")
    button_label: str = Field(min_length=1, max_length=24, description="Button text, e.g. Buy now.")
    link: str = Field(description="App screen the button opens, e.g. /coins or /hosts/{host_id}.")
    show_countdown: bool = Field(default=False, description="Show the time left until ends_at. Needs ends_at.")
    audience: Audience = Field(description="everyone, hosts, callers, or user (one user, given in user_id).")
    platform: Platform = Field(default="all", description="Only phones of this platform: all, android or ios.")
    user_id: UUID | None = Field(default=None, description="The user who sees it when audience is user.")
    frequency: PopupFrequency = Field(
        default="once",
        description="once: each user sees it one time. daily: at most once every 24 hours. every_open: each time the app opens.",
    )
    priority: int = Field(default=0, ge=-100, le=100, description="Higher shows first when several popups are due.")
    starts_at: datetime | None = Field(default=None, description="When it starts showing; empty means now.")
    ends_at: datetime | None = Field(default=None, description="When it stops showing; empty means until turned off.")
    is_active: bool = Field(default=True, description="Turned on. Off hides it without deleting it.")

    @field_validator("kicker", "message", "highlight", "image_url")
    @classmethod
    def _optional(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value or None

    @field_validator("title", "button_label", "link")
    @classmethod
    def _required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("link")
    @classmethod
    def _link(cls, value: str) -> str:
        if not valid_link(value):
            raise ValueError("link must be one of the app screens the admin panel offers")
        return value

    @field_validator("image_url")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("https://"):
            raise ValueError("image_url must start with https://")
        return value

    @model_validator(mode="after")
    def _checks(self):
        if self.audience == "user" and self.user_id is None:
            raise ValueError("user_id is required when audience is user")
        if self.audience != "user":
            self.user_id = None
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if self.show_countdown and self.ends_at is None:
            raise ValueError("show_countdown needs ends_at")
        return self


class AppPopupItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    style: str
    kicker: str | None
    title: str
    message: str | None
    highlight: str | None
    image_url: str | None
    button_label: str
    link: str
    show_countdown: bool
    audience: str
    platform: str
    target_user_id: UUID | None
    frequency: str
    priority: int
    starts_at: datetime
    ends_at: datetime | None
    is_active: bool
    status: str = Field(description="live, scheduled, ended or off.")
    seen_users: int = Field(default=0, description="Users who saw it at least once.")
    tapped_users: int = Field(default=0, description="Users who tapped its button at least once.")
    created_by_admin_id: UUID | None
    created_by_admin_name: str | None = None
    created_at: datetime
    updated_at: datetime


_ITEM_EXAMPLE = {
    **{key: value for key, value in _POPUP_EXAMPLE.items() if key != "user_id"},
    "id": "88888888-8888-4888-8888-888888888888",
    "target_user_id": None,
    "status": "live",
    "seen_users": 840,
    "tapped_users": 112,
    "created_by_admin_id": "99999999-9999-4999-8999-999999999999",
    "created_by_admin_name": "Asha (Admin)",
    "created_at": "2026-12-25T10:00:00Z",
    "updated_at": "2026-12-25T10:00:00Z",
}


class AppPopupResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "message": "Popup saved", "data": _ITEM_EXAMPLE}
    ]})

    success: bool = True
    message: str = "Popup saved"
    data: AppPopupItem


class AppPopupPage(BaseModel):
    items: list[AppPopupItem]
    page: int
    limit: int
    total: int
    total_pages: int


class AppPopupListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Popups retrieved",
        "data": {"items": [_ITEM_EXAMPLE], "page": 1, "limit": 20, "total": 1, "total_pages": 1},
    }]})

    success: bool = True
    message: str = "Popups retrieved"
    data: AppPopupPage


class AppPopupDeleteResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Popup deleted"}]})

    success: bool = True
    message: str = "Popup deleted"


class DuePopup(BaseModel):
    """What the app shows; no audience or statistics."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    style: str = Field(description="offer or alert.")
    kicker: str | None
    title: str
    message: str | None
    highlight: str | None
    image_url: str | None
    button_label: str
    link: str = Field(description="App screen the button opens.")
    ends_at: datetime | None = Field(description="Shown as a countdown when show_countdown is true.")
    show_countdown: bool


class DuePopupsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True,
        "message": "Popups retrieved",
        "data": [{
            "id": "88888888-8888-4888-8888-888888888888",
            "style": "offer",
            "kicker": "Limited offer",
            "title": "Weekend coin deal",
            "message": "Extra coins on every pack until Sunday night.",
            "highlight": "1,200 coins",
            "image_url": None,
            "button_label": "Buy now",
            "link": "/coins",
            "ends_at": "2026-12-28T18:30:00Z",
            "show_countdown": True,
        }],
    }]})

    success: bool = True
    message: str = "Popups retrieved"
    data: list[DuePopup] = Field(description="Popups due for this user now, the one to show first at the top.")


class PopupEventResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Recorded"}]})

    success: bool = True
    message: str = "Recorded"
