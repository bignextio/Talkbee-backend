"""Refer & Earn API for the app (/api/v1/referrals).

Coins are only ever credited by the server after a trusted qualifying event;
nothing here accepts reward amounts or reward claims from the client. The older
/referrals/* routes stay available unchanged for existing app builds.
"""

import hmac
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from redis.exceptions import RedisError
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from app.core.client_ip import client_ip
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.referral import Referral, ReferralReward
from app.models.user import User
from app.schemas.referral import ReferralClaimResponse, ReferralCodeRequest, ReferralData
from app.schemas.referral_program import (
    MyReferralProgramResponse,
    ReferralAckResponse,
    ReferralFirstOpenRequest,
    ReferralHistoryV1Response,
    ReferralLinkOpenedRequest,
    ReferralShareEventRequest,
    ReferralValidationV1Response,
)
from app.services import marketing_campaign_service, referral_service
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/referrals", tags=["Referrals"])

_STORAGE = {503: {"description": "Referral storage unavailable."}}
_LIMITED = {429: {"description": "Too many referral requests; retry later."}}

# Users see a simple status; review holds and rejection reasons stay internal.
_USER_STATUS = {
    "pending": "pending", "registered": "pending", "qualified": "qualified",
    "rewarded": "rewarded", "rejected": "rejected", "expired": "expired",
}


def _first_name(name: str | None) -> str | None:
    if not name or not name.strip():
        return None
    return name.strip().split()[0][:40]


def _storage_error(exc: SQLAlchemyError, what: str):
    logger.warning("Referral %s failed (%s)", what, type(exc).__name__)
    return LocalizedHTTPException(503, "referral.storage_unavailable")


def rate_limit(kind: str):
    """Per-user limiter for code checks, claims and share events.

    Fails open when Redis is unavailable: claims are still protected by row
    locks, unique constraints and the claim window.
    """

    async def check(request: Request, user: User = Depends(get_current_user)) -> None:
        redis = getattr(request.app.state, "redis", None)
        if redis is None:
            return
        try:
            allowed, retry_after = await redis.eval(
                RATE_LIMIT_SCRIPT, 1, f"talkbee:referral:{kind}:{user.id}",
                settings.REFERRAL_RATE_LIMIT_MAX_REQUESTS, settings.REFERRAL_RATE_LIMIT_WINDOW_SECONDS,
            )
            allowed, retry_after = int(allowed), max(1, int(retry_after))
        except (RedisError, TypeError, ValueError) as exc:
            logger.warning("Referral rate limiter unavailable (%s)", type(exc).__name__)
            return
        if allowed != 1:
            raise LocalizedHTTPException(429, "referral.rate_limited", headers={"Retry-After": str(retry_after)})

    return check


@router.get(
    "/me", response_model=MyReferralProgramResponse, summary="Get my Refer & Earn overview",
    description=(
        "Returns the authenticated user's referral code and share link, the current reward amounts and "
        "qualification rule set by admins, the user's referral statistics, and whether this account may "
        "still enter a friend's code. Request body: none. Bearer access token required."
    ),
    responses=_STORAGE,
)
def get_my_program(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    try:
        code = referral_service.get_user_code(db, current_user.id)
        cfg = referral_service.get_program_settings(db)
        link = referral_service.referral_link(code.referral_code)
        referral_service.record_event(db, "link_created", code=code.referral_code, user_id=current_user.id)
        counts = db.execute(
            select(
                func.count(),
                func.count().filter(Referral.status.in_(["pending", "registered", "qualified"])),
                func.count().filter(Referral.status == "rewarded"),
                func.count().filter(Referral.status.in_(["rejected", "expired"])),
            ).where(Referral.referrer_user_id == current_user.id)
        ).one()
        earned = db.scalar(select(func.coalesce(func.sum(ReferralReward.coins), 0)).where(
            ReferralReward.user_id == current_user.id, ReferralReward.status == "credited",
        ))
        own = db.scalar(select(Referral).where(Referral.referred_user_id == current_user.id))
        now = datetime.now(timezone.utc)
        expires = current_user.referral_claim_expires_at
        data = {
            "referral_code": code.referral_code,
            "referral_link": link,
            "is_active": code.is_active,
            "share_message": translate(
                "referral.share_message", language,
                coins=cfg.referred_user_reward_coins, link=link,
            ),
            "program": {
                "enabled": referral_service.program_open(cfg, now),
                "referrer_reward_coins": cfg.referrer_reward_coins,
                "referred_user_reward_coins": cfg.referred_user_reward_coins,
                "qualification_event": cfg.qualification_event,
                "min_call_seconds": cfg.min_call_seconds,
                "qualification_window_days": cfg.qualification_window_days,
                "campaign_end_at": cfg.campaign_end_at,
            },
            "stats": {
                "total_referrals": counts[0], "pending_referrals": counts[1],
                "rewarded_referrals": counts[2], "unsuccessful_referrals": counts[3],
                "coins_earned": earned,
            },
            "claim": {
                "can_claim": own is None and expires is not None and now < expires
                and referral_service.program_open(cfg, now),
                "claim_expires_at": expires if own is None else None,
                "referred_by_code": own.referral_code if own else None,
                "referred_status": _USER_STATUS[own.status] if own else None,
            },
        }
        response = MyReferralProgramResponse(data=data)
        db.commit()
        return response
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "overview") from exc


@router.get(
    "/history", response_model=ReferralHistoryV1Response, summary="Get my referral history",
    description=(
        "Lists referrals the authenticated user made or was invited by, newest first, with a simple status "
        "(pending, qualified, rewarded, rejected, expired), the other person's first name only and the coins "
        "this user earned. Request body: none. Bearer access token required."
    ),
    responses=_STORAGE,
)
def get_history(
    page: int = Query(1, ge=1, description="One-based page number."),
    limit: int = Query(20, ge=1, le=100, description="Maximum referrals per page, up to 100."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        owned = or_(Referral.referrer_user_id == current_user.id, Referral.referred_user_id == current_user.id)
        total = db.scalar(select(func.count()).select_from(Referral).where(owned)) or 0
        friend = aliased(User)
        friend_id = case(
            (Referral.referrer_user_id == current_user.id, Referral.referred_user_id),
            else_=Referral.referrer_user_id,
        )
        rows = db.execute(
            select(Referral, friend.name, func.coalesce(ReferralReward.coins, 0))
            .join(friend, friend.id == friend_id)
            .outerjoin(ReferralReward, (ReferralReward.referral_id == Referral.id)
                       & (ReferralReward.user_id == current_user.id) & (ReferralReward.status == "credited"))
            .where(owned)
            .order_by(Referral.created_at.desc(), Referral.id.desc())
            .offset((page - 1) * limit).limit(limit)
        ).all()
        items = [{
            "id": referral.id,
            "role": "referrer" if referral.referrer_user_id == current_user.id else "referred",
            "status": _USER_STATUS[referral.status],
            "friend_name": _first_name(name),
            "created_at": referral.created_at,
            "qualified_at": referral.qualified_at,
            "rewarded_at": referral.rewarded_at,
            "coins_earned": coins,
        } for referral, name, coins in rows]
        return ReferralHistoryV1Response(data={"items": items, "total": total, "page": page, "limit": limit})
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "history") from exc


@router.post(
    "/validate", response_model=ReferralValidationV1Response, summary="Check a friend's referral code",
    description=(
        "Checks whether a code belongs to another active user. When valid it returns the owner's first name so "
        "the user can confirm the right friend. Never attributes a referral or credits coins. Request body: "
        "referral_code. Bearer access token required; rate limited per user."
    ),
    responses={**_STORAGE, **_LIMITED},
    dependencies=[Depends(rate_limit("validate"))],
)
def validate_code(
    request: ReferralCodeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        code = referral_service.active_code(db, request.referral_code)
        valid = code is not None and code.user_id != current_user.id
        name = _first_name(db.scalar(select(User.name).where(User.id == code.user_id))) if valid else None
        return ReferralValidationV1Response(data={"valid": valid, "referrer_name": name})
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "validation") from exc


@router.post(
    "/claim", response_model=ReferralClaimResponse, status_code=201, summary="Enter a friend's referral code",
    description=(
        "Links this newly registered account to the friend who invited it, during the claim window after "
        "signup. Coins are not credited here: both users are rewarded once the account completes the "
        "qualifying activity set by admins. Request body: referral_code. Bearer access token required."
    ),
    responses={
        403: {"description": "Account is not eligible or the program is paused."},
        404: {"description": "Code is invalid or cannot be used."},
        409: {"description": "A referral was already claimed."},
        422: {"description": "Self-referral or malformed code."},
        **_STORAGE, **_LIMITED,
    },
    dependencies=[Depends(rate_limit("claim"))],
)
def claim_code(
    body: ReferralCodeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        referral = referral_service.claim_referral(
            db, current_user.id, body.referral_code, source="manual",
            ip=client_ip(request, settings.account_deletion_trusted_proxies),
        )
        response = ReferralClaimResponse(data=ReferralData.model_validate(referral))
        db.commit()
        return response
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "claim") from exc


@router.post(
    "/share-events", response_model=ReferralAckResponse, summary="Record that I shared my referral link",
    description=(
        "Records a share of the user's own link for the admin funnel (WhatsApp, copy, system share or other). "
        "Analytics only: it never affects rewards. Request body: channel. Bearer access token required; "
        "rate limited per user."
    ),
    responses={**_STORAGE, **_LIMITED},
    dependencies=[Depends(rate_limit("share"))],
)
def record_share(
    body: ReferralShareEventRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        code = referral_service.get_user_code(db, current_user.id)
        referral_service.record_event(db, "link_shared", code=code.referral_code, user_id=current_user.id,
                                      channel=body.channel)
        db.commit()
        return ReferralAckResponse(data={"recorded": True})
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "share event") from exc


@router.post(
    "/link-opened", response_model=ReferralAckResponse, summary="Record a referral link click (Worker only)",
    description=(
        "Called by the Cloudflare referral-link Worker when someone opens /go/ref/<code>. Authenticated with "
        "the X-Referral-Worker-Secret header, not a user token. Counts a click only; installs are counted when "
        "a referred account registers. Unknown codes are acknowledged but not recorded. Campaign clicks also "
        "store the link's UTM tags, its print batch (utm_content) and a hash of the Worker's visitor key. "
        "Every click also stores the Worker's source, device and approximate location (country, region, city "
        "from Cloudflare); malformed values are dropped, not rejected. "
        "Request body: referral_code and optional utm_source, utm_medium, utm_campaign, utm_content, visitor_key, "
        "click_source, referrer_host, device, country, region, city."
    ),
    responses={
        401: {"description": "Missing or wrong Worker secret."},
        503: {"description": "Click tracking is not configured or storage is unavailable."},
    },
)
def link_opened(
    body: ReferralLinkOpenedRequest,
    x_referral_worker_secret: str | None = Header(
        default=None, description="Shared secret configured as REFERRAL_WORKER_SECRET on the API and the Worker.",
    ),
    db: Session = Depends(get_db),
):
    expected = settings.REFERRAL_WORKER_SECRET.get_secret_value()
    if not expected:
        raise LocalizedHTTPException(503, "referral.click_tracking_unavailable")
    if not x_referral_worker_secret or not hmac.compare_digest(x_referral_worker_secret.encode(), expected.encode()):
        raise LocalizedHTTPException(401, "referral.worker_unauthorized")
    try:
        recorded = marketing_campaign_service.record_click(
            db, body.referral_code, utm=body.utm(), visitor=body.visitor_key, click=body.click(),
        )
        if recorded:
            db.commit()
        return ReferralAckResponse(data={"recorded": recorded})
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "click") from exc


async def _limit_first_open(request: Request) -> None:
    """Per-IP limiter for the unauthenticated first-open beacon. Fails open."""
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    ip = client_ip(request, settings.account_deletion_trusted_proxies) or "unknown"
    digest = marketing_campaign_service.visitor_hash(ip)
    try:
        allowed, retry_after = await redis.eval(
            RATE_LIMIT_SCRIPT, 1, f"talkbee:referral:first_open:{digest}",
            settings.REFERRAL_RATE_LIMIT_MAX_REQUESTS, settings.REFERRAL_RATE_LIMIT_WINDOW_SECONDS,
        )
        allowed, retry_after = int(allowed), max(1, int(retry_after))
    except (RedisError, TypeError, ValueError) as exc:
        logger.warning("First-open rate limiter unavailable (%s)", type(exc).__name__)
        return
    if allowed != 1:
        raise LocalizedHTTPException(429, "referral.rate_limited", headers={"Retry-After": str(retry_after)})


@router.post(
    "/first-open", response_model=ReferralAckResponse, summary="Record the first open of a campaign install",
    description=(
        "Sent by the app on its first launch when the Play install referrer carries a marketing campaign code. "
        "No user token: the user has not signed in yet. Each install is counted once, by a hash of install_id, "
        "so retries and later launches never add to it. Unknown or friend codes are acknowledged but not "
        "recorded. Analytics only: first opens are reported by the device and never affect rewards. Rate "
        "limited per IP. Request body: referral_code, install_id and optional utm_source, utm_medium, "
        "utm_campaign, utm_content."
    ),
    responses={**_STORAGE, **_LIMITED},
    dependencies=[Depends(_limit_first_open)],
)
def first_open(body: ReferralFirstOpenRequest, db: Session = Depends(get_db)):
    try:
        recorded = marketing_campaign_service.record_first_open(
            db, body.referral_code, body.install_id, utm=body.utm(),
        )
        if recorded:
            db.commit()
        return ReferralAckResponse(data={"recorded": recorded})
    except SQLAlchemyError as exc:
        db.rollback()
        raise _storage_error(exc, "first open") from exc
