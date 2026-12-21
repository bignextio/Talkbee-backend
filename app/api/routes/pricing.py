"""Global call pricing: GET /api/v1/pricing."""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.host import Host
from app.models.user import User
from app.schemas.host_payout import PricingResponse
from app.services.pricing_service import host_rates, pricing_summary

router = APIRouter(prefix="/api/v1/pricing", tags=["Pricing"])


@router.get(
    "",
    response_model=PricingResponse,
    response_model_exclude_none=True,
    summary="Get Call Pricing",
    description=(
        "The global per-minute call prices in coins and rupees, the same for every host. "
        "Host accounts also get what they earn per minute and the earnings hold period."
    ),
    responses={401: {"description": "Authentication required."}},
)
def get_pricing(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = pricing_summary()
    if db.scalar(select(Host.id).where(Host.user_id == current_user.id)) is not None:
        data.update(host_rates())
    return {"success": True, "data": data}
