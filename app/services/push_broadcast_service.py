"""Admin push notifications: pick the audience, send, and keep the counts.

Sending runs after the request returns, in batches, on each phone's Firebase
token (FCM reaches iPhones too, through APNs). Tokens Firebase reports as
uninstalled are deleted, like for call pushes. Tokens and message contents
are never logged.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.admin_user import AdminUser
from app.models.device_push_token import DevicePushToken
from app.models.host import Host
from app.models.push_broadcast import PushBroadcast
from app.models.user import User
from app.schemas.push_broadcast import PushAudience, PushBroadcastCreate
from app.services import push_service
from app.services.push_service import PushService, PushTarget

logger = logging.getLogger(__name__)

BATCH_SIZE = 500
# A send still "sending" after this long was cut off by a restart.
STALE_AFTER = timedelta(hours=2)


def _users(audience: str, user_id: UUID | None):
    """Users who can get notifications: active, not blocked, not deleted."""

    query = select(User.id).where(User.is_active.is_(True), User.deleted_at.is_(None), User.blocked_at.is_(None))
    is_host = exists().where(Host.user_id == User.id)
    if audience == "hosts":
        query = query.where(is_host)
    elif audience == "callers":
        query = query.where(~is_host)
    elif audience == "user":
        query = query.where(User.id == user_id)
    return query


def _tokens(audience: str, platform: str, user_id: UUID | None):
    query = select(DevicePushToken).where(
        DevicePushToken.kind == "fcm",
        DevicePushToken.user_id.in_(_users(audience, user_id)),
    )
    if platform != "all":
        query = query.where(DevicePushToken.platform == platform)
    return query


def count_audience(db: Session, body: PushAudience) -> dict[str, int]:
    tokens = _tokens(body.audience, body.platform, body.user_id).subquery()
    row = db.execute(
        select(
            func.count(func.distinct(tokens.c.user_id)),
            func.count(),
            func.count().filter(tokens.c.platform == "android"),
            func.count().filter(tokens.c.platform == "ios"),
        ).select_from(tokens)
    ).one()
    return {"users": row[0], "devices": row[1], "android_devices": row[2], "ios_devices": row[3]}


def _expire_stale(db: Session) -> None:
    cutoff = datetime.now(timezone.utc) - STALE_AFTER
    db.execute(
        update(PushBroadcast)
        .where(PushBroadcast.status == "sending", PushBroadcast.created_at < cutoff)
        .values(status="failed", error="Stopped before it finished (the server restarted).",
                completed_at=datetime.now(timezone.utc))
    )


def create_broadcast(db: Session, body: PushBroadcastCreate, admin: AdminUser) -> PushBroadcast:
    """Saves the notification as sending. The caller commits, then starts run_broadcast."""

    if body.audience == "user" and db.get(User, body.user_id) is None:
        raise HTTPException(404, "User not found.")
    _expire_stale(db)
    if body.audience != "user":
        busy = db.scalar(
            select(PushBroadcast.id).where(PushBroadcast.status == "sending", PushBroadcast.audience != "user").limit(1)
        )
        if busy is not None:
            raise HTTPException(409, "Another notification is still being sent. Wait for it to finish.")
    counts = count_audience(db, body)
    if counts["devices"] == 0:
        raise HTTPException(422, "Nobody in this audience has a phone that can get notifications.")
    broadcast = PushBroadcast(
        title=body.title,
        body=body.body,
        link=body.link,
        audience=body.audience,
        platform=body.platform,
        target_user_id=body.user_id,
        status="sending",
        user_count=counts["users"],
        device_count=counts["devices"],
        created_by_admin_id=admin.id,
    )
    db.add(broadcast)
    db.flush()
    return broadcast


def _batch(db: Session, broadcast: PushBroadcast, after: UUID | None) -> list[PushTarget]:
    query = _tokens(broadcast.audience, broadcast.platform, broadcast.target_user_id)
    if after is not None:
        query = query.where(DevicePushToken.id > after)
    rows = db.scalars(query.order_by(DevicePushToken.id).limit(BATCH_SIZE)).all()
    return [PushTarget(row.id, row.platform, row.kind, row.token) for row in rows]


async def run_broadcast(broadcast_id: UUID, push: PushService | None = None, session_factory=SessionLocal) -> None:
    """Sends a saved notification to every phone in its audience."""

    push = push or PushService()
    try:
        with session_factory() as db:
            broadcast = db.get(PushBroadcast, broadcast_id)
            if broadcast is None or broadcast.status != "sending":
                return
            if not push.fcm.is_configured():
                broadcast.status = "failed"
                broadcast.error = "Push notifications are not set up on the server (Firebase credentials missing)."
                broadcast.completed_at = datetime.now(timezone.utc)
                db.commit()
                return
            data = {"notification_id": str(broadcast.id)}
            if broadcast.link:
                data["link"] = broadcast.link
            after: UUID | None = None
            while True:
                targets = await asyncio.to_thread(_batch, db, broadcast, after)
                if not targets:
                    break
                after = targets[-1].id
                outcome = await push.send_broadcast(targets, title=broadcast.title, body=broadcast.body, data=data)
                push_service.record_outcome(db, outcome)
                broadcast.sent_count += outcome.sent
                broadcast.failed_count += len(outcome.failed)
                broadcast.dead_count += len(outcome.dead)
                db.commit()
            broadcast.status = "sent" if broadcast.sent_count > 0 or broadcast.failed_count == 0 else "failed"
            if broadcast.status == "failed":
                broadcast.error = "Firebase refused every phone. Check the server's Firebase credentials."
            broadcast.completed_at = datetime.now(timezone.utc)
            db.commit()
            logger.info(
                "Push broadcast done id=%s sent=%s failed=%s dead=%s",
                broadcast.id, broadcast.sent_count, broadcast.failed_count, broadcast.dead_count,
            )
    except Exception as exc:  # keep the row honest if anything breaks mid-send
        logger.exception("Push broadcast failed id=%s", broadcast_id)
        with session_factory() as db:
            db.execute(
                update(PushBroadcast)
                .where(PushBroadcast.id == broadcast_id, PushBroadcast.status == "sending")
                .values(status="failed", error=f"Sending stopped: {type(exc).__name__}",
                        completed_at=datetime.now(timezone.utc))
            )
            db.commit()


def _with_admin_names(db: Session, rows: list[PushBroadcast]) -> list[dict]:
    ids = {row.created_by_admin_id for row in rows if row.created_by_admin_id}
    names = dict(db.execute(select(AdminUser.id, AdminUser.name).where(AdminUser.id.in_(ids))).all()) if ids else {}
    items = []
    for row in rows:
        item = {column.name: getattr(row, column.name) for column in PushBroadcast.__table__.columns}
        item["created_by_admin_name"] = names.get(row.created_by_admin_id)
        items.append(item)
    return items


def list_broadcasts(db: Session, page: int, limit: int) -> dict:
    _expire_stale(db)
    db.commit()
    total = db.scalar(select(func.count()).select_from(PushBroadcast)) or 0
    rows = db.scalars(
        select(PushBroadcast).order_by(PushBroadcast.created_at.desc(), PushBroadcast.id.desc())
        .offset((page - 1) * limit).limit(limit)
    ).all()
    return {
        "items": _with_admin_names(db, list(rows)),
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": max(1, ceil(total / limit)),
    }


def get_broadcast(db: Session, broadcast_id: UUID) -> dict:
    _expire_stale(db)
    db.commit()
    row = db.get(PushBroadcast, broadcast_id)
    if row is None:
        raise HTTPException(404, "Notification not found.")
    return _with_admin_names(db, [row])[0]
