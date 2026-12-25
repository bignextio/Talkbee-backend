import csv
import io
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.host import Host
from app.models.referral import Referral, ReferralCode
from app.models.user import User
from app.models.user_profile import UserProfile
from app.models.user_report import UserReport
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction


Status = Literal["active", "inactive", "blocked", "deleted"]
SortBy = Literal["created_at", "name", "email"]


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    probe = text.lstrip(" \t\r\n")
    if text[:1] in {"\t", "\r", "\n"} or probe.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def user_status(user: User) -> str:
    if user.deleted_at is not None:
        return "deleted"
    if user.blocked_at is not None:
        return "blocked"
    if not user.is_active:
        return "inactive"
    return "active"


def user_list_item(user: User, balance: int = 0) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "status": user_status(user),
        "preferred_language": user.preferred_language,
        "created_at": user.created_at,
        "has_wallet_balance": balance > 0,
    }


def _base_user_query(
    *,
    search: str | None,
    status: Status | None,
    signup_from: date | None,
    signup_to: date | None,
    language: str | None,
    has_wallet_balance: bool | None,
):
    query = select(User, func.coalesce(Wallet.balance_coins, 0).label("balance")).outerjoin(
        Wallet, Wallet.user_id == User.id
    )

    if search:
        term = search.strip()
        if term:
            predicates = [
                User.name.ilike(f"%{term}%"),
                User.email.ilike(f"%{term}%"),
                User.phone.ilike(f"%{term}%"),
            ]
            try:
                predicates.append(User.id == UUID(term))
            except ValueError:
                pass
            query = query.where(or_(*predicates))

    if status == "deleted":
        query = query.where(User.deleted_at.is_not(None))
    elif status == "blocked":
        query = query.where(User.deleted_at.is_(None), User.blocked_at.is_not(None))
    elif status == "inactive":
        query = query.where(
            User.deleted_at.is_(None),
            User.blocked_at.is_(None),
            User.is_active.is_(False),
        )
    elif status == "active":
        query = query.where(
            User.deleted_at.is_(None),
            User.blocked_at.is_(None),
            User.is_active.is_(True),
        )

    if signup_from is not None:
        start = datetime.combine(signup_from, time.min, tzinfo=timezone.utc)
        query = query.where(User.created_at >= start)
    if signup_to is not None:
        end = datetime.combine(signup_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
        query = query.where(User.created_at < end)
    if language:
        query = query.where(User.preferred_language == language.strip().lower())
    if has_wallet_balance is True:
        query = query.where(func.coalesce(Wallet.balance_coins, 0) > 0)
    elif has_wallet_balance is False:
        query = query.where(func.coalesce(Wallet.balance_coins, 0) == 0)

    return query


def list_admin_app_users(
    db: Session,
    *,
    page: int,
    limit: int,
    search: str | None = None,
    status: Status | None = None,
    signup_from: date | None = None,
    signup_to: date | None = None,
    language: str | None = None,
    has_wallet_balance: bool | None = None,
    sort_by: SortBy = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> dict:
    query = _base_user_query(
        search=search,
        status=status,
        signup_from=signup_from,
        signup_to=signup_to,
        language=language,
        has_wallet_balance=has_wallet_balance,
    )
    count_query = select(func.count()).select_from(query.order_by(None).subquery())
    total = db.scalar(count_query) or 0

    sort_column = {
        "created_at": User.created_at,
        "name": User.name,
        "email": User.email,
    }[sort_by]
    sort_expression = sort_column.asc() if sort_order == "asc" else sort_column.desc()

    rows = db.execute(
        query.order_by(sort_expression, User.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()

    total_pages = (total + limit - 1) // limit
    return {
        "items": [user_list_item(user, balance) for user, balance in rows],
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
    }


def export_admin_app_users_csv(
    db: Session,
    *,
    search: str | None = None,
    status: Status | None = None,
    signup_from: date | None = None,
    signup_to: date | None = None,
    language: str | None = None,
    has_wallet_balance: bool | None = None,
    sort_by: SortBy = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> str:
    query = _base_user_query(
        search=search,
        status=status,
        signup_from=signup_from,
        signup_to=signup_to,
        language=language,
        has_wallet_balance=has_wallet_balance,
    )
    sort_column = {
        "created_at": User.created_at,
        "name": User.name,
        "email": User.email,
    }[sort_by]
    sort_expression = sort_column.asc() if sort_order == "asc" else sort_column.desc()
    rows = db.execute(query.order_by(sort_expression, User.id.asc())).all()

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        [
            "id",
            "name",
            "email",
            "phone",
            "status",
            "preferred_language",
            "created_at",
            "wallet_balance_coins",
        ]
    )
    for user, balance in rows:
        writer.writerow(
            [
                _csv_safe(user.id),
                _csv_safe(user.name),
                _csv_safe(user.email),
                _csv_safe(user.phone),
                _csv_safe(user_status(user)),
                _csv_safe(user.preferred_language),
                _csv_safe(user.created_at.isoformat()),
                _csv_safe(balance),
            ]
        )
    return output.getvalue()


def get_admin_app_user_detail(db: Session, user: User) -> dict:
    balance = db.scalar(
        select(Wallet.balance_coins).where(Wallet.user_id == user.id)
    ) or 0
    profile = db.get(UserProfile, user.id)
    call_count, call_seconds = db.execute(
        select(func.count(Call.id), func.coalesce(func.sum(Call.duration_seconds), 0))
        .outerjoin(Host, Host.id == Call.host_id)
        .where(or_(Call.caller_id == user.id, Host.user_id == user.id))
    ).one()
    active_codes = list(
        db.scalars(
            select(ReferralCode.referral_code).where(
                ReferralCode.user_id == user.id,
                ReferralCode.is_active.is_(True),
            )
        ).all()
    )
    referral = db.scalar(
        select(Referral).where(Referral.referred_user_id == user.id)
    )
    referred_count = db.scalar(
        select(func.count(Referral.id)).where(Referral.referrer_user_id == user.id)
    ) or 0
    report_count = db.scalar(
        select(func.count(UserReport.id)).where(UserReport.reported_user_id == user.id)
    ) or 0

    return {
        **user_list_item(user, balance),
        "username": profile.username if profile else None,
        "profile_picture": user.profile_picture,
        "date_of_birth": profile.date_of_birth.isoformat() if profile and profile.date_of_birth else None,
        "gender": profile.gender if profile else None,
        "bio": profile.bio if profile else None,
        "wallet_balance_coins": int(balance),
        "call_count": int(call_count or 0),
        "call_minutes": round(float(call_seconds or 0) / 60.0, 2),
        "referral": {
            "active_codes": active_codes,
            "referred_by_user_id": referral.referrer_user_id if referral else None,
            "referred_users_count": int(referred_count),
        },
        "reports_against_user_count": int(report_count),
        "last_login_at": user.last_login_at,
    }


def get_admin_user_calls(
    db: Session,
    user: User,
    *,
    page: int,
    limit: int,
) -> dict:
    query = (
        select(Call)
        .join(Host, Host.id == Call.host_id)
        .where(or_(Call.caller_id == user.id, Host.user_id == user.id))
    )
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.execute(
        query.order_by(Call.created_at.desc(), Call.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    total_pages = (total + limit - 1) // limit
    from app.services.call_diagnostic_service import diagnostic_counts

    counts = diagnostic_counts(db, [call.id for (call,) in rows])
    return {
        "items": [
            {
                "diagnostic_line_count": counts.get(call.id, (0, 0))[0],
                "diagnostic_error_count": counts.get(call.id, (0, 0))[1],
                "id": call.id,
                "call_type": call.call_type,
                "status": call.status,
                "caller_id": call.caller_id,
                "host_id": call.host_id,
                "duration_seconds": call.duration_seconds,
                "coins_charged": call.coins_charged,
                "started_at": call.started_at,
                "connected_at": call.connected_at,
                "ended_at": call.ended_at,
                "created_at": call.created_at,
                "end_reason": call.termination_reason or call.failure_reason,
            }
            for (call,) in rows
        ],
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
    }


def get_admin_user_transactions(
    db: Session,
    user: User,
    *,
    page: int,
    limit: int,
) -> dict:
    query = select(WalletTransaction).where(WalletTransaction.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(WalletTransaction.created_at.desc(), WalletTransaction.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    total_pages = (total + limit - 1) // limit
    return {
        "items": [
            {
                "id": row.id,
                "wallet_id": row.wallet_id,
                "call_id": row.call_id,
                "transaction_type": row.transaction_type,
                "amount_coins": row.amount_coins,
                "balance_before": row.balance_before,
                "balance_after": row.balance_after,
                "description": row.description,
                "created_at": row.created_at,
            }
            for row in rows
        ],
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
    }
