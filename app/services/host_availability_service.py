"""Combine PostgreSQL host profiles with verified Redis presence snapshots."""

import logging
from math import ceil
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.exceptions import LocalizedHTTPException
from app.core.languages import language_names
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

# Order of groups when every connected host is listed.
_STATE_RANK = {
    "available": 0,
    "in_call": 1,
    "busy": 2,
    "away": 3,
    "not_accepting": 4,
}
# What presence.status reads as for each state. Redis says "available" for
# connected, accepting and free; "online" for connected but not accepting.
_PRESENCE_STATUS = {
    "available": "available",
    "in_call": "busy",
    "busy": "busy",
    "away": "away",
    "not_accepting": "online",
}


def _item(host: Host, state: str, languages: list[str]) -> AvailableHostItem:
    # Another user's call id is never shown to callers.
    return AvailableHostItem(
        id=host.id,
        display_name=host.display_name,
        profile_picture=host.profile_picture,
        audio_enabled=host.audio_enabled,
        video_enabled=host.video_enabled,
        audio_coins_per_minute=host.audio_coins_per_minute,
        video_coins_per_minute=host.video_coins_per_minute,
        is_active=host.is_active,
        languages=languages,
        average_rating=getattr(host, "average_rating", 0.0),
        total_ratings=getattr(host, "total_ratings", 0),
        availability=state,
        presence=HostPresenceData(
            status=_PRESENCE_STATUS[state],
            accepting_calls=state != "not_accepting",
            current_call_id=None,
        ),
    )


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
    include_unavailable: bool = False,
) -> dict:
    """Filter active DB profiles by batched, freshly verified Redis state.

    Candidates are fetched in bounded SQL batches in the requested stable
    order. We scan all filtered candidates before calculating the page because
    inactive Redis presence cannot be counted accurately in PostgreSQL.

    With ``include_unavailable`` every connected host is listed with what a
    caller would face (available, in a call, being rung, away or not taking
    calls). Available hosts come first, then the rest; the requested order
    holds inside each group. Offline hosts are never listed.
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
    matches: list[tuple[Host, str]] = []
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

        try:
            states = await presence.get_host_availability(
                [host.id for host in candidates]
            )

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
            state = states.get(host.id)
            if state == "available" or (include_unavailable and state):
                matches.append((host, state))

        candidate_offset += len(candidates)

    # sorted() is stable, so the SQL order holds inside each group.
    matches.sort(key=lambda match: _STATE_RANK[match[1]])
    eligible_total = len(matches)
    available_total = sum(1 for _, state in matches if state == "available")
    page_matches = matches[page_start:page_end]
    spoken = {}
    user_ids = [getattr(host, "user_id", None) for host, _ in page_matches]
    if db is not None and any(user_ids):
        codes = dict(db.execute(select(User.id, User.languages).where(User.id.in_(user_ids))).all())
        spoken = language_names(db, codes)
    items = [
        _item(host, state, spoken.get(getattr(host, "user_id", None), [])) for host, state in page_matches
    ]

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
        "available_total": available_total,
    }
