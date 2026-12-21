"""Admin marketing: registration bonus configuration and analytics.

/api/v1/admin/marketing. Changes apply to registrations processed afterwards
without a deploy; every write is recorded in the admin audit log.
"""

import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.models.registration_bonus import BonusCampaign
from app.schemas.registration_bonus import (
    BonusAnalyticsData,
    BonusCampaignCreate,
    BonusCampaignList,
    BonusCampaignResponse,
    BonusCampaignUpdate,
    CampaignBonusAnalyticsData,
)
from app.services.admin_audit_service import record_admin_write
from app.services.bonus_analytics_service import (
    bonus_analytics,
    campaign_bonus_analytics,
    campaign_data,
    period_too_long,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/marketing", tags=["Admin Marketing"])

_READ = {401: {"description": "Admin authentication required."}, 403: {"description": "Missing marketing.read permission."}}
_WRITE = {
    401: {"description": "Admin authentication required."},
    403: {"description": "Missing marketing.manage permission."},
    422: {"description": "Invalid configuration."},
}
_FIELDS = (
    "campaign_code", "name", "enabled", "bonus_coins", "validity_days", "starts_at", "ends_at",
    "max_recipients", "max_total_coins", "min_app_version", "description", "notification_message",
)


def _snapshot(campaign: BonusCampaign) -> dict:
    data = {}
    for name in _FIELDS:
        value = getattr(campaign, name)
        data[name] = value.isoformat() if isinstance(value, datetime) else value
    return data


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _invalid(reason: str):
    raise LocalizedHTTPException(status_code=422, message_key="marketing.invalid_config", message_params={"reason": reason})


def _not_found():
    raise LocalizedHTTPException(status_code=404, message_key="marketing.campaign_not_found")


def _check_period(date_from: datetime | None, date_to: datetime | None) -> None:
    if period_too_long(date_from, date_to, datetime.now(timezone.utc)):
        raise LocalizedHTTPException(status_code=422, message_key="marketing.invalid_period")


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise LocalizedHTTPException(status_code=409, message_key="marketing.campaign_code_exists") from None
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Bonus configuration write failed (%s)", type(exc).__name__)
        _invalid(type(exc).__name__)


# --- configuration -----------------------------------------------------------------


@router.get(
    "/bonus-config", response_model=BonusCampaignList, summary="List registration bonus configurations",
    description=(
        "Returns the global default registration bonus first, then campaign-specific bonuses newest first, "
        "with status, limits, counters and remaining allocation. Requires a Bearer access token for an admin "
        "with marketing.read. Request body: none."
    ),
    responses=_READ,
)
def list_bonus_config(
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
) -> BonusCampaignList:
    now = datetime.now(timezone.utc)
    rows = db.scalars(
        select(BonusCampaign).order_by(BonusCampaign.campaign_code.is_not(None), BonusCampaign.created_at.desc())
    ).all()
    return BonusCampaignList(items=[campaign_data(row, now) for row in rows])


@router.post(
    "/bonus-config", response_model=BonusCampaignResponse, status_code=status.HTTP_201_CREATED,
    summary="Create a campaign registration bonus",
    description=(
        "Creates a campaign-specific registration bonus that overrides the global default for new users whose "
        "install referrer carries this campaign code. The global default already exists; change it with PATCH. "
        "Requires a Bearer access token for an admin with marketing.manage."
    ),
    responses={**_WRITE, 409: {"description": "A campaign with this code already exists."}},
)
def create_bonus_config(
    body: BonusCampaignCreate,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
) -> BonusCampaignResponse:
    campaign = BonusCampaign(bonus_type="registration", **body.model_dump())
    db.add(campaign)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise LocalizedHTTPException(status_code=409, message_key="marketing.campaign_code_exists") from None
    record_admin_write(db, admin_id=admin.id, action="marketing.bonus_config.create", target_type="bonus_campaign",
                       target_id=campaign.id, after=_snapshot(campaign), ip_address=_ip(request))
    _commit(db)
    db.refresh(campaign)
    return BonusCampaignResponse(**campaign_data(campaign))


@router.patch(
    "/bonus-config/{config_id}", response_model=BonusCampaignResponse,
    summary="Update a registration bonus configuration",
    description=(
        "Changes only the fields sent, for the global default or a campaign: amount, enable/disable, dates, "
        "limits, validity, minimum app version and texts. Applies to bonuses credited afterwards; bonuses "
        "already credited keep their amount and expiry. Requires a Bearer access token for an admin with "
        "marketing.manage."
    ),
    responses={**_WRITE, 404: {"description": "Configuration not found."}},
)
def update_bonus_config(
    body: BonusCampaignUpdate,
    request: Request,
    config_id: UUID = Path(description="Configuration ID from the list endpoint."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
) -> BonusCampaignResponse:
    campaign = db.scalar(select(BonusCampaign).where(BonusCampaign.id == config_id).with_for_update())
    if campaign is None:
        _not_found()
    before = _snapshot(campaign)
    for name, value in body.model_dump(exclude_unset=True).items():
        setattr(campaign, name, value)
    if campaign.starts_at and campaign.ends_at and campaign.ends_at <= campaign.starts_at:
        db.rollback()
        _invalid("ends_at must be after starts_at")
    record_admin_write(db, admin_id=admin.id, action="marketing.bonus_config.update", target_type="bonus_campaign",
                       target_id=campaign.id, before=before, after=_snapshot(campaign), ip_address=_ip(request))
    _commit(db)
    db.refresh(campaign)
    return BonusCampaignResponse(**campaign_data(campaign))


# --- analytics ---------------------------------------------------------------------


@router.get(
    "/bonus-analytics", response_model=BonusAnalyticsData, summary="Registration bonus analytics",
    description=(
        "Real totals from bonus grants and coin purchases, for bonuses credited in the optional period: "
        "bonuses, coins credited, spent, expired and outstanding, recipients, recipients who later paid and "
        "their revenue, per-campaign figures with remaining allocation, and credits per UTC day (last 30 days "
        "when no period is given; at most 366 days). Requires a Bearer access token for an admin with "
        "marketing.read. Request body: none."
    ),
    responses={**_READ, 422: {"description": "Invalid or too long period."}},
)
def get_bonus_analytics(
    date_from: datetime | None = Query(None, description="Include bonuses credited at or after this time."),
    date_to: datetime | None = Query(None, description="Include bonuses credited before this time."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
) -> BonusAnalyticsData:
    _check_period(date_from, date_to)
    return BonusAnalyticsData(**bonus_analytics(db, date_from=date_from, date_to=date_to))


@router.get(
    "/campaigns/{campaign_id}/bonus-analytics", response_model=CampaignBonusAnalyticsData,
    summary="Registration bonus analytics for one campaign",
    description=(
        "Totals for one bonus configuration (campaign or global default) in the optional period, with "
        "remaining allocation and credits per UTC day. Requires a Bearer access token for an admin with "
        "marketing.read. Request body: none."
    ),
    responses={**_READ, 404: {"description": "Configuration not found."}, 422: {"description": "Invalid or too long period."}},
)
def get_campaign_bonus_analytics(
    campaign_id: UUID = Path(description="Configuration ID from the bonus-config list."),
    date_from: datetime | None = Query(None, description="Include bonuses credited at or after this time."),
    date_to: datetime | None = Query(None, description="Include bonuses credited before this time."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
) -> CampaignBonusAnalyticsData:
    campaign = db.get(BonusCampaign, campaign_id)
    if campaign is None:
        _not_found()
    _check_period(date_from, date_to)
    return CampaignBonusAnalyticsData(**campaign_bonus_analytics(db, campaign, date_from=date_from, date_to=date_to))
