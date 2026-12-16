"""Post-call eligibility and database-derived public host rating summaries."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.host import Host
from app.models.user import User
from app.models.host_rating import HostRating
from app.schemas.host_rating import HostRatingCreate, HostRatingReview, HostRatingSummaryResponse


def submit_host_rating(db: Session, user_id: UUID, call_id: UUID, payload: HostRatingCreate) -> HostRating:
    """Create one rating; caller commits or rolls back the transaction.

    Locking the call serializes concurrent submissions. The unique call_id
    constraint protects against writers that bypass this service as well.
    """
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if call is None:
        raise HTTPException(404, "Call not found")
    if call.caller_id != user_id:
        raise HTTPException(403, "Only the user who initiated the call may rate the host")
    if (call.status != "ended" or call.connected_at is None or call.ended_at is None
            or call.ended_at <= call.connected_at or call.ended_at > datetime.now(timezone.utc)):
        raise HTTPException(409, "Only completed, connected calls may be rated after they end")
    if db.scalar(select(HostRating.id).where(HostRating.call_id == call_id)) is not None:
        raise HTTPException(409, "This call has already been rated")
    rating = HostRating(call_id=call.id, user_id=user_id, host_id=call.host_id,
                        rating=payload.rating, review=payload.review)
    db.add(rating)
    db.flush()
    return rating


def get_host_rating_summary(db: Session, host_id: UUID, *, page: int = 1, limit: int = 20) -> HostRatingSummaryResponse:
    if page < 1 or not 1 <= limit <= 100:
        raise HTTPException(422, "Invalid rating pagination")
    visible_host_id = db.scalar(
        select(Host.id)
        .join(User, User.id == Host.user_id)
        .where(
            Host.id == host_id,
            User.is_deletion_requested.is_(False),
            User.deleted_at.is_(None),
        )
    )
    if visible_host_id is None:
        raise HTTPException(404, "Host profile not found")
    counts = db.execute(select(HostRating.rating, func.count()).where(
        HostRating.host_id == host_id,
    ).group_by(HostRating.rating)).all()
    distribution = {str(stars): 0 for stars in range(1, 6)}
    for stars, count in counts:
        distribution[str(stars)] = count
    total = sum(distribution.values())
    average = (Decimal(sum(int(stars) * count for stars, count in distribution.items())) / total
               if total else Decimal(0))
    # Select only fields allowed in public reviews; no account/call identifiers.
    reviews = db.execute(select(HostRating.rating, HostRating.review, HostRating.created_at).where(
        HostRating.host_id == host_id,
    ).order_by(HostRating.created_at.desc(), HostRating.id.desc())
        .offset((page - 1) * limit).limit(limit)).mappings().all()
    return HostRatingSummaryResponse(data={
        "host_id": host_id, "average_rating": float(average.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "total_ratings": total, "rating_distribution": distribution,
        "reviews": [HostRatingReview.model_validate(row) for row in reviews],
        "page": page, "limit": limit, "total_pages": ceil(total / limit),
    })
