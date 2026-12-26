"""App popups: which are due for a user, what they saw and tapped, and admin CRUD."""
from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.admin_user import AdminUser
from app.models.app_popup import AppPopup, AppPopupView
from app.models.host import Host
from app.models.user import User
from app.schemas.app_popup import AppPopupWrite

# "daily" means not seen in the last day.
DAILY_GAP = timedelta(hours=24)
# The app shows one popup per open; a few more let it skip one it can't show.
MAX_DUE = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def status_of(popup: AppPopup, now: datetime | None = None) -> str:
    now = now or _now()
    if not popup.is_active:
        return "off"
    if popup.starts_at > now:
        return "scheduled"
    if popup.ends_at is not None and popup.ends_at <= now:
        return "ended"
    return "live"


def due_popups(db: Session, user: User, platform: str) -> list[AppPopup]:
    """Live popups this user should see now, highest priority first."""

    now = _now()
    is_host = db.scalar(select(exists().where(Host.user_id == user.id)))
    audience = [AppPopup.audience == "everyone", and_(AppPopup.audience == "user", AppPopup.target_user_id == user.id)]
    audience.append(AppPopup.audience == ("hosts" if is_host else "callers"))
    view = (
        select(AppPopupView.last_seen_at)
        .where(AppPopupView.popup_id == AppPopup.id, AppPopupView.user_id == user.id)
        .correlate(AppPopup)
        .scalar_subquery()
    )
    query = (
        select(AppPopup)
        .where(
            AppPopup.is_active.is_(True),
            AppPopup.starts_at <= now,
            or_(AppPopup.ends_at.is_(None), AppPopup.ends_at > now),
            AppPopup.platform.in_(("all", platform)),
            or_(*audience),
            or_(
                AppPopup.frequency == "every_open",
                and_(AppPopup.frequency == "once", view.is_(None)),
                and_(AppPopup.frequency == "daily", or_(view.is_(None), view <= now - DAILY_GAP)),
            ),
        )
        .order_by(AppPopup.priority.desc(), AppPopup.created_at.desc())
        .limit(MAX_DUE)
    )
    return list(db.scalars(query))


def _visible(db: Session, popup_id: UUID) -> AppPopup:
    popup = db.get(AppPopup, popup_id)
    if popup is None:
        raise HTTPException(status_code=404, detail="Popup not found")
    return popup


def record(db: Session, user: User, popup_id: UUID, *, tapped: bool) -> None:
    """Counts a view, or a tap on the button. A tap without a view counts both."""

    _visible(db, popup_id)
    now = _now()
    statement = pg_insert(AppPopupView).values(
        popup_id=popup_id,
        user_id=user.id,
        view_count=1,
        tap_count=1 if tapped else 0,
        first_seen_at=now,
        last_seen_at=now,
        last_tapped_at=now if tapped else None,
    )
    if tapped:
        changes = {
            "tap_count": AppPopupView.tap_count + 1,
            "last_tapped_at": now,
        }
    else:
        changes = {
            "view_count": AppPopupView.view_count + 1,
            "last_seen_at": now,
        }
    db.execute(statement.on_conflict_do_update(index_elements=["popup_id", "user_id"], set_=changes))
    db.commit()


# ---------- admin ----------


def _apply(popup: AppPopup, body: AppPopupWrite) -> None:
    data = body.model_dump()
    user_id = data.pop("user_id")
    starts_at = data.pop("starts_at")
    for key, value in data.items():
        setattr(popup, key, value)
    popup.target_user_id = user_id
    popup.starts_at = starts_at or popup.starts_at or _now()


def _check_user(db: Session, body: AppPopupWrite) -> None:
    if body.audience == "user" and db.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")


def create(db: Session, body: AppPopupWrite, admin: AdminUser) -> AppPopup:
    _check_user(db, body)
    popup = AppPopup(created_by_admin_id=admin.id)
    _apply(popup, body)
    db.add(popup)
    db.commit()
    db.refresh(popup)
    return popup


def replace(db: Session, popup_id: UUID, body: AppPopupWrite) -> AppPopup:
    popup = _visible(db, popup_id)
    _check_user(db, body)
    _apply(popup, body)
    db.commit()
    db.refresh(popup)
    return popup


def delete(db: Session, popup_id: UUID) -> None:
    db.delete(_visible(db, popup_id))
    db.commit()


def _items(db: Session, popups: list[AppPopup]) -> list[dict]:
    if not popups:
        return []
    ids = [popup.id for popup in popups]
    counts = {
        row.popup_id: (row.seen, row.tapped)
        for row in db.execute(
            select(
                AppPopupView.popup_id,
                func.count().label("seen"),
                func.count(AppPopupView.last_tapped_at).label("tapped"),
            )
            .where(AppPopupView.popup_id.in_(ids))
            .group_by(AppPopupView.popup_id)
        )
    }
    admin_ids = {popup.created_by_admin_id for popup in popups if popup.created_by_admin_id}
    names = (
        dict(db.execute(select(AdminUser.id, AdminUser.name).where(AdminUser.id.in_(admin_ids))).all())
        if admin_ids
        else {}
    )
    now = _now()
    items = []
    for popup in popups:
        seen, tapped = counts.get(popup.id, (0, 0))
        items.append({
            **{column.name: getattr(popup, column.name) for column in AppPopup.__table__.columns},
            "status": status_of(popup, now),
            "seen_users": seen,
            "tapped_users": tapped,
            "created_by_admin_name": names.get(popup.created_by_admin_id),
        })
    return items


def item(db: Session, popup_id: UUID) -> dict:
    return _items(db, [_visible(db, popup_id)])[0]


def list_page(db: Session, page: int, limit: int) -> dict:
    total = db.scalar(select(func.count()).select_from(AppPopup)) or 0
    popups = list(
        db.scalars(select(AppPopup).order_by(AppPopup.created_at.desc()).offset((page - 1) * limit).limit(limit))
    )
    return {
        "items": _items(db, popups),
        "page": page,
        "limit": limit,
        "total": total,
        "total_pages": ceil(total / limit) if total else 0,
    }
