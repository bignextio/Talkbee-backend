"""SQL-backed, account-scoped call history and participant details."""
from datetime import datetime, timezone
from math import ceil
from uuid import UUID

from app.core.exceptions import LocalizedHTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.models.call import Call
from app.models.call_history import CallHistory
from app.models.host import Host
from app.models.user import User
from app.models.wallet_transaction import WalletTransaction
from app.models.host_earning import HostEarning
from app.schemas.call_history import (
    CallDetailsData,
    CallFinancialTransaction,
    CallHistoryItem,
    CallHistoryParticipant,
)

CALL_STATUSES = {"initiated", "ringing", "accepted", "rejected", "ended", "failed", "cancelled"}
DISPLAY_STATUS = {
    "ended": "completed",
    "rejected": "rejected",
    "cancelled": "cancelled",
    "initiated": "initiated",
    "ringing": "ringing",
    "accepted": "ongoing",
}


def get_directional_call_history(
    db: Session, current_user: User, *, direction: str, page: int = 1, limit: int = 20,
) -> dict:
    """Return only sent calls for a user or received calls for their host profile."""
    if direction == "sent":
        scope = CallHistory.caller_id == current_user.id
    elif direction == "received":
        host_profile = db.scalar(select(Host).where(Host.user_id == current_user.id))
        if host_profile is None:
            raise LocalizedHTTPException(404, "host.not_found")
        scope = CallHistory.host_id == host_profile.id
    else:
        raise ValueError("direction must be sent or received")

    total = db.scalar(select(func.count(CallHistory.id)).where(scope)) or 0
    host_user = aliased(User)
    rows = db.execute(
        select(CallHistory, Host, User, host_user)
        .join(Host, Host.id == CallHistory.host_id)
        .join(User, User.id == CallHistory.caller_id)
        .join(host_user, host_user.id == Host.user_id)
        .where(scope)
        .order_by(CallHistory.created_at.desc(), CallHistory.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    data = []
    for record, host, caller, host_account in rows:
        if direction == "sent":
            participant = {"id": host.id, "name": host.display_name or host_account.name,
                           "profile_picture": host.profile_picture or host_account.profile_picture}
            item = {"call_id": record.call_id, "host": participant}
        else:
            participant = {"id": caller.id, "name": caller.name,
                           "profile_picture": caller.profile_picture}
            item = {"call_id": record.call_id, "caller": participant}
        item.update({"call_type": record.call_type, "call_status": record.call_status,
                     "started_at": record.started_at, "ended_at": record.ended_at,
                     "duration_seconds": record.duration_seconds})
        data.append(item)
    return {"success": True, "data": data,
            "pagination": {"page": page, "limit": limit, "total": total}}


def _utc_filter(value: datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise LocalizedHTTPException(422, "call.history_timezone_required", message_params={"name": name})
    return value.astimezone(timezone.utc)


def _display_status(call: Call) -> str:
    if call.status == "failed":
        return "missed" if call.failure_reason == "no_answer" else "failed"
    return DISPLAY_STATUS[call.status]


def _item(call: Call, host: Host, host_user: User, caller: User, user_id: UUID) -> CallHistoryItem:
    if call.caller_id == user_id:
        participant = CallHistoryParticipant(
            id=host_user.id,
            name=host.display_name or host_user.name,
            profile_image=host.profile_picture or host_user.profile_picture,
            role="host",
        )
        financial = {"coins_charged": call.coins_charged}
    else:
        participant = CallHistoryParticipant(
            id=caller.id,
            name=caller.name,
            profile_image=caller.profile_picture,
            role="caller",
        )
        financial = {"host_earnings_coins": call.host_earnings_coins}
    return CallHistoryItem(
        id=call.id,
        participant=participant,
        call_type=call.call_type,
        status=call.status,
        display_status=_display_status(call),
        coins_per_minute=call.coins_per_minute,
        duration_seconds=call.duration_seconds,
        started_at=call.started_at,
        connected_at=call.connected_at,
        ended_at=call.ended_at,
        created_at=call.created_at,
        end_reason=call.termination_reason or call.failure_reason,
        **financial,
    )


def _base_query():
    host_user = aliased(User)
    caller_user = aliased(User)
    query = (
        select(Call, Host, host_user, caller_user)
        .join(Host, Host.id == Call.host_id)
        .join(host_user, host_user.id == Host.user_id)
        .join(caller_user, caller_user.id == Call.caller_id)
    )
    return query


def get_call_history(
    db: Session,
    current_user: User,
    *,
    page: int = 1,
    limit: int = 20,
    status: str | None = None,
    call_type: str | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict:
    """Return a stable SQL-paginated union of the user's caller and host calls."""
    if page < 1:
        raise LocalizedHTTPException(422, "call.history_invalid_page")
    if limit < 1 or limit > 100:
        raise LocalizedHTTPException(422, "call.history_invalid_limit")
    if status is not None and status not in CALL_STATUSES | {"missed"}:
        raise LocalizedHTTPException(422, "call.history_invalid_status")
    if call_type is not None and call_type not in {"audio", "video"}:
        raise LocalizedHTTPException(422, "call.history_invalid_type")

    start = _utc_filter(start_date, "start_date")
    end = _utc_filter(end_date, "end_date")
    if start is not None and end is not None and start > end:
        raise LocalizedHTTPException(422, "call.history_invalid_date_range")

    # Caller access remains available even if their host profile is inactive.
    active_host_ids = db.scalars(select(Host.id).where(
        Host.user_id == current_user.id,
        Host.is_active.is_(True),
    )).all()
    scope = or_(Call.caller_id == current_user.id, Call.host_id.in_(active_host_ids))
    filters = [scope]
    if status == "missed":
        filters.append(and_(Call.status == "failed", Call.failure_reason == "no_answer"))
    elif status:
        filters.append(Call.status == status)
    if call_type:
        filters.append(Call.call_type == call_type)
    if start:
        filters.append(Call.created_at >= start)
    if end:
        filters.append(Call.created_at <= end)

    total = db.scalar(select(func.count(Call.id)).where(*filters)) or 0
    rows = db.execute(
        _base_query()
        .where(*filters)
        .order_by(Call.created_at.desc(), Call.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    items = [_item(call, host, host_user, caller, current_user.id) for call, host, host_user, caller in rows]
    total_pages = ceil(total / limit) if total else 0
    return {
        "success": True,
        "message": "Call history retrieved successfully",
        "data": {
            "items": items,
            "pagination": {
                "page": page, "limit": limit, "total": total,
                "total_pages": total_pages,
                "has_next": page < total_pages,
                "has_previous": page > 1 and total > 0,
            },
        },
    }


def get_call_details(db: Session, current_user: User, call_id: UUID) -> dict:
    """Return details only if current account is a call participant."""
    host_user = aliased(User)
    caller_user = aliased(User)
    row = db.execute(
        select(Call, Host, host_user, caller_user)
        .join(Host, Host.id == Call.host_id)
        .join(host_user, host_user.id == Host.user_id)
        .join(caller_user, caller_user.id == Call.caller_id)
        .where(Call.id == call_id)
        .where(or_(Call.caller_id == current_user.id, Host.user_id == current_user.id))
    ).one_or_none()
    if row is None:
        raise LocalizedHTTPException(404, "call.not_found")
    call, host, host_user_row, caller = row
    item = _item(call, host, host_user_row, caller, current_user.id).model_dump()

    if call.caller_id == current_user.id:
        ledger = db.scalars(select(WalletTransaction).where(
            WalletTransaction.call_id == call.id,
            WalletTransaction.user_id == current_user.id,
        ).order_by(WalletTransaction.created_at, WalletTransaction.id)).all()
        transactions = [CallFinancialTransaction(
            transaction_type=entry.transaction_type,
            amount_coins=entry.amount_coins,
            created_at=entry.created_at,
        ) for entry in ledger]
    else:
        ledger = db.scalars(select(HostEarning).where(
            HostEarning.call_id == call.id,
            HostEarning.host_id == host.id,
        ).order_by(HostEarning.created_at, HostEarning.id)).all()
        transactions = [CallFinancialTransaction(
            transaction_type="earning",
            amount_coins=entry.coins_earned,
            status=entry.status,
            created_at=entry.created_at,
        ) for entry in ledger]

    details = CallDetailsData(**item, financial_transactions=transactions)
    return {"success": True, "message": "Call details retrieved successfully", "data": details}


def get_active_calls(db: Session, current_user: User) -> dict:
    """Discover nonterminal calls owned by either participant."""
    rows = db.execute(
        _base_query()
        .where(
            or_(Call.caller_id == current_user.id, Host.user_id == current_user.id),
            Call.status.in_(("initiated", "ringing", "accepted")),
        )
        .order_by(Call.created_at.desc(), Call.id.desc())
    ).all()
    return {
        "success": True,
        "message": "Active calls retrieved successfully",
        "data": [_item(call, host, host_user, caller, current_user.id)
                 for call, host, host_user, caller in rows],
    }
