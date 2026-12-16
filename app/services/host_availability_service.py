"""Combine PostgreSQL host profiles with verified Redis presence snapshots."""

import logging
from math import ceil
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.exceptions import LocalizedHTTPException
from app.models.host import Host
from app.models.user import User
from app.schemas.host import AvailableHostItem
from app.schemas.host_presence import HostPresenceData
from app.services.presence_service import (
    PresenceService,
    PresenceStorageUnavailable,
)

logger = logging.getLogger(__name__)
_CANDIDATE_BATCH_SIZE = 300


def _fetch_active_host_batch(
    db: Session,
    *,
    audio_enabled: bool | None,
    video_enabled: bool | None,
    sort_by: Literal["created_at", "display_name"],
    order: Literal["asc", "desc"],
    offset: int,
):
    # BIGNEXT-35: Exclude suspended and deactivated accounts.
    query = (
        select(Host)
        .join(User, User.id == Host.user_id)
        .where(
            Host.is_active.is_(True),
            User.is_active.is_(True),
            User.is_deletion_requested.is_(False),
            User.deleted_at.is_(None),
            or_(
                User.suspended_until.is_(None),
                User.suspended_until <= func.now(),
            ),
        )
    )

    if audio_enabled is not None:
        query = query.where(
            Host.audio_enabled == audio_enabled
        )

    if video_enabled is not None:
        query = query.where(
            Host.video_enabled == video_enabled
        )

    column = (
        Host.created_at
        if sort_by == "created_at"
        else Host.display_name
    )

    if order == "asc":
        query = query.order_by(
            column.asc(),
            Host.id.asc(),
        )
    else:
        query = query.order_by(
            column.desc(),
            Host.id.asc(),
        )

    return db.scalars(
        query.offset(offset).limit(_CANDIDATE_BATCH_SIZE)
    ).all()


async def list_available_hosts(
    db: Session,
    presence: PresenceService,
    *,
    audio_enabled: bool | None = None,
    video_enabled: bool | None = None,
    sort_by: Literal["created_at", "display_name"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """Filter active DB profiles by batched, freshly verified Redis state.

    Candidates are fetched in bounded SQL batches in the requested stable
    order. We scan all filtered candidates before calculating the page because
    inactive Redis presence cannot be counted accurately in PostgreSQL.
    """
    if sort_by not in {"created_at", "display_name"} or order not in {"asc", "desc"}:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="host.invalid_sorting",
        )

    if limit < 1 or limit > 100 or offset < 0:
        raise LocalizedHTTPException(
            status_code=422,
            message_key="host.invalid_pagination",
        )

    page_start = offset
    page_end = offset + limit
    eligible_total = 0
    items: list[AvailableHostItem] = []
    candidate_offset = 0

    while True:
        candidates = await run_in_threadpool(
            _fetch_active_host_batch,
            db,
            audio_enabled=audio_enabled,
            video_enabled=video_enabled,
            sort_by=sort_by,
            order=order,
            offset=candidate_offset,
        )

        if not candidates:
            break

        host_ids = [host.id for host in candidates]

        try:
            available_ids = await presence.get_available_host_ids(host_ids)

        except PresenceStorageUnavailable as exc:
            logger.warning(
                "Host availability query failed (%s)",
                type(exc).__name__,
            )

            raise LocalizedHTTPException(
                status_code=503,
                message_key="host.availability_unavailable",
            ) from exc

        for host in candidates:
            if host.id not in available_ids:
                continue

            if page_start <= eligible_total < page_end:
                items.append(
                    AvailableHostItem(
                        id=host.id,
                        display_name=host.display_name,
                        profile_picture=host.profile_picture,
                        audio_enabled=host.audio_enabled,
                        video_enabled=host.video_enabled,
                        audio_coins_per_minute=host.audio_coins_per_minute,
                        video_coins_per_minute=host.video_coins_per_minute,
                        is_active=host.is_active,
                        average_rating=getattr(host, "average_rating", 0.0),
                        total_ratings=getattr(host, "total_ratings", 0),
                        presence=HostPresenceData(
                            # Existing Redis semantics use "available" for online,
                            # accepting calls, and not busy; "online" means opted out.
                            status="available",
                            accepting_calls=True,
                            current_call_id=None,
                        ),
                    )
                )

            eligible_total += 1

        candidate_offset += len(candidates)

    total_pages = (
        ceil(eligible_total / limit)
        if eligible_total
        else 0
    )

    page = offset // limit + 1

    return {
        "items": items,
        "pagination": {
            "page": page,
            "limit": limit,
            "offset": offset,
            "total": eligible_total,
            "total_pages": total_pages,
            "has_next": page_end < eligible_total,
            "has_previous": offset > 0 and eligible_total > 0,
        },
    }
