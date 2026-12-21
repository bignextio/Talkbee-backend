"""Admin view of host earnings: /api/v1/admin/host-earnings.

Read-only. Paying hosts happens through /api/v1/admin/payouts (approve / reject).
"""

from math import ceil
from typing import get_args
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from app.api.routes.host_payouts import error, run_db
from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.admin_host_earnings import (
    HostEarningEntriesResponse,
    HostEarningsDetailResponse,
    HostEarningsListResponse,
)
from app.schemas.host_payout import PayoutErrorResponse
from app.services import admin_host_earnings_service as earnings

router = APIRouter(prefix="/api/v1/admin/host-earnings", tags=["Admin Host Earnings"])

_SORTS = get_args(earnings.HostSort)


def _responses(*codes: int):
    text = {
        401: "Admin authentication required.",
        403: "Missing payouts.read permission.",
        404: "No host profile for this user.",
        503: "Earnings storage is temporarily unavailable.",
    }
    return {code: {"description": text[code], "model": PayoutErrorResponse} for code in (401, 403, *codes)}


async def _run(func, *args, **kwargs):
    try:
        return await run_db(func, *args, **kwargs)
    except earnings.HostNotFound:
        raise error(404, "common.not_found") from None


@router.get(
    "",
    response_model=HostEarningsListResponse,
    summary="List Host Earnings",
    description=(
        "Every host with total earned, on hold, available, in payout and withdrawn, in paise and rupees, "
        "plus the same totals across all matching hosts. Sorted by the chosen balance, largest first. "
        "Requires a Bearer access token and payouts.read. Request body: none."
    ),
    responses=_responses(503),
)
async def list_host_earnings(
    search: str | None = Query(default=None, max_length=200, description="Match host name, email, display name or exact user ID."),
    sort: earnings.HostSort = Query(default="available", description=f"Sort by one of: {', '.join(_SORTS)}."),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    page_size: int = Query(default=20, ge=1, le=100, description="Hosts per page."),
    _admin: AdminUser = Depends(require_permission("payouts.read")),
    db: Session = Depends(get_db),
):
    result = await _run(earnings.list_host_earnings, db, page=page, page_size=page_size, search=search, sort=sort)
    total = result["total"]
    return {
        "success": True,
        "data": {
            "items": result["items"],
            "totals": result["totals"],
            "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": ceil(total / page_size) if total else 0},
        },
    }


@router.get(
    "/{user_id}",
    response_model=HostEarningsDetailResponse,
    summary="Get Host Earnings",
    description=(
        "One host's balances, KYC status, payout destination (masked), whether they can request a payout "
        "and why not, the open payout if any, and lifetime earnings. "
        "Requires a Bearer access token and payouts.read. Request body: none."
    ),
    responses=_responses(404, 503),
)
async def get_host_earnings(
    user_id: UUID = Path(description="App user ID of the host."),
    _admin: AdminUser = Depends(require_permission("payouts.read")),
    db: Session = Depends(get_db),
):
    data = await _run(earnings.host_earnings_detail, db, user_id=user_id)
    return {"success": True, "data": data}


@router.get(
    "/{user_id}/entries",
    response_model=HostEarningEntriesResponse,
    summary="List Host Earning Entries",
    description=(
        "The host's earnings ledger, one entry per billed call minute, newest first, with whether each is "
        "on hold, available or reversed. Requires a Bearer access token and payouts.read. Request body: none."
    ),
    responses=_responses(404, 503),
)
async def list_host_earning_entries(
    user_id: UUID = Path(description="App user ID of the host."),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    page_size: int = Query(default=20, ge=1, le=100, description="Entries per page."),
    _admin: AdminUser = Depends(require_permission("payouts.read")),
    db: Session = Depends(get_db),
):
    items, total = await _run(earnings.list_earning_entries, db, user_id=user_id, page=page, page_size=page_size)
    return {
        "success": True,
        "data": items,
        "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": ceil(total / page_size) if total else 0},
    }
