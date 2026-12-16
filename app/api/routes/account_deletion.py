"""Account deletion: the website's email-code flow and in-app deletion.

The two public endpoints answer with the exact JSON the EmoTalker website
expects (`{"error": ...}` bodies) instead of the API's localized error
format, and never reveal whether an email has an account.
"""

import logging
from typing import Any

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.client_ip import client_ip
from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.services import account_deletion_rate_limit as limits
from app.services.account_deletion_service import (
    AccountAlreadyDeleted,
    AccountDeletionUnavailable,
    DeletionResult,
    code_email,
    confirm_code,
    delete_account,
    deleted_email,
    email_hash,
    is_valid_otp,
    normalize_email,
    request_code,
)
from app.services.email_service import send_email

logger = logging.getLogger(__name__)

PUBLIC_PREFIX = "/api/v1/account-deletion"
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

router = APIRouter(tags=["Account Deletion"])


class DeletionCodeRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "user@example.com"}]})

    email: str = Field(default="", description="Email of the EmoTalker account (case and spaces are ignored).")
    turnstile_token: str | None = Field(
        default=None, description="Cloudflare Turnstile token; required only when the server enables Turnstile.",
    )


class DeletionCodeConfirm(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"email": "user@example.com", "otp": "123456"}]})

    email: str = Field(default="", description="The same email the code was requested for.")
    otp: str = Field(default="", description="The 6-digit code from the email.")


class DeletionCodeAccepted(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "sent_if_exists", "resend_after": 60}]})

    status: str = Field(description="Always sent_if_exists: the response is the same for unknown emails.")
    resend_after: int = Field(description="Seconds before another code can be requested.")


class AccountDeletedResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "deleted"}]})

    status: str = Field(description="deleted")


class InAppDeletionResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Your account has been deleted", "status": "deleted",
    }]})

    success: bool = True
    message: str
    status: str = Field(description="deleted")


def _error(code: int, error: str, *, headers: dict[str, str] | None = None, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=code, content={"error": error, **extra}, headers=headers)


def _rate_limited(retry_after: int) -> JSONResponse:
    return _error(429, "rate_limited", headers={"Retry-After": str(retry_after)}, retry_after=retry_after)


def _redis(request: Request):
    return getattr(request.app.state, "redis", None)


async def _turnstile_ok(token: str | None, ip: str | None) -> bool:
    if not settings.TURNSTILE_SECRET:
        return True
    if not token:
        return False
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(TURNSTILE_VERIFY_URL, data={
                "secret": settings.TURNSTILE_SECRET, "response": token, **({"remoteip": ip} if ip else {}),
            })
        return bool(response.json().get("success"))
    except (httpx.HTTPError, ValueError):
        logger.warning("Turnstile verification unavailable")
        return False


def _send_code_email(issued) -> None:
    send_email(code_email(issued))


async def _after_deletion(request: Request, background: BackgroundTasks, result: DeletionResult) -> None:
    background.add_task(send_email, deleted_email(result.original_email))
    presence = getattr(request.app.state, "presence_service", None)
    if presence is not None and result.host_id is not None:
        try:
            await presence.set_host_availability(result.host_id, False, user_id=result.user_id)
        except Exception:  # noqa: BLE001 - best effort; the host is inactive in PostgreSQL anyway
            logger.info("Presence of deleted host %s was not updated", result.host_id)


_PUBLIC_ERRORS = {
    422: {"description": "invalid_email, or invalid_otp when the code isn't 6 digits."},
    429: {"description": "rate_limited, with a Retry-After header in seconds."},
    503: {"description": "unavailable: deletion is not configured or Redis is down."},
}


@router.post(
    f"{PUBLIC_PREFIX}/request",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=DeletionCodeAccepted,
    summary="Email an account deletion code",
    description=(
        "Public; used by the EmoTalker website. Emails a 6-digit code (valid 10 minutes) to the account with "
        "this email, if one exists. Always answers 202 with the same body, so it never reveals whether an "
        "email is registered. A second request within 60 seconds sends nothing and returns the seconds left "
        "in resend_after. Limits: 3 per email and 10 per IP per hour (429 with Retry-After). Errors use "
        '`{"error": ...}` bodies.'
    ),
    responses={**_PUBLIC_ERRORS, 400: {"description": "captcha_failed (only when Turnstile is enabled)."}},
)
async def request_deletion_code(
    payload: DeletionCodeRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    email = normalize_email(payload.email)
    if email is None:
        return _error(422, "invalid_email")
    if not settings.ACCOUNT_DELETION_OTP_SECRET:
        return _error(503, "unavailable")
    redis = _redis(request)
    if redis is None:
        return _error(503, "unavailable")
    ip = client_ip(request)
    hashed = email_hash(email)
    try:
        decision = await limits.request_ip_limit(redis, ip)
        if not decision.allowed:
            return _rate_limited(decision.retry_after)
        gap = await limits.start_resend_gap(redis, hashed)
        if gap:
            return JSONResponse(status_code=202, content={"status": "sent_if_exists", "resend_after": gap})
        decision = await limits.request_email_limit(redis, hashed)
        if not decision.allowed:
            return _rate_limited(decision.retry_after)
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("Account deletion rate limiter unavailable: %s", type(exc).__name__)
        return _error(503, "unavailable")

    if not await _turnstile_ok(payload.turnstile_token, ip):
        return _error(400, "captcha_failed")

    def issue():
        try:
            issued = request_code(db, email, ip=ip, user_agent=request.headers.get("user-agent"))
            db.commit()
            return issued
        except Exception:
            db.rollback()
            raise

    try:
        issued = await run_in_threadpool(issue)
    except (SQLAlchemyError, AccountDeletionUnavailable) as exc:
        logger.error("Account deletion code request failed: %s", type(exc).__name__)
        return _error(503, "unavailable")
    if issued is not None:
        background.add_task(_send_code_email, issued)
    return JSONResponse(
        status_code=202, content={"status": "sent_if_exists", "resend_after": limits.RESEND_GAP_SECONDS},
    )


@router.post(
    f"{PUBLIC_PREFIX}/confirm",
    response_model=AccountDeletedResponse,
    summary="Confirm account deletion with the emailed code",
    description=(
        "Public; used by the EmoTalker website. The right code deletes the account at once: it is deactivated "
        "and hidden, signed out everywhere, live calls are ended and unused coins are forfeited. Records are "
        "kept for the published retention periods, then anonymised. A wrong code returns 400 "
        '`{"error": "invalid_or_expired", "attempts_left": n}`; after 5 wrong codes, or when the code '
        "expired or doesn't exist, attempts_left is 0 and a new code is needed. Limit: 20 per IP per hour."
    ),
    responses={**_PUBLIC_ERRORS, 400: {"description": "invalid_or_expired with attempts_left."}},
)
async def confirm_account_deletion(
    payload: DeletionCodeConfirm,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    email = normalize_email(payload.email)
    if email is None:
        return _error(422, "invalid_email")
    if not is_valid_otp(payload.otp):
        return _error(422, "invalid_otp")
    if not settings.ACCOUNT_DELETION_OTP_SECRET:
        return _error(503, "unavailable")
    redis = _redis(request)
    if redis is None:
        return _error(503, "unavailable")
    ip = client_ip(request)
    try:
        decision = await limits.confirm_ip_limit(redis, ip)
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("Account deletion rate limiter unavailable: %s", type(exc).__name__)
        return _error(503, "unavailable")
    if not decision.allowed:
        return _rate_limited(decision.retry_after)

    def confirm():
        try:
            result = confirm_code(db, email, payload.otp, ip=ip, user_agent=request.headers.get("user-agent"))
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise

    try:
        result = await run_in_threadpool(confirm)
    except AccountAlreadyDeleted:
        return _error(400, "invalid_or_expired", attempts_left=0)
    except (SQLAlchemyError, AccountDeletionUnavailable) as exc:
        logger.error("Account deletion confirmation failed: %s", type(exc).__name__)
        return _error(503, "unavailable")
    if not result.deleted:
        return _error(400, "invalid_or_expired", attempts_left=result.attempts_left)
    await _after_deletion(request, background, result.deletion)
    return JSONResponse(status_code=200, content={"status": "deleted"})


@router.delete(
    "/api/v1/users/me",
    response_model=InAppDeletionResponse,
    summary="Delete my account",
    description=(
        "Deletes the signed-in account using the same process as the website: it is deactivated and hidden, "
        "every session is revoked, live calls are ended and unused coins are forfeited. Records are kept for "
        "the published retention periods, then anonymised. A confirmation email goes to the account's address."
    ),
    responses={403: {"description": "The account is inactive or suspended."}},
)
async def delete_my_account(
    request: Request,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> InAppDeletionResponse:
    ip = client_ip(request)

    def run():
        try:
            result = delete_account(
                db, current_user, source="in_app", ip=ip, user_agent=request.headers.get("user-agent"),
            )
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise

    try:
        result = await run_in_threadpool(run)
    except AccountAlreadyDeleted:
        raise LocalizedHTTPException(status_code=403, message_key="auth.account_inactive")
    except SQLAlchemyError:
        logger.exception("In-app account deletion failed")
        raise LocalizedHTTPException(status_code=503, message_key="account.deletion_failed")
    await _after_deletion(request, background, result)
    return InAppDeletionResponse(message=translate("account.deleted", language), status="deleted")
