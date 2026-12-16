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
