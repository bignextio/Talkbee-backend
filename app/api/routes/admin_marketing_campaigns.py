"""Admin marketing referral campaigns (/api/v1/admin/marketing/campaigns).

Each campaign has its own code, links, print batches, rewards, qualification
rule, limits and analytics, separate from friends' (organic) referrals. A
referral accepted through a campaign keeps the rules it was accepted under, so
editing a campaign never changes what earlier sign-ups can earn. Every write
is recorded in the admin audit log.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.models.marketing_campaign import MarketingCampaign, MarketingCampaignBatch, MarketingCampaignExpense
from app.schemas.marketing_campaign import (
    BatchCreate,
    BatchData,
    BatchUpdate,
    CampaignAnalytics,
    CampaignEventList,
    CampaignStatus,
    CampaignType,
    CodeAvailability,
    CodeChangeRequest,
    ExpenseCreate,
    ExpenseData,
    ExpenseVoidRequest,
    MarketingCampaignCreate,
    MarketingCampaignData,
    MarketingCampaignList,
    MarketingCampaignUpdate,
)
from app.schemas.referral_program import AdminReferralList
from app.services import admin_referral_service
from app.services import marketing_campaign_service as campaigns
from app.services.admin_audit_service import record_admin_write
from app.services.marketing_campaign_service import CampaignError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/marketing/campaigns", tags=["Admin Marketing Campaigns"])

_READ = {401: {"description": "Admin authentication required."}, 403: {"description": "Missing marketing.read permission."}}
_WRITE = {
    401: {"description": "Admin authentication required."},
    403: {"description": "Missing marketing.manage permission."},
    404: {"description": "Campaign not found."},
    422: {"description": "Invalid campaign settings."},
}
_CONFLICT = {409: {"description": "Not allowed in the campaign's current state, or the code or slug is taken."}}
_NOT_FOUND = {404: {"description": "Campaign not found."}}
MAX_PERIOD_DAYS = 366


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _error(exc: CampaignError) -> LocalizedHTTPException:
    return LocalizedHTTPException(exc.status_code, exc.key, message_params={"reason": exc.reason or ""})


def _storage(exc: SQLAlchemyError) -> LocalizedHTTPException:
    logger.warning("Marketing campaign write failed (%s)", type(exc).__name__)
    return LocalizedHTTPException(503, "marketing_campaign.storage_unavailable")


def _campaign(db: Session, campaign_id: UUID, *, for_update: bool = False) -> MarketingCampaign:
    query = select(MarketingCampaign).where(MarketingCampaign.id == campaign_id)
    campaign = db.scalar(query.with_for_update() if for_update else query)
    if campaign is None:
        raise LocalizedHTTPException(404, "marketing_campaign.not_found")
    return campaign


def _audit_state(db: Session, campaign: MarketingCampaign) -> dict:
    data = campaigns.audit_snapshot(campaign)
    code = campaigns.active_code(db, campaign.id)
    data["referral_code"] = code.code if code else None
    bonus = campaigns.linked_bonus(db, campaign.id)
    if bonus is not None:
        data["signup_bonus"] = {name: getattr(bonus, name) for name in campaigns.BONUS_FIELDS} | {"enabled": bonus.enabled}
    return data


def _write(db: Session, request: Request, admin: AdminUser, action: str, target_type: str, target_id, apply,
           *, before=None, after=None):
    """Run ``apply``, audit it and commit; map failures to localized errors."""
    try:
        result = apply()
        record_admin_write(db, admin_id=admin.id, action=action, target_type=target_type,
                           target_id=target_id(result) if callable(target_id) else target_id,
                           before=before, after=after(result) if after else None, ip_address=_ip(request))
        db.commit()
        return result
    except CampaignError as exc:
        db.rollback()
        raise _error(exc) from None
    except IntegrityError:
        db.rollback()
        raise LocalizedHTTPException(409, "marketing_campaign.invalid",
                                     message_params={"reason": "the change conflicts with existing data"}) from None
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage(exc) from exc


def _period(date_from: datetime | None, date_to: datetime | None):
    if date_from is not None and date_from.tzinfo is None:
        date_from = date_from.replace(tzinfo=timezone.utc)
    if date_to is not None and date_to.tzinfo is None:
        date_to = date_to.replace(tzinfo=timezone.utc)
    if date_from and date_to and (date_from >= date_to or date_to - date_from > timedelta(days=MAX_PERIOD_DAYS)):
        raise LocalizedHTTPException(422, "marketing.invalid_period")
    return date_from, date_to


# --- campaigns ---------------------------------------------------------------------


@router.get(
    "", response_model=MarketingCampaignList, summary="List marketing campaigns",
    description=(
        "Campaigns newest first with their code, rewards and headline numbers to date: clicks, first opens, "
        "registrations, qualified referrals, referrals held for review and reward coins credited. Archived "
        "campaigns are listed only when status=archived. Requires a Bearer access token for an admin with "
        "marketing.read. Request body: none."
    ),
    responses=_READ,
)
def list_campaigns(
    status_filter: CampaignStatus | None = Query(None, alias="status", description="Only campaigns in this status."),
    campaign_type: CampaignType | None = Query(None, description="Only campaigns of this type."),
    search: str | None = Query(None, max_length=120, description="Part of the name or slug, or an exact code."),
    page: int = Query(1, ge=1, description="One-based page number."),
    limit: int = Query(25, ge=1, le=100, description="Rows per page, up to 100."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
):
    return MarketingCampaignList(**campaigns.list_campaigns(
        db, page=page, limit=limit, status=status_filter, campaign_type=campaign_type, search=search,
    ))


@router.post(
    "", response_model=MarketingCampaignData, status_code=status.HTTP_201_CREATED,
    summary="Create a marketing campaign",
    description=(
        "Creates a draft campaign with its own referral code (custom or generated from the slug), rewards, "
        "qualification rule, limits and optional sign-up bonus. Nothing is accepted until it is activated. "
        "Requires a Bearer access token for an admin with marketing.manage."
    ),
    responses={**_WRITE, **_CONFLICT},
)
def create_campaign(
    body: MarketingCampaignCreate,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    values = body.model_dump(exclude_unset=True)
    values["campaign_type"] = body.campaign_type
    if body.signup_bonus is not None:
        values["signup_bonus"] = body.signup_bonus.model_dump(exclude_unset=True)
    campaign = _write(
        db, request, admin, "marketing.campaign.create", "marketing_campaign", lambda c: c.id,
        lambda: campaigns.create_campaign(db, values, admin_id=admin.id),
        after=lambda c: _audit_state(db, c),
    )
    return MarketingCampaignData(**campaigns.campaign_data(db, campaign))


@router.get(
    "/code-availability", response_model=CodeAvailability, summary="Check whether a campaign code is free",
    description=(
        "Tells whether a code can be used: 3-40 letters, digits, '-' or '_', not shaped like a user's ten-character "
        "code, and not used by any campaign (even retired) or user. Requires a Bearer access token for an admin "
        "with marketing.read. Request body: none."
    ),
    responses=_READ,
)
def code_availability(
    code: str = Query(max_length=60, description="Code to check; case-insensitive."),
    campaign_id: UUID | None = Query(None, description="When changing a campaign's code, that campaign."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
):
    problem = campaigns.code_problem(db, code, campaign_id=campaign_id)
    return CodeAvailability(code=code.strip().upper(), available=problem is None, reason=problem)


@router.get(
    "/{campaign_id}", response_model=MarketingCampaignData, summary="Get a marketing campaign",
    description=(
        "All settings, the live code and its history, share link, beneficiary account, print batches with their "
        "links, expenses and sign-up bonus. Requires a Bearer access token for an admin with marketing.read. "
        "Request body: none."
    ),
    responses={**_READ, **_NOT_FOUND},
)
def get_campaign(
    campaign_id: UUID = Path(description="Campaign ID."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
):
    return MarketingCampaignData(**campaigns.campaign_data(db, _campaign(db, campaign_id)))


@router.patch(
    "/{campaign_id}", response_model=MarketingCampaignData, summary="Update a marketing campaign",
    description=(
        "Changes only the fields sent. New values apply to referrals accepted afterwards; referrals already "
        "accepted keep the rewards and rules they were accepted under. The slug can change only in draft. "
        "Archived campaigns cannot be edited. Requires a Bearer access token for an admin with marketing.manage."
    ),
    responses={**_WRITE, **_CONFLICT},
)
def update_campaign(
    body: MarketingCampaignUpdate,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    campaign = _campaign(db, campaign_id, for_update=True)
    before = _audit_state(db, campaign)
    changes = body.model_dump(exclude_unset=True)
    if body.signup_bonus is not None:
        changes["signup_bonus"] = body.signup_bonus.model_dump(exclude_unset=True)
    _write(db, request, admin, "marketing.campaign.update", "marketing_campaign", campaign.id,
           lambda: campaigns.update_campaign(db, campaign, changes), before=before,
           after=lambda c: _audit_state(db, c))
    db.refresh(campaign)
    return MarketingCampaignData(**campaigns.campaign_data(db, campaign))


def _transition(action: str, summary: str, detail: str):
    def handler(
        request: Request,
        campaign_id: UUID = Path(description="Campaign ID."),
        db: Session = Depends(get_db),
        admin: AdminUser = Depends(require_permission("marketing.manage")),
    ):
        campaign = _campaign(db, campaign_id, for_update=True)
        before = {"status": campaign.status}
        _write(db, request, admin, f"marketing.campaign.{action}", "marketing_campaign", campaign.id,
               lambda: campaigns.transition(db, campaign, action), before=before,
               after=lambda c: {"status": c.status})
        db.refresh(campaign)
        return MarketingCampaignData(**campaigns.campaign_data(db, campaign))

    router.add_api_route(
        f"/{{campaign_id}}/{action}", handler, methods=["POST"], response_model=MarketingCampaignData,
        summary=summary, description=f"{detail} Requires a Bearer access token for an admin with marketing.manage. "
                                     "Request body: none.",
        responses={**_WRITE, **_CONFLICT}, name=f"{action}_campaign",
    )


_transition("activate", "Activate a campaign",
            "Starts accepting referrals with the campaign code. Checks the reward account, dates and timezone first.")
_transition("pause", "Pause a campaign",
            "Stops accepting new referrals. Referrals already accepted can still qualify and be rewarded.")
_transition("complete", "Complete a campaign",
            "Ends the campaign. Accepted referrals can still qualify within their window; it can be reactivated.")
_transition("archive", "Archive a campaign",
            "Hides the campaign from the default list and makes it read-only. Accepted referrals still qualify.")


@router.post(
    "/{campaign_id}/code", response_model=MarketingCampaignData, summary="Change a campaign's code",
    description=(
        "Replaces the public code with a custom or generated one while the campaign is a draft or paused. The old "
        "code stops working and is never reused; referrals made with it keep it. Links and QR codes must be "
        "printed again. Requires a Bearer access token for an admin with marketing.manage."
    ),
    responses={**_WRITE, **_CONFLICT},
)
def change_code(
    body: CodeChangeRequest,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    campaign = _campaign(db, campaign_id, for_update=True)
    current = campaigns.active_code(db, campaign.id)
    before = {"referral_code": current.code if current else None}
    _write(db, request, admin, "marketing.campaign.code_change", "marketing_campaign", campaign.id,
           lambda: campaigns.change_code(db, campaign, body.referral_code, admin_id=admin.id), before=before,
           after=lambda code: {"referral_code": code.code})
    db.refresh(campaign)
    return MarketingCampaignData(**campaigns.campaign_data(db, campaign))


# --- batches and expenses -----------------------------------------------------------


@router.post(
    "/{campaign_id}/batches", response_model=BatchData, status_code=status.HTTP_201_CREATED,
    summary="Add a print or distribution batch",
    description=(
        "A batch is a set of printed QR codes or a distribution drop. Its utm_content goes into the batch's link "
        "so clicks and sign-ups can be compared between batches; it cannot change later. Requires a Bearer access "
        "token for an admin with marketing.manage."
    ),
    responses={**_WRITE, **_CONFLICT},
)
def add_batch(
    body: BatchCreate,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    campaign = _campaign(db, campaign_id, for_update=True)
    batch = _write(db, request, admin, "marketing.campaign.batch_create", "marketing_campaign_batch", lambda b: b.id,
                   lambda: campaigns.add_batch(db, campaign, body.model_dump(), admin_id=admin.id),
                   after=lambda b: {"campaign_id": str(campaign.id), **body.model_dump()})
    code = campaigns.active_code(db, campaign.id)
    return BatchData(**campaigns.batch_data(campaign, code.code if code else None, batch))


@router.patch(
    "/{campaign_id}/batches/{batch_id}", response_model=BatchData, summary="Update a batch",
    description=(
        "Changes a batch's name, location, quantity or notes. utm_content is fixed because it is printed. "
        "Requires a Bearer access token for an admin with marketing.manage."
    ),
    responses={**_WRITE, 404: {"description": "Campaign or batch not found."}},
)
def update_batch(
    body: BatchUpdate,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    batch_id: UUID = Path(description="Batch ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    campaign = _campaign(db, campaign_id)
    batch = db.scalar(select(MarketingCampaignBatch).where(
        MarketingCampaignBatch.id == batch_id, MarketingCampaignBatch.campaign_id == campaign.id,
    ).with_for_update())
    if batch is None:
        raise LocalizedHTTPException(404, "marketing_campaign.batch_not_found")
    if campaign.status == "archived":
        raise _error(CampaignError(409, "marketing_campaign.archived", "archived campaigns cannot be edited"))
    fields = ("name", "distribution_location", "quantity_distributed", "notes")
    before = {name: getattr(batch, name) for name in fields}
    changes = body.model_dump(exclude_unset=True)
    _write(db, request, admin, "marketing.campaign.batch_update", "marketing_campaign_batch", batch.id,
           lambda: campaigns.update_batch(db, batch, changes), before=before,
           after=lambda b: {name: getattr(b, name) for name in fields})
    db.refresh(batch)
    code = campaigns.active_code(db, campaign.id)
    return BatchData(**campaigns.batch_data(campaign, code.code if code else None, batch))


def _expense_data(expense: MarketingCampaignExpense) -> ExpenseData:
    return ExpenseData(id=expense.id, amount=expense.amount, incurred_on=expense.incurred_on, category=expense.category,
                       description=expense.description, voided_at=expense.voided_at, void_reason=expense.void_reason,
                       created_at=expense.created_at)


@router.post(
    "/{campaign_id}/expenses", response_model=ExpenseData, status_code=status.HTTP_201_CREATED,
    summary="Record a campaign expense",
    description=(
        "Adds money spent on the campaign (printing, influencer fee and so on), in rupees, used for net "
        "contribution and ROI. Expenses are never deleted; void a wrong one. Requires a Bearer access token for "
        "an admin with marketing.manage."
    ),
    responses=_WRITE,
)
def add_expense(
    body: ExpenseCreate,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    campaign = _campaign(db, campaign_id)
    expense = _write(db, request, admin, "marketing.campaign.expense_create", "marketing_campaign_expense",
                     lambda e: e.id, lambda: campaigns.add_expense(db, campaign, body.model_dump(), admin_id=admin.id),
                     after=lambda e: {"campaign_id": str(campaign.id), "amount": str(e.amount),
                                      "incurred_on": e.incurred_on.isoformat(), "category": e.category,
                                      "description": e.description})
    db.refresh(expense)
    return _expense_data(expense)


@router.post(
    "/{campaign_id}/expenses/{expense_id}/void", response_model=ExpenseData, summary="Void a campaign expense",
    description=(
        "Marks an expense as entered by mistake. It stays visible but no longer counts. Requires a Bearer access "
        "token for an admin with marketing.manage."
    ),
    responses={**_WRITE, 404: {"description": "Campaign or expense not found."},
               409: {"description": "Already voided."}},
)
def void_expense(
    body: ExpenseVoidRequest,
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    expense_id: UUID = Path(description="Expense ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.manage")),
):
    expense = db.scalar(select(MarketingCampaignExpense).where(
        MarketingCampaignExpense.id == expense_id, MarketingCampaignExpense.campaign_id == campaign_id,
    ).with_for_update())
    if expense is None:
        raise LocalizedHTTPException(404, "marketing_campaign.expense_not_found")
    _write(db, request, admin, "marketing.campaign.expense_void", "marketing_campaign_expense", expense.id,
           lambda: campaigns.void_expense(db, expense, admin_id=admin.id, reason=body.reason),
           before={"voided_at": None}, after=lambda e: {"voided_at": e.voided_at.isoformat(), "reason": e.void_reason})
    db.refresh(expense)
    return _expense_data(expense)


# --- analytics -----------------------------------------------------------------------


@router.get(
    "/{campaign_id}/analytics", response_model=CampaignAnalytics, summary="Campaign analytics",
    description=(
        "Funnel, money and a daily series for the optional period, with an optional breakdown by batch, "
        "utm_source, utm_medium or utm_content, or of link clicks by click_source, device, country or city "
        "(approximate, from Cloudflare). Clicks and first opens count when they happened; registrations "
        "and later activity are a cohort of users who registered in the period. Observed values come from "
        "recorded events and ledgers; estimated values are labelled and explained in definitions. At most 366 "
        "days. Requires a Bearer access token for an admin with marketing.read. Request body: none."
    ),
    responses={**_READ, **_NOT_FOUND, 422: {"description": "Invalid or too long period."}},
)
def get_analytics(
    campaign_id: UUID = Path(description="Campaign ID."),
    date_from: datetime | None = Query(None, description="Period start (ISO 8601)."),
    date_to: datetime | None = Query(None, description="Period end, exclusive (ISO 8601)."),
    group_by: Literal["batch", "utm_source", "utm_medium", "utm_content", "click_source", "device", "country",
                      "city"] | None = Query(
        None, description="Optional breakdown: batch, utm_source, utm_medium, utm_content, or for link clicks "
                          "only click_source, device, country or city (top 200)."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
):
    start, end = _period(date_from, date_to)
    campaign = _campaign(db, campaign_id)
    return CampaignAnalytics(**campaigns.campaign_analytics(db, campaign, date_from=start, date_to=end, group_by=group_by))


@router.get(
    "/{campaign_id}/events", response_model=CampaignEventList, summary="Campaign tracking events",
    description=(
        "Clicks, first opens, registrations, qualifications, rewards and rejections recorded for the campaign, "
        "newest first. Hashes and IP data are never returned. Requires a Bearer access token for an admin with "
        "marketing.read. Request body: none."
    ),
    responses={**_READ, **_NOT_FOUND},
)
def get_events(
    campaign_id: UUID = Path(description="Campaign ID."),
    event_type: str | None = Query(None, max_length=40, description="Only events of this type, e.g. link_opened."),
    page: int = Query(1, ge=1, description="One-based page number."),
    limit: int = Query(50, ge=1, le=200, description="Rows per page, up to 200."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("marketing.read")),
):
    _campaign(db, campaign_id)
    return CampaignEventList(**campaigns.list_events(db, campaign_id, page=page, limit=limit, event_type=event_type))


@router.get(
    "/{campaign_id}/referrals", response_model=AdminReferralList, summary="Referrals from a campaign",
    description=(
        "The campaign's referrals with both participants, the rewards fixed at sign-up, status and fraud flags. "
        "Shows users' names and emails, so it requires referrals.read as well as marketing.read. Approve or "
        "reject held ones with the referral review endpoints. Request body: none."
    ),
    responses={**_READ, **_NOT_FOUND},
)
def get_campaign_referrals(
    campaign_id: UUID = Path(description="Campaign ID."),
    status_filter: Literal["pending", "registered", "qualified", "rewarded", "rejected", "expired"] | None = Query(
        None, alias="status", description="Only referrals in this status."),
    flagged: bool | None = Query(None, description="True for referrals with fraud signals, false for clean ones."),
    page: int = Query(1, ge=1, description="One-based page number."),
    limit: int = Query(25, ge=1, le=100, description="Rows per page, up to 100."),
    db: Session = Depends(get_db),
    _marketing: AdminUser = Depends(require_permission("marketing.read")),
    _referrals: AdminUser = Depends(require_permission("referrals.read")),
):
    _campaign(db, campaign_id)
    return AdminReferralList(**admin_referral_service.list_referrals(
        db, page=page, limit=limit, sort_by="created_at", sort_order="desc", search=None, status=status_filter,
        flagged=flagged, source=None, date_from=None, date_to=None, campaign_id=campaign_id,
    ))


@router.get(
    "/{campaign_id}/export.csv", summary="Export campaign registrations as CSV",
    description=(
        "One row per user attributed to the campaign in the optional period (up to 50,000): source, outcome, "
        "batch and UTM tags, referral status, coins credited and purchases. User IDs only, no names or emails. "
        "Formula-safe cells; the export is audited. Requires a Bearer access token for an admin with "
        "marketing.read. Request body: none."
    ),
    response_class=Response,
    responses={
        200: {"description": "CSV download.", "content": {"text/csv": {
            "schema": {"type": "string"}, "example": ",".join(campaigns.EXPORT_COLUMNS) + "\n"}}},
        **_READ, **_NOT_FOUND,
    },
)
def export_campaign(
    request: Request,
    campaign_id: UUID = Path(description="Campaign ID."),
    date_from: datetime | None = Query(None, description="Registered at or after (ISO 8601)."),
    date_to: datetime | None = Query(None, description="Registered before (ISO 8601)."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("marketing.read")),
):
    start, end = _period(date_from, date_to)
    campaign = _campaign(db, campaign_id)
    content = campaigns.export_csv(db, campaign, date_from=start, date_to=end)
    record_admin_write(db, admin_id=admin.id, action="marketing.campaign.export", target_type="marketing_campaign",
                       target_id=campaign.id, after={"date_from": start.isoformat() if start else None,
                                                     "date_to": end.isoformat() if end else None},
                       ip_address=_ip(request))
    db.commit()
    return Response(content=content, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="emotalker-campaign-{campaign.slug}.csv"'})
