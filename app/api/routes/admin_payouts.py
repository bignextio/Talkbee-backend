"""Admin review of host payouts: /api/v1/admin/payouts.

Approving sends real money through Cashfree Payouts. The payout is moved
to PROCESSING and committed before the transfer request, so it can never
be sent twice; an unknown outcome (timeout, 5xx) stays PROCESSING and is
settled by a status check, never by resending.
"""

import logging
from math import ceil
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.host_payout import (
    AdminPayoutListResponse,
    AdminPayoutResponse,
    PayoutRejectRequest,
    PayoutStatus,
)
from app.api.routes.host_payouts import error, refresh_transfer, responses, run_db
from app.services import host_payout_service as payouts
from app.services.cashfree_client import CashfreeAPIError
from app.services.cashfree_payout_client import (
    CashfreePayoutClient,
    CashfreePayoutNotConfiguredError,
    get_cashfree_payout_client,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/payouts", tags=["Admin Payouts"])


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _admin_responses(*codes: int):
    result = responses(*codes)
    result[403] = {"description": "Missing payouts.read or payouts.manage permission."}
    return result


@router.get(
    "",
    response_model=AdminPayoutListResponse,
    summary="List Host Payouts",
    description="All host payouts, newest first, optionally filtered by status or host. Requires payouts.read.",
    responses=_admin_responses(503),
)
async def list_payouts(
    status: PayoutStatus | None = Query(default=None, description="Only payouts in this status, e.g. PENDING_APPROVAL."),
    host_id: UUID | None = Query(default=None, description="Only this host's payouts."),
    page: int = Query(default=1, ge=1, description="One-based page number."),
    page_size: int = Query(default=20, ge=1, le=100, description="Payouts per page."),
    _admin: AdminUser = Depends(require_permission("payouts.read")),
    db: Session = Depends(get_db),
):
    rows, total = await run_db(payouts.list_payouts, db, page=page, page_size=page_size, host_id=host_id, status=status)
    return {
        "success": True,
        "data": [payouts.payout_view(row, admin=True) for row in rows],
        "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": ceil(total / page_size) if total else 0},
    }


@router.get(
    "/{payout_id}",
    response_model=AdminPayoutResponse,
    summary="Get Host Payout",
    description="One payout with its full destination and Cashfree transfer state. Requires payouts.read.",
    responses=_admin_responses(404, 503),
)
async def get_payout(
    payout_id: UUID = Path(description="Payout ID."),
    _admin: AdminUser = Depends(require_permission("payouts.read")),
    db: Session = Depends(get_db),
):
    payout = await run_db(payouts.get_payout, db, payout_id)
    return {"success": True, "data": payouts.payout_view(payout, admin=True)}


@router.post(
    "/{payout_id}/approve",
    response_model=AdminPayoutResponse,
    summary="Approve and Send Payout",
    description=(
        "Approve a PENDING_APPROVAL payout and send it to the host's UPI ID through Cashfree "
        "Payouts. The result is PROCESSING (in progress or outcome unknown), PAID or FAILED; "
        "FAILED returns the amount to the host's balance. Requires payouts.manage. Audited."
    ),
    responses=_admin_responses(404, 409, 503),
)
async def approve_payout(
    request: Request,
    payout_id: UUID = Path(description="Payout ID."),
    admin: AdminUser = Depends(require_permission("payouts.manage")),
    db: Session = Depends(get_db),
    client: CashfreePayoutClient = Depends(get_cashfree_payout_client),
):
    if not client.is_configured():
        logger.error("Payout approval refused: Cashfree Payouts credentials are not configured")
        raise error(503, "payout.not_configured")

    transfer = await run_db(payouts.approve_payout, db, payout_id=payout_id, admin_id=admin.id, ip_address=_ip(request))
    try:
        data = await client.create_transfer(
            transfer_id=transfer.transfer_id,
            amount_paise=transfer.amount_paise,
            vpa=transfer.vpa,
            beneficiary_name=transfer.beneficiary_name,
        )
    except CashfreeAPIError as exc:
        if payouts.is_definite_rejection(exc):
            payout = await run_db(payouts.mark_transfer_failed, db, payout_id=transfer.payout_id, reason=exc.code)
        else:
            # Timeout or 5xx: the transfer may exist. Leave PROCESSING and check status later.
            payout = await run_db(payouts.mark_checked, db, payout_id=transfer.payout_id, provider_status="UNKNOWN")
    except CashfreePayoutNotConfiguredError:
        logger.error("Payout transfer not sent: invalid CASHFREE_PAYOUT_PUBLIC_KEY")
        payout = await run_db(payouts.mark_transfer_failed, db, payout_id=transfer.payout_id, reason="not_configured")
    else:
        payout = await run_db(payouts.apply_transfer_data, db, data=data, payout_id=transfer.payout_id)
    return {"success": True, "data": payouts.payout_view(payout, admin=True)}


@router.post(
    "/{payout_id}/reject",
    response_model=AdminPayoutResponse,
    summary="Reject Payout",
    description="Reject a PENDING_APPROVAL payout with a reason shown to the host. The amount returns to the host's balance. Requires payouts.manage. Audited.",
    responses=_admin_responses(404, 409, 503),
)
async def reject_payout(
    request: Request,
    body: PayoutRejectRequest = Body(...),
    payout_id: UUID = Path(description="Payout ID."),
    admin: AdminUser = Depends(require_permission("payouts.manage")),
    db: Session = Depends(get_db),
):
    payout = await run_db(
        payouts.reject_payout, db, payout_id=payout_id, admin_id=admin.id, reason=body.reason.strip(), ip_address=_ip(request)
    )
    return {"success": True, "data": payouts.payout_view(payout, admin=True)}


@router.post(
    "/{payout_id}/refresh",
    response_model=AdminPayoutResponse,
    summary="Refresh Payout Status",
    description=(
        "Fetch the transfer's current state from Cashfree (GET /transfers) and apply it. Use "
        "this for PROCESSING payouts, e.g. after a timeout. It never resends money. Requires payouts.manage."
    ),
    responses=_admin_responses(404, 503),
)
async def refresh_payout(
    payout_id: UUID = Path(description="Payout ID."),
    _admin: AdminUser = Depends(require_permission("payouts.manage")),
    db: Session = Depends(get_db),
    client: CashfreePayoutClient = Depends(get_cashfree_payout_client),
):
    if not client.is_configured():
        raise error(503, "payout.not_configured")
    payout = await run_db(payouts.get_payout, db, payout_id)
    if payout.status in {"PROCESSING", "PAID"}:
        payout = await refresh_transfer(db, client, payout)
    return {"success": True, "data": payouts.payout_view(payout, admin=True)}
