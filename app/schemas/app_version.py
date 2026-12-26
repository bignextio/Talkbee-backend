"""Requests and responses for app update policies (latest and minimum version)."""
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AppPlatform = Literal["android", "ios"]
UpdateType = Literal["none", "optional", "required"]

VERSION_PATTERN = re.compile(r"^\d{1,4}(\.\d{1,4}){0,3}$")
STORE_PREFIXES = {
    "android": ("https://play.google.com/store/apps/details?id=",),
    "ios": ("https://apps.apple.com/",),
}


def version_key(version: str, build: int) -> tuple[tuple[int, ...], int]:
    """Orders versions: "1.2" < "1.10", then by build within the same version."""
    parts = [int(part) for part in version.split(".")]
    parts += [0] * (4 - len(parts))
    return tuple(parts), build


def _version(value: str) -> str:
    value = value.strip()
    if not VERSION_PATTERN.match(value):
        raise ValueError("Use a version like 1.0.3: numbers separated by dots.")
    return value


_ANDROID_EXAMPLE = {
    "latest_version": "1.0.1",
    "latest_build": 98,
    "min_supported_version": "1.0.0",
    "min_supported_build": 90,
    "force_update": False,
    "update_enabled": True,
    "store_url": "https://play.google.com/store/apps/details?id=io.bignext.emotalker",
    "release_title": "Smoother calls",
    "release_notes": "Clearer audio and faster call connect.",
}


class AppVersionPolicyWrite(BaseModel):
    """Everything an admin sets for one platform; replaces the stored settings."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [_ANDROID_EXAMPLE]})

    latest_version: str = Field(max_length=20, description="Newest version in the store, e.g. 1.0.1.")
    latest_build: int = Field(ge=0, le=10_000_000, description="Build number of the newest version, e.g. 98.")
    min_supported_version: str = Field(max_length=20, description="Oldest version still allowed, e.g. 1.0.0.")
    min_supported_build: int = Field(ge=0, le=10_000_000, description="Build number of the oldest allowed version.")
    force_update: bool = Field(
        default=False, description="Every version below the latest must update, not only those below the minimum."
    )
    update_enabled: bool = Field(
        default=False, description="Off: the app never asks to update and the API refuses no one."
    )
    store_url: str | None = Field(
        default=None,
        max_length=300,
        description="Store listing the Update button opens: play.google.com for android, apps.apple.com for ios. "
        "Required while updates are on.",
    )
    release_title: str | None = Field(default=None, max_length=80, description="Optional heading for what's new.")
    release_notes: str | None = Field(default=None, max_length=1000, description="Optional list of what's new.")

    @field_validator("latest_version", "min_supported_version")
    @classmethod
    def _versions(cls, value: str) -> str:
        return _version(value)

    @field_validator("store_url", "release_title", "release_notes")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def _minimum_not_above_latest(self):
        if version_key(self.min_supported_version, self.min_supported_build) > version_key(
            self.latest_version, self.latest_build
        ):
            raise ValueError("The minimum supported version can't be newer than the latest version.")
        return self

    def check_store_url(self, platform: str) -> None:
        """Store links must point to this platform's store; required while updates are on."""
        if self.store_url is None:
            if self.update_enabled:
                raise ValueError(f"Add the {'Google Play' if platform == 'android' else 'App Store'} link "
                                 "before turning updates on.")
            return
        if not self.store_url.startswith(STORE_PREFIXES[platform]):
            store = "https://play.google.com/store/apps/details?id=…" if platform == "android" else "https://apps.apple.com/…"
            raise ValueError(f"The {platform} store link must start with {store}")


_ITEM_EXAMPLE = {
    **_ANDROID_EXAMPLE,
    "platform": "android",
    "updated_at": "2026-12-26T10:30:00Z",
    "updated_by_admin_name": "Ops",
}

_STATUS_EXAMPLE = {
    "platform": "android",
    "update_type": "optional",
    "update_available": True,
    "update_required": False,
    "latest_version": "1.0.1",
    "latest_build": 98,
    "min_supported_version": "1.0.0",
    "min_supported_build": 90,
    "store_url": "https://play.google.com/store/apps/details?id=io.bignext.emotalker",
    "release_title": "Smoother calls",
    "release_notes": "Clearer audio and faster call connect.",
}


class AppVersionPolicyItem(AppVersionPolicyWrite):
    model_config = ConfigDict(from_attributes=True, json_schema_extra={"examples": [_ITEM_EXAMPLE]})

    platform: AppPlatform
    updated_at: datetime
    updated_by_admin_name: str | None = Field(default=None, description="Admin who last saved it.")


class AppVersionPolicyListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "message": "Update policies retrieved", "data": [_ITEM_EXAMPLE]}
    ]})

    success: bool = True
    message: str
    data: list[AppVersionPolicyItem]


class AppVersionPolicyResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "message": "Update policy saved", "data": _ITEM_EXAMPLE}
    ]})

    success: bool = True
    message: str
    data: AppVersionPolicyItem


class AppVersionStatus(BaseModel):
    """What the app should do about updating, for the version it sent."""

    model_config = ConfigDict(json_schema_extra={"examples": [_STATUS_EXAMPLE]})

    platform: AppPlatform
    update_type: UpdateType = Field(description="none, optional (may skip) or required (must update to continue).")
    update_available: bool
    update_required: bool
    latest_version: str
    latest_build: int
    min_supported_version: str
    min_supported_build: int
    store_url: str | None
    release_title: str | None
    release_notes: str | None


class AppVersionStatusResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"success": True, "message": "Update status", "data": _STATUS_EXAMPLE}
    ]})

    success: bool = True
    message: str
    data: AppVersionStatus
