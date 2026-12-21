"""Host-owned earnings ledger summary."""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.host import Host
from app.models.user import User
from app.schemas.wallet import HostEarningsResponse
from app.services.host_earnings_service import summarize_host_earnings


router = APIRouter(
    prefix="/api/v1/hosts/me/earnings",
    tags=["Host Earnings"],
)


@router.get(
    "",
    response_model=HostEarningsResponse,
    summary="Get My Host Earnings",
    description=(
        "Returns coin totals from the earnings ledger for the "
        "host profile owned by the authenticated account. "
        "Amounts are in rupees (paise and INR), with legacy coin fields. "
        "Earnings become available after the hold period; request withdrawals through /api/v1/hosts/me/payouts."
    ),
    responses={
        200: {"description": "Host earnings summary returned."},
        401: {"description": "Authentication required."},
        404: {"description": "Host profile not found."},
    },
)
def get_my_host_earnings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    host = db.scalar(
        select(Host).where(Host.user_id == current_user.id)
    )

    if host is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="host.profile_not_found",
        )

    return {
        "success": True,
        "data": summarize_host_earnings(db, host.id),
    }