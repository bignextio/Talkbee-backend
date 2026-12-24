"""Admin Referral Management (/api/v1/admin/referrals).

Settings changes, approvals, rejections and exports are written to the admin
audit log. Approval credits through the same idempotent path as automatic
rewards, so a referral can never be paid twice.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.schemas.referral_program import (
    AdminReferralDetail,
    AdminReferralList,
    AdminReferralRejectRequest,
    AdminReferralStats,
    ReferralSettingsData,
    ReferralSettingsUpdate,
)
from app.services import admin_referral_service, referral_service
from app.services.admin_audit_service import record_admin_write

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/referrals", tags=["Admin Referrals"])

_READ = {401: {"description": "Admin authentication required."}, 403: {"description": "Missing referrals.read permission."}}
_WRITE = {401: {"description": "Admin authentication required."}, 403: {"description": "Missing referrals.manage permission."}}
_STATUSES = Literal["pending", "registered", "qualified", "rewarded", "rejected", "expired"]
_SOURCES = Literal["install_referrer", "link", "manual", "signup", "legacy_utm"]
MAX_STATS_DAYS = 366


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _snapshot(cfg) -> dict:
    data = ReferralSettingsData.model_validate(cfg).model_dump(mode="json")
    data.pop("updated_at", None)
    return data


def _storage(exc: SQLAlchemyError):
    logger.warning("Admin referral write failed (%s)", type(exc).__name__)
    return LocalizedHTTPException(503, "referral.storage_unavailable")


def _filters(
    search: str | None = Query(None, max_length=200, description="Referral code, user or referral UUID, or part of a name or email."),
    status: _STATUSES | None = Query(None, description="Only referrals in this status."),
    flagged: bool | None = Query(None, description="True for referrals with fraud signals, false for clean ones."),
    source: _SOURCES | None = Query(None, description="How the referral was attributed."),
    date_from: datetime | None = Query(None, description="Created at or after (ISO 8601)."),
    date_to: datetime | None = Query(None, description="Created before (ISO 8601)."),
    kind: Literal["organic", "campaign"] | None = Query(None, description="organic for friends' codes, campaign for marketing campaigns."),
    campaign_id: UUID | None = Query(None, description="Only referrals from this marketing campaign."),
) -> dict:
    return {"search": search, "status": status, "flagged": flagged, "source": source,
            "date_from": date_from, "date_to": date_to, "kind": kind, "campaign_id": campaign_id}


@router.get(
    "/settings", response_model=ReferralSettingsData, summary="Get referral program settings",
    description=(
        "Returns reward amounts, qualification rule, limits, windows and campaign dates currently used by the "
        "referral program. Requires a Bearer access token for an admin with referrals.read. Request body: none."
    ),
    responses=_READ,
)
def get_settings(db: Session = Depends(get_db), _admin: AdminUser = Depends(require_permission("referrals.read"))):
    cfg = referral_service.get_program_settings(db)
    data = ReferralSettingsData.model_validate(cfg)
    db.commit()
    return data


@router.patch(
    "/settings", response_model=ReferralSettingsData, summary="Update referral program settings",
    description=(
        "Changes only the fields sent. New amounts apply to rewards credited from now on; the claim window "
        "applies to new signups. Turning the program off stops new referrals but lets existing ones qualify. "
        "Every change is audited. Requires a Bearer access token for an admin with referrals.manage."
    ),
    responses={**_WRITE, 422: {"description": "Invalid settings."}},
)
def update_settings(
    body: ReferralSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("referrals.manage")),
):
    cfg = referral_service.get_program_settings(db, for_update=True)
    before = _snapshot(cfg)
    changes = body.model_dump(exclude_unset=True)
    for name, value in changes.items():
        setattr(cfg, name, value)
    if cfg.campaign_start_at and cfg.campaign_end_at and cfg.campaign_end_at <= cfg.campaign_start_at:
        db.rollback()
        raise LocalizedHTTPException(422, "admin_referral.invalid_settings",
                                     message_params={"reason": "campaign_end_at must be after campaign_start_at"})
    cfg.updated_at = datetime.now(timezone.utc)
    try:
        db.flush()
        if changes:
            record_admin_write(db, admin_id=admin.id, action="referrals.settings.update", target_type="referral_settings",
                               target_id=None, before=before, after=_snapshot(cfg), ip_address=_ip(request))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise LocalizedHTTPException(422, "admin_referral.invalid_settings",
                                     message_params={"reason": "values violate program limits"}) from None
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage(exc) from exc
    db.refresh(cfg)
    return ReferralSettingsData.model_validate(cfg)


@router.get(
    "/stats", response_model=AdminReferralStats, summary="Referral funnel and performance",
    description=(
        "Funnel counts (links created, shared, opened, install attributions, registrations, qualified, rewarded, "
        "rejected, expired), coins awarded, a daily series and top referrers for the period. Link opens are clicks "
        "and are never counted as installs. Defaults to the last 30 days, at most 366. Requires a Bearer access "
        "token for an admin with referrals.read. Request body: none."
    ),
    responses={**_READ, 422: {"description": "Invalid period."}},
)
def get_stats(
    date_from: datetime | None = Query(None, description="Period start (ISO 8601); defaults to 30 days before date_to."),
    date_to: datetime | None = Query(None, description="Period end, exclusive (ISO 8601); defaults to now."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("referrals.read")),
):
    end = date_to or datetime.now(timezone.utc)
    start = date_from or end - timedelta(days=30)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if start >= end or end - start > timedelta(days=MAX_STATS_DAYS):
        raise LocalizedHTTPException(422, "marketing.invalid_period")
    return AdminReferralStats(**admin_referral_service.referral_stats(db, start, end))


@router.get(
    "", response_model=AdminReferralList, summary="List referrals",
    description=(
        "Searchable, filterable and paginated referrals with both participants, attribution, fraud flags and "
        "coins credited. Requires a Bearer access token for an admin with referrals.read. Request body: none."
    ),
    responses=_READ,
)
def list_referrals(
    filters: dict = Depends(_filters),
    page: int = Query(1, ge=1, description="One-based page number."),
    limit: int = Query(25, ge=1, le=100, description="Rows per page, up to 100."),
    sort_by: Literal["created_at", "qualified_at", "rewarded_at"] = Query("created_at", description="Sort column."),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort direction."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("referrals.read")),
):
    return AdminReferralList(**admin_referral_service.list_referrals(
        db, page=page, limit=limit, sort_by=sort_by, sort_order=sort_order, **filters,
    ))


@router.get(
    "/export.csv", summary="Export referrals as CSV",
    description=(
        "Downloads up to 50,000 referrals matching the same filters as the list, as CSV with formula-safe cells. "
        "The export is audited. Requires a Bearer access token for an admin with referrals.read. Request body: none."
    ),
    response_class=Response,
    responses={
        200: {"description": "CSV download.", "content": {"text/csv": {
            "schema": {"type": "string"},
            "example": ",".join(admin_referral_service.EXPORT_COLUMNS) + "\n",
        }}},
        **_READ,
    },
)
def export_referrals(
    request: Request,
    filters: dict = Depends(_filters),
    sort_by: Literal["created_at", "qualified_at", "rewarded_at"] = Query("created_at", description="Sort column."),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort direction."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("referrals.read")),
):
    content = admin_referral_service.export_referrals_csv(db, sort_by=sort_by, sort_order=sort_order, **filters)
    record_admin_write(
        db, admin_id=admin.id, action="referrals.export", target_type="referral_export",
        after={k: (v.isoformat() if isinstance(v, datetime) else str(v) if isinstance(v, UUID) else v)
               for k, v in filters.items()} | {
            "sort_by": sort_by, "sort_order": sort_order},
        ip_address=_ip(request),
    )
    db.commit()
    return Response(content=content, media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="emotalker-referrals.csv"'})


@router.get(
    "/{referral_id}", response_model=AdminReferralDetail, summary="Get a referral",
    description=(
        "Full referral record with both participants, fraud flags, credited rewards with their wallet "
        "transactions, lifecycle events and review history. Requires a Bearer access token for an admin with "
        "referrals.read. Request body: none."
    ),
    responses={**_READ, 404: {"description": "Referral not found."}},
)
def get_referral(
    referral_id: UUID = Path(description="Referral ID."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("referrals.read")),
):
    detail = admin_referral_service.referral_detail(db, referral_id)
    if detail is None:
        raise LocalizedHTTPException(404, "admin_referral.not_found")
    return AdminReferralDetail(**detail)


def _review(db: Session, request: Request, admin: AdminUser, referral_id: UUID, action: str, apply) -> AdminReferralDetail:
    try:
        before = admin_referral_service.referral_detail(db, referral_id)
        referral = apply()
        record_admin_write(
            db, admin_id=admin.id, action=action, target_type="referral", target_id=referral.id,
            before={"status": before["status"]} if before else None,
            after={"status": referral.status, "rejection_reason": referral.rejection_reason},
            ip_address=_ip(request),
        )
        db.commit()
    except referral_service.ReferralReviewError as exc:
        db.rollback()
        raise LocalizedHTTPException(exc.status_code, exc.key) from None
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage(exc) from exc
    return AdminReferralDetail(**admin_referral_service.referral_detail(db, referral_id))


@router.post(
    "/{referral_id}/approve", response_model=AdminReferralDetail, summary="Approve a held referral",
    description=(
        "Releases a qualified referral that was held for review and credits both users once, with wallet "
        "transactions. Repeating the call returns 409 and never pays again. Audited. Request body: none. "
        "Requires a Bearer access token for an admin with referrals.manage."
    ),
    responses={**_WRITE, 404: {"description": "Referral not found."},
               409: {"description": "Referral is not awaiting approval, or a participant is inactive."}},
)
def approve(
    request: Request,
    referral_id: UUID = Path(description="Referral ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("referrals.manage")),
):
    return _review(db, request, admin, referral_id, "referrals.approve",
                   lambda: referral_service.approve_referral(db, referral_id, admin.id))


@router.post(
    "/{referral_id}/reject", response_model=AdminReferralDetail, summary="Reject a referral",
    description=(
        "Rejects a referral that has not been rewarded, so it can never pay out. Rewarded referrals cannot be "
        "rejected. The reason is internal. Audited. Request body: reason. Requires a Bearer access token for an "
        "admin with referrals.manage."
    ),
    responses={**_WRITE, 404: {"description": "Referral not found."},
               409: {"description": "Referral was already rewarded, rejected or expired."}},
)
def reject(
    body: AdminReferralRejectRequest,
    request: Request,
    referral_id: UUID = Path(description="Referral ID."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("referrals.manage")),
):
    return _review(db, request, admin, referral_id, "referrals.reject",
                   lambda: referral_service.reject_referral(db, referral_id, admin.id, body.reason.strip()))
