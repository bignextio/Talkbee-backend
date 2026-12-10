
"""Call termination requests for account moderation."""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.host import Host
from app.services.call_termination_service import (
    enqueue_call_cleanup,
)


MODERATION_TERMINATION_REASON = "system_terminated"

ACTIVE_CALL_STATUSES = (
    "initiated",
    "ringing",
    "accepted",
)


def terminate_calls_for_account(
    db: Session,
    user_id: UUID,
    *,
    now: datetime | None = None,
) -> int:
    """Request termination of calls involving a restricted account.

    Includes calls where the account participates as either
    the caller or the user behind a host profile.

    Cleanup is delegated to the existing transactional outbox.

    This function does not commit, roll back, perform network
    operations, or modify billing records.

    Returns the number of newly requested call terminations.
    """

    requested_at = (
        now if now is not None
        else datetime.now(timezone.utc)
    )

    if (
        requested_at.tzinfo is None
        or requested_at.utcoffset() is None
    ):
        raise ValueError(
            "Termination timestamp must include a timezone."
        )

    requested_at = requested_at.astimezone(timezone.utc)

    owned_host_ids = (
        select(Host.id)
        .where(Host.user_id == user_id)
    )

    query = (
        select(Call)
        .where(
            or_(
                Call.caller_id == user_id,
                Call.host_id.in_(owned_host_ids),
            ),
            Call.status.in_(ACTIVE_CALL_STATUSES),
            Call.termination_requested_at.is_(None),
        )
        .order_by(Call.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    calls = db.scalars(query).all()

    terminated_count = 0

    for call in calls:

        # Preserve any existing termination request.
        if call.termination_requested_at is not None:
            continue

        if call.status not in ACTIVE_CALL_STATUSES:
            continue

        call.termination_requested_at = requested_at
        call.termination_reason = (
            MODERATION_TERMINATION_REASON
        )

        call.updated_at = requested_at

        # Calls that have not been accepted can be failed
        # immediately without modifying billing records.
        if call.status in {"initiated", "ringing"}:
            call.status = "failed"

            call.failure_reason = (
                MODERATION_TERMINATION_REASON
            )

            call.ended_at = requested_at
            call.duration_seconds = 0

        # Accepted calls are finalized by the existing
        # termination worker.
        enqueue_call_cleanup(db, call)

        terminated_count += 1

    return terminated_count
