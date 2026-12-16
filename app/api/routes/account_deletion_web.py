"""Public account deletion for the emotalker.com website.

People who no longer have the app can delete their account with an email
code. These endpoints reuse the app's flow from account_deletion.py: the
same Redis OTP store, the same Resend email and the same 30-day scheduled
deletion (request_account_deletion). Nothing here deletes data directly.

POST /api/v1/account-deletion/request  {"email"}
    Always 202 {"status": "sent_if_exists", "resend_after": n}, whether or
    not the email belongs to an account. The code is sent in the
    background so response time does not depend on the account either.
POST /api/v1/account-deletion/confirm  {"email", "code"}
    200 {"success": true, "status": "deleted", ...} schedules deletion.
    400 {"error": "invalid_or_expired", "attempts_left": n}. attempts_left
    is counted per email hash, so it is the same for unknown emails.
Either may return 429 {"error": "rate_limited", "retry_after": n} with a
Retry-After header, 422 for malformed input, or 503 {"error":
"unavailable"} when email, Redis or the OTP secret is not configured.

Codes, hashes and full email addresses are never logged.
"""

import hashlib
import hmac
import logging
import re
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request, status
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.account_deletion_otp_dependencies import (
    get_account_deletion_otp_service,
)
from app.core.client_ip import client_ip
from app.core.config import settings
from app.core.database import SessionLocal
from app.models.user import User
from app.schemas.account_deletion import (
    AccountDeletionReason,
    AccountDeletionRequest,
)
from app.schemas.account_deletion_web import (
    WebDeletionCodeAccepted,
    WebDeletionCodeRequest,
    WebDeletionConfirmed,
    WebDeletionConfirmRequest,
    WebDeletionError,
    json_body,
)
from app.services.account_deletion_otp_security import (
    OTP_MAX_ATTEMPTS,
    OTP_RESEND_SECONDS,
    OTP_TTL_SECONDS,
    normalize_email,
)
from app.services.account_deletion_otp_service import (
    DeletionOTPAccountNotAllowedError,
    DeletionOTPConfigurationError,
    load_otp_secret,
)
from app.services.account_deletion_otp_store import (
    InvalidDeletionAuthorizationError,
    InvalidDeletionOTPError,
    OTPRateLimitError,
)
from app.services.account_deletion_service import (
    ACCOUNT_RECOVERY_DAYS,
    AccountDeletionActiveCallError,
    AccountDeletionError,
    request_account_deletion,
)
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT


logger = logging.getLogger(__name__)

PREFIX = "/api/v1/account-deletion"

router = APIRouter(prefix=PREFIX, tags=["Account Deletion"])

REDIS_PREFIX = "talkbee:account-deletion:web"
HOUR = 3600
REQUESTS_PER_IP_PER_HOUR = 10
REQUESTS_PER_EMAIL_PER_HOUR = 3
CONFIRMS_PER_IP_PER_HOUR = 20

CODE_PATTERN = re.compile(r"^[0-9]{6}$")
NO_STORE = {"Cache-Control": "no-store"}

ATTEMPT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 or redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


class _Unavailable(Exception):
    pass


def _reply(status_code: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=body, headers={**NO_STORE, **(headers or {})})


def _unavailable() -> JSONResponse:
    return _reply(status.HTTP_503_SERVICE_UNAVAILABLE, {"error": "unavailable"})


def _rate_limited(retry_after: int) -> JSONResponse:
    retry_after = max(1, int(retry_after))
    return _reply(
        status.HTTP_429_TOO_MANY_REQUESTS,
        {"error": "rate_limited", "retry_after": retry_after},
        {"Retry-After": str(retry_after)},
    )


def _invalid(attempts_left: int) -> JSONResponse:
    return _reply(
        status.HTTP_400_BAD_REQUEST,
        {"error": "invalid_or_expired", "attempts_left": max(0, attempts_left)},
    )


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def _email_hash(secret: bytes, email: str) -> str:
    # Keyed, so Redis keys cannot be matched back to addresses.
    return hmac.new(secret, email.encode("utf-8"), hashlib.sha256).hexdigest()


def _secret_and_redis(request: Request):
    """The OTP secret and async Redis, or _Unavailable when not configured."""
    if (
        not settings.ACCOUNT_DELETION_EMAIL_ENABLED
        or settings.EMAIL_PROVIDER != "resend"
        or not settings.RESEND_ENABLED
    ):
        raise _Unavailable()
    try:
        secret = load_otp_secret(settings)
    except DeletionOTPConfigurationError:
        raise _Unavailable() from None
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        raise _Unavailable()
    return secret, redis


async def _json_body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


async def _limit(redis, key: str, limit: int, window: int) -> int:
    """0 when allowed, otherwise the seconds until the next try."""
    allowed, ttl = await redis.eval(RATE_LIMIT_SCRIPT, 1, key, limit, window)
    return 0 if int(allowed) == 1 else max(1, int(ttl))


async def _start_resend_gap(redis, email_hash: str) -> int:
    """Start the resend gap: 0, or the seconds left of the running one."""
    key = f"{REDIS_PREFIX}:gap:{email_hash}"
    if await redis.set(key, "1", ex=OTP_RESEND_SECONDS, nx=True):
        return 0
    ttl = int(await redis.ttl(key))
    return ttl if ttl > 0 else 1


def _attempts_key(email_hash: str) -> str:
    return f"{REDIS_PREFIX}:attempts:{email_hash}"


def _find_user(db: Session, email: str, *, lock: bool = False) -> User | None:
    query = (
        select(User)
        .where(func.lower(User.email) == email, User.deleted_at.is_(None))
        .limit(2)
    )
    if lock:
        query = query.with_for_update()
    users = db.scalars(query).all()
    # An address shared by two accounts is not specific enough to delete.
    return users[0] if len(users) == 1 else None


def _send_code(email: str) -> None:
    """Background task: email a code if an eligible account uses this address."""
    db = SessionLocal()
    services = None
    try:
        user = _find_user(db, email)
        if user is None:
            # WARNING so it shows in the API process, which only prints warnings.
            logger.warning(
                "Account deletion code not sent to %s: no single active account with this email",
                mask_email(email),
            )
            return
        services = get_account_deletion_otp_service()
        next(services).send_otp(user=user, submitted_email=email)
        logger.warning("Account deletion code sent to %s", mask_email(email))
    except Exception as exc:
        # The website reply is already sent; never surface the reason.
        logger.warning(
            "Account deletion code not sent to %s: %s",
            mask_email(email),
            type(exc).__name__,
        )
    finally:
        if services is not None:
            services.close()
        db.close()


@router.post(
    "/request",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Email an account deletion code (website)",
    description=(
        "Emails a 6-digit code to the address if an account uses it. The reply "
        "is the same whether or not it does. Limits: 10 per hour per IP, 3 per "
        "hour per email, one per minute per email."
    ),
    openapi_extra=json_body(WebDeletionCodeRequest),
    responses={
        202: {"description": "Code sent if the account exists.", "model": WebDeletionCodeAccepted},
        422: {"description": "Invalid email.", "model": WebDeletionError},
        429: {"description": "Too many requests.", "model": WebDeletionError},
        503: {"description": "Account deletion email is not configured.", "model": WebDeletionError},
    },
)
async def request_deletion_code(request: Request, background: BackgroundTasks):
    body = await _json_body(request)
    try:
        email = normalize_email((body or {}).get("email"))
    except ValueError:
        return _reply(422, {"error": "invalid_email"})

    try:
        secret, redis = _secret_and_redis(request)
        email_hash = _email_hash(secret, email)
        ip = client_ip(request, settings.account_deletion_trusted_proxies) or "unknown"

        retry = await _limit(redis, f"{REDIS_PREFIX}:request:ip:{ip}", REQUESTS_PER_IP_PER_HOUR, HOUR)
        if retry:
            return _rate_limited(retry)
        gap = await _start_resend_gap(redis, email_hash)
        if gap:
            return _reply(status.HTTP_202_ACCEPTED, {"status": "sent_if_exists", "resend_after": gap})
        retry = await _limit(
            redis, f"{REDIS_PREFIX}:request:email:{email_hash}", REQUESTS_PER_EMAIL_PER_HOUR, HOUR
        )
        if retry:
            return _rate_limited(retry)
        # A new code gets a fresh set of attempts.
        await redis.delete(_attempts_key(email_hash))
    except _Unavailable:
        return _unavailable()
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("Account deletion rate limiter unavailable: %s", type(exc).__name__)
        return _unavailable()

    background.add_task(_send_code, email)
    return _reply(
        status.HTTP_202_ACCEPTED,
        {"status": "sent_if_exists", "resend_after": OTP_RESEND_SECONDS},
    )


def _confirm(email: str, code: str) -> dict[str, Any] | str:
    """Verify the code and schedule deletion. Returns the data or an error name."""
    db = SessionLocal()
    services = None
    try:
        user = _find_user(db, email, lock=True)
        if user is None:
            return "invalid"
        services = get_account_deletion_otp_service()
        otp_service = next(services)
        token = otp_service.verify_otp(user=user, otp=code)
        data = request_account_deletion(
            db,
            user.id,
            AccountDeletionRequest(
                reason=AccountDeletionReason.OTHER,
                deletion_authorization_token=token,
            ),
            otp_service=otp_service,
        )
        db.commit()
        return data.model_dump(mode="json")
    except AccountDeletionActiveCallError:
        db.rollback()
        return "active_call"
    except (
        InvalidDeletionOTPError,
        InvalidDeletionAuthorizationError,
        DeletionOTPAccountNotAllowedError,
        OTPRateLimitError,
        AccountDeletionError,
    ):
        # Wrong code, expired code, or an account that cannot be deleted:
        # the website gets one answer for all of them.
        db.rollback()
        return "invalid"
    except Exception as exc:
        db.rollback()
        logger.error("Account deletion confirm failed: %s", type(exc).__name__)
        return "unavailable"
    finally:
        if services is not None:
            services.close()
        db.close()


@router.post(
    "/confirm",
    summary="Confirm account deletion with the emailed code (website)",
    description=(
        "Checks the 6-digit code and schedules the account for deletion after "
        "the same 30-day recovery period as the app. Each code allows 5 tries; "
        "20 confirms per hour per IP."
    ),
    openapi_extra=json_body(WebDeletionConfirmRequest),
    responses={
        200: {"description": "Deletion scheduled.", "model": WebDeletionConfirmed},
        400: {"description": "Wrong or expired code.", "model": WebDeletionError},
        409: {"description": "The account is in a call.", "model": WebDeletionError},
        422: {"description": "Invalid email or code.", "model": WebDeletionError},
        429: {"description": "Too many requests.", "model": WebDeletionError},
        503: {"description": "Account deletion email is not configured.", "model": WebDeletionError},
    },
)
async def confirm_deletion(request: Request):
    body = await _json_body(request) or {}
    code = body.get("code")
    try:
        email = normalize_email(body.get("email"))
    except ValueError:
        email = None
    if email is None or not isinstance(code, str) or not CODE_PATTERN.fullmatch(code):
        return _reply(422, {"error": "invalid_request"})

    try:
        secret, redis = _secret_and_redis(request)
        email_hash = _email_hash(secret, email)
        ip = client_ip(request, settings.account_deletion_trusted_proxies) or "unknown"
        retry = await _limit(redis, f"{REDIS_PREFIX}:confirm:ip:{ip}", CONFIRMS_PER_IP_PER_HOUR, HOUR)
        if retry:
            return _rate_limited(retry)
        attempts = int(await redis.eval(ATTEMPT_SCRIPT, 1, _attempts_key(email_hash), OTP_TTL_SECONDS))
    except _Unavailable:
        return _unavailable()
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("Account deletion rate limiter unavailable: %s", type(exc).__name__)
        return _unavailable()

    if attempts > OTP_MAX_ATTEMPTS:
        return _invalid(0)

    result = await run_in_threadpool(_confirm, email, code)

    if result == "invalid":
        return _invalid(OTP_MAX_ATTEMPTS - attempts)
    if result == "active_call":
        return _reply(status.HTTP_409_CONFLICT, {"error": "active_call"})
    if result == "unavailable":
        return _unavailable()

    try:
        await redis.delete(_attempts_key(email_hash))
    except RedisError:
        pass
    logger.info("Account deletion scheduled from the website for %s", mask_email(email))
    return _reply(
        status.HTTP_200_OK,
        {
            "success": True,
            "status": "deleted",
            "scheduled_deletion_at": result.get("scheduled_deletion_at"),
            "recovery_days": ACCOUNT_RECOVERY_DAYS,
        },
    )
