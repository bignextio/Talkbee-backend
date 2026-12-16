"""Admin analytics and configuration for personalized offers: /api/v1/admin/offers."""

import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import (
    OFFER_RULES,
    OPEN_OFFER_STATUSES,
    OfferRuleConfig,
    PersonalizedOfferEvent,
    PromotionalOffer,
    UserPersonalizedOffer,
)
from app.models.user import User
from app.schemas.offer import (
    AdminUserOfferData,
    AdminUserOfferPage,
    OfferAnalyticsData,
    OfferEventData,
    OfferGenerationData,
    OfferQuery,
    OfferRuleAnalytics,
    OfferRuleData,
    OfferRuleMatchData,
    OfferRuleUpdate,
    OfferSettingsData,
    OfferSettingsUpdate,
    OfferUserPreviewData,
    PromotionalOfferData,
    PromotionalOfferUpdate,
)
from app.services.admin_audit_service import record_admin_write
from app.services.personalized_offer_service import (
    PersonalizedOfferService,
    validate_template,
    validate_thresholds,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/offers", tags=["Admin Offers"])

_READ = {401: {"description": "Admin authentication required."}, 403: {"description": "Missing offers.read permission."}}
_WRITE = {
    401: {"description": "Admin authentication required."},
    403: {"description": "Missing offers.manage permission."},
    422: {"description": "Invalid configuration."},
}


def _bad_request(message: str):
    raise LocalizedHTTPException(status_code=422, message_key="offers.admin.invalid_config",
                                 message_params={"reason": message})


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _snapshot(model, fields) -> dict:
    data = {}
    for name in fields:
        value = getattr(model, name)
        data[name] = value if isinstance(value, (int, bool, str, dict, list, type(None))) else str(value)
    return data


# --- analytics -------------------------------------------------------------------


@router.get(
    "/analytics", response_model=OfferAnalyticsData, summary="Offer analytics",
    description=(
        "Funnel and revenue figures for offers generated in the optional UTC date range: generated, "
        "active, viewed, clicked, converted, expired; click-through and conversion rates; promotional "
        "coins credited; revenue and discount from offer purchases; and per-rule results, most "
        "conversions first. Requires offers.read."
    ),
    responses=_READ,
)
def offer_analytics(
    date_from: datetime | None = Query(None, description="Include offers generated at or after this time."),
    date_to: datetime | None = Query(None, description="Include offers generated before this time."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> OfferAnalyticsData:
    now = datetime.now(timezone.utc)
    conditions = []
    if date_from is not None:
        conditions.append(UserPersonalizedOffer.generated_at >= date_from)
    if date_to is not None:
        conditions.append(UserPersonalizedOffer.generated_at < date_to)
    where = and_(*conditions) if conditions else True

    def count_if(condition):
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    offer = UserPersonalizedOffer
    columns = (
        func.count(offer.id),
        count_if(offer.status.in_(OPEN_OFFER_STATUSES) & (offer.expires_at > now)),
        count_if(offer.viewed_at.is_not(None)),
        count_if(offer.clicked_at.is_not(None)),
        count_if(offer.status == "converted"),
        count_if(offer.status == "expired"),
        count_if(offer.status == "dismissed"),
        count_if(offer.status == "cancelled"),
    )
    totals = db.execute(select(*columns).where(where)).one()
    by_rule = {row[0]: row[1:] for row in db.execute(
        select(offer.target_rule, *columns).where(where).group_by(offer.target_rule)
    ).all()}

    paid = and_(
        CoinPurchase.payment_status == "paid",
        CoinPurchase.personalized_offer_id == offer.id,
        where,
    )
    money_columns = (
        func.coalesce(func.sum(CoinPurchase.amount), 0),
        func.coalesce(func.sum(CoinPurchase.offer_bonus_coins), 0),
        func.coalesce(func.sum(CoinPurchase.original_amount - CoinPurchase.amount), 0),
    )
    revenue, promo_coins, discount = db.execute(select(*money_columns).select_from(offer).join(CoinPurchase, paid)).one()
    money_by_rule = {row[0]: row[1:] for row in db.execute(
        select(offer.target_rule, *money_columns).select_from(offer).join(CoinPurchase, paid).group_by(offer.target_rule)
    ).all()}

    rules = []
    for rule in OFFER_RULES:
        generated, _active, viewed, clicked, converted, expired, dismissed, _cancelled = by_rule.get(rule, (0,) * 8)
        rule_revenue, rule_coins, _ = money_by_rule.get(rule, (0, 0, 0))
        rules.append(OfferRuleAnalytics(
            rule_key=rule, generated=generated, viewed=viewed, clicked=clicked, converted=converted,
            expired=expired, dismissed=dismissed,
            click_through_rate=_ratio(clicked, viewed), conversion_rate=_ratio(converted, viewed),
            revenue=float(rule_revenue), promotional_coins=int(rule_coins),
        ))
    rules.sort(key=lambda item: (-item.converted, -item.revenue, item.rule_key))

    generated, active, viewed, clicked, converted, expired, dismissed, cancelled = totals
    return OfferAnalyticsData(
        date_from=date_from, date_to=date_to,
        total_generated=generated, active=active, viewed=viewed, clicked=clicked, converted=converted,
        expired=expired, dismissed=dismissed, cancelled=cancelled,
        click_through_rate=_ratio(clicked, viewed),
        conversion_rate=_ratio(converted, viewed),
        generated_conversion_rate=_ratio(converted, generated),
        promotional_coins_distributed=int(promo_coins),
        revenue=float(revenue),
        discount_given=float(discount),
        rules=rules,
    )


# --- settings --------------------------------------------------------------------


_SETTINGS_FIELDS = tuple(OfferSettingsUpdate.model_fields)


@router.get(
    "/settings", response_model=OfferSettingsData, summary="Get offer engine settings",
    description="Global limits: daily and active caps, bonus and discount limits, cadence. Requires offers.read.",
    responses=_READ,
)
def get_offer_settings(
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> OfferSettingsData:
    settings = PersonalizedOfferService(db).settings()
    db.commit()
    return OfferSettingsData.model_validate(settings)


@router.patch(
    "/settings", response_model=OfferSettingsData, summary="Update offer engine settings",
    description="Changes only the fields sent. Applies to offers generated afterwards. Requires offers.manage.",
    responses=_WRITE,
)
def update_offer_settings(
    body: OfferSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("offers.manage")),
) -> OfferSettingsData:
    settings = PersonalizedOfferService(db).settings()
    before = _snapshot(settings, _SETTINGS_FIELDS)
    for name, value in body.model_dump(exclude_unset=True).items():
        if value is None:
            _bad_request(f"{name} cannot be null")
        setattr(settings, name, value)
    record_admin_write(db, admin_id=admin.id, action="offers.settings.update", target_type="offer_settings",
                       target_id=1, before=before, after=_snapshot(settings, _SETTINGS_FIELDS),
                       ip_address=request.client.host if request.client else None)
    try:
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        _bad_request(type(exc).__name__)
    return OfferSettingsData.model_validate(settings)


# --- rules -----------------------------------------------------------------------


_RULE_FIELDS = (
    "is_enabled", "priority", "bonus_percentage", "discount_percentage", "max_bonus_coins", "validity_minutes",
    "cooldown_hours", "eligible_package_ids", "thresholds", "title_template", "description_template",
)


@router.get(
    "/rules", response_model=list[OfferRuleData], summary="List offer rules",
    description="Every recommendation rule with its thresholds and benefit, by priority. Requires offers.read.",
    responses=_READ,
)
def list_offer_rules(
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> list[OfferRuleData]:
    rules = PersonalizedOfferService(db).rules()
    db.commit()
    return [OfferRuleData.model_validate(rule) for rule in rules]


@router.patch(
    "/rules/{rule_key}", response_model=OfferRuleData, summary="Update an offer rule",
    description=(
        "Changes a rule's thresholds, bonus or discount percentage, bonus cap, validity, cooldown, "
        "priority, eligible packages or text templates. Templates may use {bonus_percentage}, "
        "{discount_percentage}, {bonus_coins}, {package_name}, {total_coins} and {coin_amount}. "
        "Requires offers.manage."
    ),
    responses={**_WRITE, 404: {"description": "Unknown rule."}},
)
def update_offer_rule(
    body: OfferRuleUpdate,
    request: Request,
    rule_key: str = Path(description=f"One of: {', '.join(OFFER_RULES)}."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("offers.manage")),
) -> OfferRuleData:
    if rule_key not in OFFER_RULES:
        raise LocalizedHTTPException(status_code=404, message_key="common.not_found")
    PersonalizedOfferService(db).rules()
    rule = db.get(OfferRuleConfig, rule_key)
    before = _snapshot(rule, _RULE_FIELDS)
    changes = body.model_dump(exclude_unset=True)
    try:
        if "thresholds" in changes and changes["thresholds"] is not None:
            rule.thresholds = validate_thresholds(rule_key, {**(rule.thresholds or {}), **changes["thresholds"]})
        for field in ("title_template", "description_template"):
            if changes.get(field) is not None:
                validate_template(changes[field])
                setattr(rule, field, changes[field])
    except ValueError as exc:
        _bad_request(str(exc))
    if changes.get("clear_templates"):
        rule.title_template = rule.description_template = None
    if changes.get("clear_max_bonus_coins"):
        rule.max_bonus_coins = None
    if "eligible_package_ids" in changes:
        ids = changes["eligible_package_ids"] or []
        if ids:
            found = set(db.scalars(select(CoinPackage.id).where(CoinPackage.id.in_(ids))))
            missing = [str(value) for value in ids if value not in found]
            if missing:
                _bad_request(f"Unknown package ids: {', '.join(missing)}")
        rule.eligible_package_ids = [str(value) for value in ids] or None
    for field in ("is_enabled", "priority", "bonus_percentage", "discount_percentage", "max_bonus_coins",
                  "validity_minutes", "cooldown_hours"):
        if field in changes:
            if changes[field] is None:
                _bad_request(f"{field} cannot be null")
            setattr(rule, field, changes[field])
    if rule.bonus_percentage <= 0 and rule.discount_percentage <= 0:
        _bad_request("A rule needs a bonus or a discount")
    record_admin_write(db, admin_id=admin.id, action="offers.rule.update", target_type="offer_rule",
                       target_id=rule_key, before=before, after=_snapshot(rule, _RULE_FIELDS),
                       ip_address=request.client.host if request.client else None)
    try:
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        _bad_request(type(exc).__name__)
    db.refresh(rule)
    return OfferRuleData.model_validate(rule)


# --- campaigns -------------------------------------------------------------------


@router.get(
    "/campaigns", response_model=list[PromotionalOfferData], summary="List offer campaigns",
    description="Campaigns (one per rule and package) created by the engine. Requires offers.read.",
    responses=_READ,
)
def list_campaigns(
    target_rule: str | None = Query(None, description="Filter by rule."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> list[PromotionalOfferData]:
    query = select(PromotionalOffer).order_by(PromotionalOffer.target_rule, PromotionalOffer.original_price)
    if target_rule:
        query = query.where(PromotionalOffer.target_rule == OfferQuery(target_rule=target_rule).target_rule)
    return [PromotionalOfferData.model_validate(row) for row in db.scalars(query)]


@router.patch(
    "/campaigns/{campaign_id}", response_model=PromotionalOfferData, summary="Enable or disable a campaign",
    description=(
        "Disabling stops new offers for this rule and package and cancels its open user offers. "
        "Purchases already started are still honored. Requires offers.manage."
    ),
    responses={**_WRITE, 404: {"description": "Campaign not found."}},
)
def update_campaign(
    body: PromotionalOfferUpdate,
    request: Request,
    campaign_id: UUID = Path(description="Campaign id."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("offers.manage")),
) -> PromotionalOfferData:
    campaign = db.scalar(select(PromotionalOffer).where(PromotionalOffer.id == campaign_id).with_for_update())
    if campaign is None:
        raise LocalizedHTTPException(status_code=404, message_key="common.not_found")
    before = {"is_active": campaign.is_active}
    campaign.is_active = body.is_active
    cancelled = 0
    if not body.is_active:
        cancelled = PersonalizedOfferService(db).cancel_open_for_campaign(campaign.id, f"admin:{admin.id}")
    record_admin_write(db, admin_id=admin.id, action="offers.campaign.update", target_type="promotional_offer",
                       target_id=campaign.id, before=before,
                       after={"is_active": campaign.is_active, "cancelled_user_offers": cancelled},
                       ip_address=request.client.host if request.client else None)
    db.commit()
    db.refresh(campaign)
    return PromotionalOfferData.model_validate(campaign)


# --- user offers -----------------------------------------------------------------


@router.get(
    "/user-offers", response_model=AdminUserOfferPage, summary="List user offers",
    description="Pages through generated offers, newest first, with optional filters. Requires offers.read.",
    responses=_READ,
)
def list_user_offers(
    user_id: UUID | None = Query(None, description="Filter by user."),
    status: str | None = Query(None, description="Filter by status."),
    target_rule: str | None = Query(None, description="Filter by rule."),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> AdminUserOfferPage:
    try:
        filters = OfferQuery(status=status, target_rule=target_rule)
    except ValueError as exc:
        _bad_request(str(exc))
    query = select(UserPersonalizedOffer)
    if user_id is not None:
        query = query.where(UserPersonalizedOffer.user_id == user_id)
    if filters.status:
        query = query.where(UserPersonalizedOffer.status == filters.status)
    if filters.target_rule:
        query = query.where(UserPersonalizedOffer.target_rule == filters.target_rule)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(UserPersonalizedOffer.generated_at.desc(), UserPersonalizedOffer.id.desc())
        .offset((page - 1) * limit).limit(limit)
    ).all()
    return AdminUserOfferPage(
        items=[AdminUserOfferData.model_validate(row) for row in rows], total=total, page=page, limit=limit,
    )


@router.get(
    "/user-offers/{offer_id}/events", response_model=list[OfferEventData], summary="Offer audit trail",
    description="Generation, views, clicks, purchase attempts, conversion and expiry of one offer. Requires offers.read.",
    responses={**_READ, 404: {"description": "Offer not found."}},
)
def list_offer_events(
    offer_id: UUID = Path(description="User offer id."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> list[OfferEventData]:
    if db.get(UserPersonalizedOffer, offer_id) is None:
        raise LocalizedHTTPException(status_code=404, message_key="common.not_found")
    rows = db.scalars(
        select(PersonalizedOfferEvent).where(PersonalizedOfferEvent.user_offer_id == offer_id)
        .order_by(PersonalizedOfferEvent.created_at, PersonalizedOfferEvent.id)
    )
    return [OfferEventData.model_validate(row) for row in rows]


def _user_or_404(db: Session, user_id: UUID) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise LocalizedHTTPException(status_code=404, message_key="common.user_not_found")
    return user


@router.get(
    "/users/{user_id}/preview", response_model=OfferUserPreviewData, summary="Preview a user's offer analysis",
    description=(
        "Computes the user's wallet, call and engagement profile and lists the rules that match now, "
        "without creating an offer. Requires offers.read."
    ),
    responses={**_READ, 404: {"description": "User not found."}},
)
def preview_user(
    user_id: UUID = Path(description="User id."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("offers.read")),
) -> OfferUserPreviewData:
    service = PersonalizedOfferService(db)
    if not service.account_available(user_id):
        raise LocalizedHTTPException(status_code=404, message_key="common.user_not_found")
    profile, matches = service.preview(user_id)
    db.commit()
    return OfferUserPreviewData(
        profile=profile.to_dict(),
        matching_rules=[
            OfferRuleMatchData(rule_key=m.rule_key, package_id=m.package.id, package_name=m.package.name,
                               variant=m.variant, reason=m.reason)
            for m in matches
        ],
    )


@router.post(
    "/users/{user_id}/generate", response_model=OfferGenerationData, summary="Generate an offer for a user now",
    description=(
        "Runs the engine for one user immediately, with every cap, cooldown and duplicate check the "
        "background job applies. Requires offers.manage."
    ),
    responses={**_WRITE, 404: {"description": "User not found."}},
)
def generate_for_user(
    request: Request,
    user_id: UUID = Path(description="User id."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("offers.manage")),
) -> OfferGenerationData:
    user = _user_or_404(db, user_id)
    result = PersonalizedOfferService(db).generate_for_user(user)
    record_admin_write(db, admin_id=admin.id, action="offers.generate", target_type="user", target_id=user_id,
                       after={"offer_id": str(result.offer.id) if result.offer else None,
                              "skipped_reason": result.skipped_reason},
                       ip_address=request.client.host if request.client else None)
    db.commit()
    return OfferGenerationData(
        generated=result.offer is not None,
        skipped_reason=result.skipped_reason,
        matching_rules=result.matches,
        offer=AdminUserOfferData.model_validate(result.offer) if result.offer else None,
    )
