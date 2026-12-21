"""Admin view of host earnings: balances per host, one host's overview and its ledger.

Read-only. The balance rules are the ones in host_earnings_service.earnings_balance,
computed here for many hosts at once:
- reversed earnings never count;
- an earning is on hold until available_at, then available;
- PENDING_APPROVAL and PROCESSING payouts are "in payout", PAID ones are "withdrawn",
  and both come out of the available balance (never below zero).
"""

import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.host import Host
from app.models.host_earning import HostEarning
from app.models.host_payout import HostPayout
from app.models.user import User
from app.services import host_payout_service as payouts
from app.services.pricing_service import paise_to_rupees

HostSort = Literal["available", "total_earned", "on_hold", "in_payout", "withdrawn", "last_earned_at"]


class HostNotFound(Exception):
    pass


def _balance_columns(now: datetime):
    counted = HostEarning.status != "reversed"
    earnings = (
        select(
            HostEarning.host_id.label("host_id"),
            func.coalesce(func.sum(case((counted, HostEarning.amount_paise), else_=0)), 0).label("earned"),
            func.coalesce(
                func.sum(case((counted & (HostEarning.available_at <= now), HostEarning.amount_paise), else_=0)), 0
            ).label("matured"),
            func.max(HostEarning.created_at).label("last_earned_at"),
        )
        .group_by(HostEarning.host_id)
        .subquery()
    )
    paid_rows = (
        select(
            HostPayout.host_id.label("host_id"),
            func.coalesce(func.sum(case((HostPayout.status == "PAID", HostPayout.amount_paise), else_=0)), 0).label("paid"),
            func.coalesce(
                func.sum(case((HostPayout.status.in_(("PENDING_APPROVAL", "PROCESSING")), HostPayout.amount_paise), else_=0)), 0
            ).label("open"),
        )
        .group_by(HostPayout.host_id)
        .subquery()
    )
    earned = func.coalesce(earnings.c.earned, 0)
    matured = func.coalesce(earnings.c.matured, 0)
    paid = func.coalesce(paid_rows.c.paid, 0)
    in_payout = func.coalesce(paid_rows.c.open, 0)
    columns = {
        "total_earned": earned,
        "on_hold": earned - matured,
        "available": func.greatest(matured - paid - in_payout, 0),
        "in_payout": in_payout,
        "withdrawn": paid,
        "last_earned_at": earnings.c.last_earned_at,
    }
    return earnings, paid_rows, columns


def _money(paise: int | None) -> dict[str, Any]:
    paise = int(paise or 0)
    return {"paise": paise, "inr": paise_to_rupees(paise)}


def list_host_earnings(
    db: Session,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    sort: HostSort = "available",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Every host with its balances, plus totals across all matching hosts."""

    now = now or datetime.now(timezone.utc)
    earnings, paid_rows, cols = _balance_columns(now)
    base = (
        select(Host.id, Host.user_id, Host.display_name, User.name, User.email, *[c.label(k) for k, c in cols.items()])
        .join(User, User.id == Host.user_id)
        .outerjoin(earnings, earnings.c.host_id == Host.id)
        .outerjoin(paid_rows, paid_rows.c.host_id == Host.id)
    )
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters = [User.name.ilike(term), User.email.ilike(term), Host.display_name.ilike(term)]
        try:
            filters.append(Host.user_id == uuid.UUID(search.strip()))
        except ValueError:
            pass
        base = base.where(or_(*filters))

    listed = base.subquery()
    totals = db.execute(
        select(
            func.count(),
            *[func.coalesce(func.sum(listed.c[k]), 0) for k in ("total_earned", "on_hold", "available", "in_payout", "withdrawn")],
        ).select_from(listed)
    ).one()
    count = int(totals[0])

    order = listed.c[sort]
    rows = db.execute(
        select(listed)
        .order_by(order.desc().nulls_last(), listed.c.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "items": [
            {
                "host_id": r.id,
                "user_id": r.user_id,
                "display_name": r.display_name,
                "name": r.name,
                "email": r.email,
                "total_earned": _money(r.total_earned),
                "on_hold": _money(r.on_hold),
                "available": _money(r.available),
                "in_payout": _money(r.in_payout),
                "withdrawn": _money(r.withdrawn),
                "last_earned_at": r.last_earned_at,
            }
            for r in rows
        ],
        "totals": {
            "hosts": count,
            "total_earned": _money(totals[1]),
            "on_hold": _money(totals[2]),
            "available": _money(totals[3]),
            "in_payout": _money(totals[4]),
            "withdrawn": _money(totals[5]),
        },
        "total": count,
    }


def _host(db: Session, user_id: uuid.UUID) -> tuple[Host, User]:
    row = db.execute(select(Host, User).join(User, User.id == Host.user_id).where(Host.user_id == user_id)).first()
    if row is None:
        raise HostNotFound()
    return row[0], row[1]


def host_earnings_detail(
    db: Session, *, user_id: uuid.UUID, now: datetime | None = None, config: Settings = settings
) -> dict[str, Any]:
    """The host's payout overview (balances, KYC, payout eligibility) plus lifetime totals."""

    host, user = _host(db, user_id)
    overview = payouts.payout_overview(db, user_id=user_id, now=now, config=config)
    earned = db.scalar(
        select(func.coalesce(func.sum(HostEarning.amount_paise), 0)).where(
            HostEarning.host_id == host.id, HostEarning.status != "reversed"
        )
    )
    last = db.scalar(select(func.max(HostEarning.created_at)).where(HostEarning.host_id == host.id))
    return {
        **overview,
        "host_id": host.id,
        "user_id": user.id,
        "display_name": host.display_name,
        "name": user.name,
        "email": user.email,
        "total_earned_paise": int(earned or 0),
        "total_earned_inr": paise_to_rupees(int(earned or 0)),
        "last_earned_at": last,
    }


def list_earning_entries(
    db: Session, *, user_id: uuid.UUID, page: int, page_size: int, now: datetime | None = None
) -> tuple[list[dict[str, Any]], int]:
    """The host's earnings ledger, newest first. state is on_hold, available or reversed."""

    now = now or datetime.now(timezone.utc)
    host, _ = _host(db, user_id)
    total = db.scalar(select(func.count(HostEarning.id)).where(HostEarning.host_id == host.id)) or 0
    rows = db.scalars(
        select(HostEarning)
        .where(HostEarning.host_id == host.id)
        .order_by(HostEarning.created_at.desc(), HostEarning.billing_interval.desc(), HostEarning.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = []
    for e in rows:
        available_at = e.available_at if e.available_at.tzinfo else e.available_at.replace(tzinfo=timezone.utc)
        state = "reversed" if e.status == "reversed" else ("available" if available_at <= now else "on_hold")
        items.append(
            {
                "id": e.id,
                "call_id": e.call_id,
                "billing_interval": e.billing_interval,
                "coins_earned": e.coins_earned,
                "amount_paise": e.amount_paise,
                "amount_inr": paise_to_rupees(e.amount_paise),
                "state": state,
                "available_at": e.available_at,
                "created_at": e.created_at,
            }
        )
    return items, int(total)
