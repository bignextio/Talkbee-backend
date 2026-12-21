"""Host payouts: /api/v1/hosts/me/payouts.

A host with a verified PAN and UPI ID can withdraw earnings once the
available (post-hold) balance reaches PAYOUT_MIN_AMOUNT_INR. Requests wait
for admin approval; approval sends the money through Cashfree Payouts.
"""

import logging
from decimal import Decimal
from math import ceil
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.host_payout import HostPayout
from app.models.user import User
from app.schemas.host_payout import (
    PayoutCreateRequest,
    PayoutErrorResponse,
    PayoutListResponse,
    PayoutOverviewResponse,
    PayoutResponse,
)
from app.services import host_payout_service as payouts
from app.services.cashfree_client import CashfreeAPIError
from app.services.cashfree_payout_client import (
    CashfreePayoutClient,
    CashfreePayoutNotConfiguredError,
    get_cashfree_payout_client,
)
from app.services.kyc_crypto import KycCryptoConfigurationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/hosts/me/payouts", tags=["Host Payouts"])


def error(status_code: int, message_key: str, **params: Any) -> LocalizedHTTPException:
    return LocalizedHTTPException(status_code=status_code, message_key=message_key, message_params=params or None)


async def run_db(func, *args, **kwargs):
    """Run sync DB work off the event loop and map service errors."""

    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except payouts.PayoutError as exc:
        raise error(exc.status_code, exc.message_key, **exc.params) from None
    except (SQLAlchemyError, KycCryptoConfigurationError):
        logger.exception("Payout storage error")
        raise error(503, "payout.storage_unavailable") from None


async def refresh_transfer(db: Session, client: CashfreePayoutClient, payout: HostPayout) -> HostPayout:
    """Ask Cashfree for the transfer's state. Never resends the transfer."""

    try:
        data = await client.get_transfer(payout.transfer_id)
    except CashfreeAPIError as exc:
        return await run_db(payouts.handle_status_error, db, payout_id=payout.id, error=exc)
    except CashfreePayoutNotConfiguredError:
        logger.error("Payout status check skipped: Cashfree Payouts is not configured")
        return payout
    updated = await run_db(payouts.apply_transfer_data, db, data=data, payout_id=payout.id)
    return updated or payout


def responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    text = {
        403: "Only hosts can use payouts.",
        404: "Payout not found.",
        409: "KYC not verified, a payout is already open, or the payout is in the wrong state.",
        422: "Amount below the minimum, above the maximum or above the available balance.",
        503: "Payouts are disabled or temporarily unavailable.",
    }
    return {code: {"description": text[code], "model": PayoutErrorResponse} for code in (403, *codes)}


def to_paise(amount_inr: Decimal | None) -> int | None:
    return None if amount_inr is None else int((amount_inr * 100).to_integral_value())


@router.get(
    "/overview",
    response_model=PayoutOverviewResponse,
    summary="Get Payout Overview",
    description=(
        "Rupee balances for payouts: available (withdrawable now), on hold (inside the "
        "earnings hold period), in payout and withdrawn, plus the minimum and maximum "
        "payout, the masked verified UPI ID, any open payout and whether a payout can be "
        "requested now (blocked_reason says why not)."
    ),
    responses=responses(503),
)
async def payout_overview(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"success": True, "data": await run_db(payouts.payout_overview, db, user_id=current_user.id)}


@router.post(
    "",
    status_code=201,
    response_model=PayoutResponse,
    summary="Request Payout",
    description=(
        "Request a withdrawal to the host's verified UPI ID. Needs kyc_status VERIFIED, no "
        "other open payout, and an amount between the minimum (default Rs 500) and maximum "
        "that does not exceed the available balance. Omit amount_inr to withdraw the whole "
        "available balance. The payout waits in PENDING_APPROVAL until an admin approves it."
    ),
    responses=responses(409, 422, 503),
)
async def request_payout(
    body: PayoutCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not settings.PAYOUTS_ENABLED:
        raise error(503, "payout.disabled")
    payout = await run_db(
        payouts.request_payout, db, user_id=current_user.id, amount_paise=to_paise(body.amount_inr)
    )
    return {"success": True, "data": payouts.payout_view(payout)}


@router.get(
    "",
    response_model=PayoutListResponse,
    summary="List My Payouts",
    description="The authenticated host's payouts, newest first, with their current status.",
    responses=responses(503),
)
async def list_my_payouts(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    page_size: int = Query(default=20, ge=1, le=100, description="Payouts per page."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    await run_db(payouts._host_for_user, db, current_user.id)
    rows, total = await run_db(payouts.list_payouts, db, page=page, page_size=page_size, user_id=current_user.id)
    return {
        "success": True,
        "data": [payouts.payout_view(row) for row in rows],
        "pagination": {"page": page, "page_size": page_size, "total": total, "total_pages": ceil(total / page_size) if total else 0},
    }


@router.get(
    "/{payout_id}",
    response_model=PayoutResponse,
    summary="Get My Payout",
    description=(
        "One of the host's payouts. While PROCESSING, the status is refreshed from Cashfree "
        "at most once a minute, so polling this shows when the money arrives."
    ),
    responses=responses(404, 503),
)
async def get_my_payout(
    payout_id: UUID = Path(description="Payout ID."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    client: CashfreePayoutClient = Depends(get_cashfree_payout_client),
):
    payout = await run_db(payouts.get_host_payout, db, user_id=current_user.id, payout_id=payout_id)
    if payouts.needs_status_check(payout) and client.is_configured():
        payout = await refresh_transfer(db, client, payout)
    return {"success": True, "data": payouts.payout_view(payout)}


@router.post(
    "/{payout_id}/cancel",
    response_model=PayoutResponse,
    summary="Cancel My Payout",
    description="Cancel a payout that is still PENDING_APPROVAL. The amount returns to the available balance.",
    responses=responses(404, 409, 503),
)
async def cancel_my_payout(
    payout_id: UUID = Path(description="Payout ID."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    payout = await run_db(payouts.cancel_payout, db, user_id=current_user.id, payout_id=payout_id)
    return {"success": True, "data": payouts.payout_view(payout)}
