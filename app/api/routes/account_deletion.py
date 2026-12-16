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
"""API routes for account deletion and account recovery."""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session


from app.core.config import settings

from app.core.account_deletion_otp_dependencies import (
    get_account_deletion_otp_service,
)

from app.schemas.account_deletion_otp import (
    SendDeletionOTPRequest,
    SendDeletionOTPData,
    SendDeletionOTPResponse,
    VerifyDeletionOTPRequest,
    VerifyDeletionOTPData,
    VerifyDeletionOTPResponse,
)

from app.services.account_deletion_otp_service import (
    AccountDeletionOTPService,
    DeletionEmailMismatchError,
    DeletionOTPAccountNotAllowedError,
    DeletionOTPConfigurationError,
)

from app.services.account_deletion_otp_store import (
    OTPStorageUnavailableError,
    OTPRateLimitError,
    InvalidDeletionOTPError,
    InvalidDeletionAuthorizationError,
)

from app.services.email_service import (
    EmailDeliveryError,
)

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import (
    get_request_language,
    translate,
)

from app.models.user import User

from app.schemas.account_deletion import (
    AccountDeletionRequest,
    AccountDeletionResponse,
    AccountDeletionStatusResponse,
    AccountRecoveryRequest,
    AccountCancelDeletionRequest,
    AccountRecoveryStatusResponse,
    AccountRecoveryResponse,
)

from app.services.account_deletion_service import (
    AccountDeletionActiveCallError,
    AccountAlreadyDeletedError,
    AccountDeletionError,
    AccountDeletionNotAllowedError,
    AccountDeletionNotRequestedError,
    AccountDeletionStateError,
    AccountDeletionUserNotFoundError,
    AccountRecoveryExpiredError,
    InvalidRecoveryTokenError,
    StaleGoogleTokenError,
    cancel_account_deletion_with_token,
    get_account_recovery_status,
    get_account_deletion_status,
    request_account_deletion,
)

from app.services.google_auth import verify_google_token


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/v1/account",
    tags=["Account Deletion"],
)


# ==================================================
# Localized error handling
# ==================================================


def _handle_service_error(
    exc: AccountDeletionError,
) -> LocalizedHTTPException:
    """Convert service exceptions into localized HTTP errors."""

    if isinstance(exc, InvalidRecoveryTokenError):
        return LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            message_key="auth.unauthorized",
        )

    if isinstance(exc, StaleGoogleTokenError):
        return LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            message_key="auth.invalid_google_token",
        )

    if isinstance(exc, AccountDeletionUserNotFoundError):
        return LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="account_deletion.not_found",
        )

    if isinstance(exc, AccountAlreadyDeletedError):
        return LocalizedHTTPException(
            status_code=status.HTTP_410_GONE,
            message_key="account_deletion.already_deleted",
        )

    if isinstance(exc, AccountRecoveryExpiredError):
        return LocalizedHTTPException(
            status_code=status.HTTP_410_GONE,
            message_key="account_deletion.recovery_expired",
        )

    if isinstance(exc, AccountDeletionActiveCallError):
        return LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            message_key="account_deletion.active_call",
        )

    if isinstance(exc, AccountDeletionNotRequestedError):
        return LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            message_key="account_deletion.not_requested",
        )

    if isinstance(exc, AccountDeletionNotAllowedError):
        return LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="account_deletion.not_allowed",
        )

    if isinstance(exc, AccountDeletionStateError):
        logger.error(
            "Inconsistent account deletion state."
        )

    return LocalizedHTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        message_key="account_deletion.internal_error",
    )


def _database_error() -> LocalizedHTTPException:
    """Return a safe localized database error."""

    return LocalizedHTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        message_key="account_deletion.service_unavailable",
    )


# ==================================================
# Verify recovery identity
# ==================================================


def _get_verified_google_identity(
    db: Session,
    request: AccountRecoveryRequest,
) -> tuple[UUID, int | None]:
    """Identify an existing account using Google identity.

    This function does not create accounts, issue tokens,
    or match accounts using email alone.
    """

    google_user = verify_google_token(
        request.id_token
    )

    user_id = db.scalar(
        select(User.id).where(
            User.google_id == google_user["google_id"]
        )
    )

    if user_id is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="account_deletion.not_found",
        )

    return user_id, google_user.get("issued_at")


# ==================================================
# Request account deletion
# ==================================================


@router.post(
    "/delete-request",
    response_model=AccountDeletionResponse,
    summary="Request Account Deletion",
    description=(
        "Schedule the authenticated account for deletion "
        "after a 30-day recovery period. "
        "Requires successful email OTP verification "
        "and a valid single-use deletion authorization. "
        "Existing refresh tokens are revoked. "
        "Repeated requests do not extend the deadline. "
        "Response messages support localization through "
        "the Accept-Language header."
    ),
    responses={
        400: {"description": "Invalid or expired deletion authorization."},
        401: {"description": "Invalid authentication."},
        403: {"description": "Account is not eligible."},
        404: {"description": "Account not found."},
        409: {"description": "Account has an ongoing call."},
        410: {"description": "Recovery period expired."},
        500: {"description": "Internal service error."},
        503: {"description": "Service unavailable."},
    },
)
def create_account_deletion_request(
    request: AccountDeletionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    otp_service: AccountDeletionOTPService = Depends(
        get_account_deletion_otp_service
    ),
    language: str = Depends(get_request_language),
):
    """Schedule account deletion."""

    try:
        data = request_account_deletion(
            db,
            current_user.id,
            request,
            otp_service=otp_service,
        )

        response = AccountDeletionResponse(
            success=True,
            message=translate(
                "account_deletion.request_success",
                language,
            ),
            data=data,
        )

        db.commit()

        return response

    except InvalidDeletionAuthorizationError:
        db.rollback()

        raise LocalizedHTTPException(
            status_code=400,
            message_key="account_deletion.otp_authorization_invalid",
            headers={"Cache-Control": "no-store"},
        ) from None

    except DeletionOTPAccountNotAllowedError:
        db.rollback()

        raise LocalizedHTTPException(
            status_code=403,
            message_key="account_deletion.not_allowed",
        ) from None

    except (
        OTPStorageUnavailableError,
        DeletionOTPConfigurationError,
    ):
        db.rollback()

        raise _database_error() from None

    except AccountDeletionError as exc:
        db.rollback()

        raise _handle_service_error(exc) from exc

    except SQLAlchemyError:
        db.rollback()

        logger.error(
            "Database error requesting account deletion."
        )

        raise _database_error() from None


# ==================================================
# Get account deletion status
# ==================================================


@router.get(
    "/deletion-status",
    response_model=AccountDeletionStatusResponse,
    summary="Get Account Deletion Status",
    description=(
        "Return the deletion lifecycle status of the "
        "authenticated account. "
        "Response messages support localization through "
        "the Accept-Language header."
    ),
    responses={
        401: {"description": "Invalid authentication."},
        403: {"description": "Account access not allowed."},
        404: {"description": "Account not found."},
        500: {"description": "Internal service error."},
        503: {"description": "Service unavailable."},
    },
)
def read_account_deletion_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    """Retrieve account deletion status."""

    try:
        data = get_account_deletion_status(
            db,
            current_user.id,
        )

        return AccountDeletionStatusResponse(
            success=True,
            message=translate(
                "account_deletion.status_success",
                language,
            ),
            data=data,
        )

    except AccountDeletionError as exc:
        db.rollback()

        raise _handle_service_error(exc) from exc

    except SQLAlchemyError:
        db.rollback()

        logger.error(
            "Database error retrieving deletion status."
        )

        raise _database_error() from None


# ==================================================
# Get recovery status using Google identity
# ==================================================


@router.post(
    "/recovery-status",
    response_model=AccountRecoveryStatusResponse,
    summary="Check Account Recovery Status",
    description=(
        "Verify a Google ID token and retrieve the existing "
        "account's deletion status. Eligible accounts receive "
        "a recovery token valid for up to five minutes. "
        "No application access or refresh tokens are issued. "
        "Response messages support localization through "
        "the Accept-Language header."
    ),
    responses={
        401: {"description": "Invalid or expired recovery credentials."},
        404: {"description": "Account not found."},
        500: {"description": "Internal service error."},
        503: {"description": "Service unavailable."},
    },
)
def read_account_recovery_status(
    request: AccountRecoveryRequest,
    response: Response,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    """Check recovery eligibility using Google identity."""

    try:
        user_id, google_issued_at = _get_verified_google_identity(
            db,
            request,
        )

        data = get_account_recovery_status(
            db,
            user_id,
            google_issued_at=google_issued_at,
        )

        response.headers["Cache-Control"] = "no-store"

        return AccountRecoveryStatusResponse(
            success=True,
            message=translate(
                "account_deletion.recovery_status_success",
                language,
            ),
            data=data,
        )

    except AccountDeletionError as exc:
        db.rollback()

        raise _handle_service_error(exc) from exc

    except SQLAlchemyError:
        db.rollback()

        logger.error(
            "Database error retrieving recovery status."
        )

        raise _database_error() from None


# ==================================================
# Cancel account deletion
# ==================================================


@router.post(
    "/cancel-deletion",
    response_model=AccountRecoveryResponse,
    summary="Recover Account",
    description=(
        "Verify a dedicated recovery token and cancel the "
        "associated deletion request before its deadline. "
        "The user must log in again after recovery. "
        "Response messages support localization through "
        "the Accept-Language header."
    ),
    responses={
        401: {"description": "Invalid or expired recovery credentials."},
        403: {"description": "Account recovery not allowed."},
        404: {"description": "Account not found."},
        409: {"description": "No pending deletion request."},
        410: {"description": "Recovery period expired."},
        500: {"description": "Internal service error."},
        503: {"description": "Service unavailable."},
    },
)
def recover_account(
    request: AccountCancelDeletionRequest,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    """Recover an existing account before its deadline."""

    try:
        data = cancel_account_deletion_with_token(
            db,
            request.recovery_token,
        )

        response = AccountRecoveryResponse(
            success=True,
            message=translate(
                "account_deletion.recovery_success",
                language,
            ),
            data=data,
        )

        db.commit()

        return response

    except AccountDeletionError as exc:
        db.rollback()

        raise _handle_service_error(exc) from exc

    except SQLAlchemyError:
        db.rollback()

        logger.error(
            "Database error recovering account."
        )

        raise _database_error() from None


# ==================================================
# Mandatory account deletion email verification
# ==================================================


def _handle_otp_error(exc: Exception):
    """Convert OTP failures into safe localized responses."""

    if isinstance(exc, DeletionEmailMismatchError):
        return LocalizedHTTPException(
            status_code=400,
            message_key="account_deletion.otp_email_mismatch",
        )

    if isinstance(exc, DeletionOTPAccountNotAllowedError):
        return LocalizedHTTPException(
            status_code=403,
            message_key="account_deletion.not_allowed",
        )

    if isinstance(exc, OTPRateLimitError):
        return LocalizedHTTPException(
            status_code=429,
            message_key="account_deletion.otp_rate_limited",
            headers={
                "Retry-After": str(exc.retry_after_seconds)
            },
        )

    if isinstance(exc, InvalidDeletionOTPError):
        return LocalizedHTTPException(
            status_code=400,
            message_key="account_deletion.otp_invalid",
        )

    return LocalizedHTTPException(
        status_code=503,
        message_key="account_deletion.service_unavailable",
    )


@router.post(
    "/send-deletion-otp",
    response_model=SendDeletionOTPResponse,
    summary="Send Account Deletion OTP",
    description=(
        "Verify the registered email address and submit "
        "a six-digit verification code for delivery. "
        "The code is valid for up to five minutes from generation. "
        "expires_in and resend_after are remaining seconds at activation. "
        "This endpoint does not schedule account deletion."
    ),
    responses={
        400: {"description": "Email verification failed."},
        401: {"description": "Authentication required."},
        403: {"description": "Account not eligible."},
        429: {"description": "OTP rate limit exceeded."},
        503: {"description": "Verification unavailable."},
    },
)
def send_deletion_otp(
    request: SendDeletionOTPRequest,
    response: Response,
    current_user: User = Depends(get_current_user),
    service: AccountDeletionOTPService = Depends(
        get_account_deletion_otp_service
    ),
    language: str = Depends(get_request_language),
):
    """Submit an OTP to the authenticated user's email."""

    response.headers["Cache-Control"] = "no-store"

    if (
        not settings.ACCOUNT_DELETION_EMAIL_ENABLED
        or settings.EMAIL_PROVIDER != "resend"
        or not settings.RESEND_ENABLED
    ):
        raise LocalizedHTTPException(
            status_code=503,
            message_key="account_deletion.service_unavailable",
        )

    try:
        remaining_ms = service.send_otp(
            user=current_user,
            submitted_email=request.email,
        )

    except (
        DeletionEmailMismatchError,
        DeletionOTPAccountNotAllowedError,
        DeletionOTPConfigurationError,
        OTPStorageUnavailableError,
        OTPRateLimitError,
        InvalidDeletionOTPError,
        EmailDeliveryError,
    ) as exc:
        raise _handle_otp_error(exc) from None

    return SendDeletionOTPResponse(
        success=True,
        message=translate(
            "account_deletion.otp_sent",
            language,
        ),
        data=SendDeletionOTPData.from_remaining_ms(remaining_ms),
    )


@router.post(
    "/verify-deletion-otp",
    response_model=VerifyDeletionOTPResponse,
    summary="Verify Account Deletion OTP",
    description=(
        "Verify the email OTP and issue a single-use "
        "account deletion authorization token. "
        "The authorization is valid for five minutes."
    ),
    responses={
        400: {"description": "Invalid or expired OTP."},
        401: {"description": "Authentication required."},
        403: {"description": "Account not eligible."},
        503: {"description": "Verification unavailable."},
    },
)
def verify_deletion_otp(
    request: VerifyDeletionOTPRequest,
    response: Response,
    current_user: User = Depends(get_current_user),
    service: AccountDeletionOTPService = Depends(
        get_account_deletion_otp_service
    ),
    language: str = Depends(get_request_language),
):
    """Verify the OTP and issue deletion authorization."""

    response.headers["Cache-Control"] = "no-store"

    try:
        token = service.verify_otp(
            user=current_user,
            otp=request.otp.get_secret_value(),
        )

    except (
        DeletionOTPAccountNotAllowedError,
        DeletionOTPConfigurationError,
        OTPStorageUnavailableError,
        InvalidDeletionOTPError,
    ) as exc:
        raise _handle_otp_error(exc) from None

    return VerifyDeletionOTPResponse(
        success=True,
        message=translate(
            "account_deletion.otp_verified",
            language,
        ),
        data=VerifyDeletionOTPData(
            deletion_authorization_token=token,
        ),
    )
