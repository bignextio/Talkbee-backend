"""App update policies: what each platform's app should do, and which
clients the API refuses because they are too old."""
import logging
import time
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.admin_user import AdminUser
from app.models.app_version_policy import APP_PLATFORMS, AppVersionPolicy
from app.schemas.app_version import AppVersionPolicyWrite, version_key

logger = logging.getLogger(__name__)

# How long the API trusts its copy of the policies before reading them again.
CACHE_SECONDS = 30.0


@dataclass(frozen=True)
class Policy:
    platform: str
    latest_version: str
    latest_build: int
    min_supported_version: str
    min_supported_build: int
    force_update: bool
    update_enabled: bool
    store_url: str | None
    release_title: str | None
    release_notes: str | None

    @classmethod
    def of(cls, row: AppVersionPolicy) -> "Policy":
        return cls(**{field: getattr(row, field) for field in cls.__dataclass_fields__})

    def update_type(self, version: str, build: int) -> str:
        """none, optional or required for an app at version and build."""
        if not self.update_enabled:
            return "none"
        installed = version_key(version, build)
        if installed < version_key(self.min_supported_version, self.min_supported_build):
            return "required"
        if installed < version_key(self.latest_version, self.latest_build):
            return "required" if self.force_update else "optional"
        return "none"


def status(policy: Policy, version: str, build: int) -> dict:
    update_type = policy.update_type(version, build)
    return {
        "platform": policy.platform,
        "update_type": update_type,
        "update_available": update_type != "none",
        "update_required": update_type == "required",
        "latest_version": policy.latest_version,
        "latest_build": policy.latest_build,
        "min_supported_version": policy.min_supported_version,
        "min_supported_build": policy.min_supported_build,
        "store_url": policy.store_url,
        "release_title": policy.release_title,
        "release_notes": policy.release_notes,
    }


def _row(db: Session, platform: str) -> AppVersionPolicy:
    row = db.get(AppVersionPolicy, platform)
    if row is None:
        # The migration adds both rows; this only covers a hand-edited table.
        row = AppVersionPolicy(platform=platform)
        db.add(row)
        db.flush()
        db.refresh(row)
    return row


def policy(db: Session, platform: str) -> Policy:
    return Policy.of(_row(db, platform))


def _item(db: Session, row: AppVersionPolicy) -> dict:
    name = None
    if row.updated_by_admin_id:
        name = db.execute(select(AdminUser.name).where(AdminUser.id == row.updated_by_admin_id)).scalar()
    return {**Policy.of(row).__dict__, "updated_at": row.updated_at, "updated_by_admin_name": name}


def list_items(db: Session) -> list[dict]:
    return [_item(db, _row(db, platform)) for platform in APP_PLATFORMS]


def save(db: Session, platform: str, body: AppVersionPolicyWrite, admin: AdminUser) -> dict:
    try:
        body.check_store_url(platform)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    row = _row(db, platform)
    for field, value in body.model_dump().items():
        setattr(row, field, value)
    row.updated_by_admin_id = admin.id
    db.flush()
    db.refresh(row)
    return _item(db, row)


# --- the copy the API checks every request against ---------------------------------------

_cache: dict[str, Policy] = {}
_cache_read_at = float("-inf")


def remember(value: Policy) -> None:
    """Uses a just-saved policy at once in this process (other workers within CACHE_SECONDS)."""
    _cache[value.platform] = value


def forget() -> None:
    global _cache_read_at
    _cache.clear()
    _cache_read_at = float("-inf")


def cache_is_fresh() -> bool:
    return time.monotonic() - _cache_read_at < CACHE_SECONDS


def cached(platform: str) -> Policy | None:
    return _cache.get(platform)


def reload_cache() -> None:
    """Reads the policies from the database. On failure keeps the old copy (or none):
    the API must keep working when this table can't be read."""
    global _cache_read_at
    try:
        with SessionLocal() as db:
            rows = db.execute(select(AppVersionPolicy)).scalars().all()
            fresh = {row.platform: Policy.of(row) for row in rows}
    except Exception:  # noqa: BLE001 - any database problem means "don't refuse anyone"
        logger.warning("App version policies could not be read; not enforcing versions for now", exc_info=True)
        _cache_read_at = time.monotonic()
        return
    _cache.clear()
    _cache.update(fresh)
    _cache_read_at = time.monotonic()
