"""PAN (direct and DigiLocker), UPI penny drop and KYC status APIs.

Hosts only: PAN and UPI are verified for host payouts. Accounts without a
host profile get 403 before any rate limit or provider call.

Every POST that reaches Cashfree is billable: it needs explicit consent,
passes a per-user Redis rate limit, and is recorded before the call.
"""

import logging
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.host import Host
from app.models.kyc_verification import PanVerification, UpiVerification
from app.models.user import User
from app.schemas.kyc_verification import (
    DigiLockerDocumentResponse,
    DigiLockerRequest,
    DigiLockerSessionResponse,
    KycStatusResponse,
    PanVerificationRequest,
    PanVerificationResponse,
    UpiHistoryResponse,
    UpiVerificationRequest,
    UpiVerificationResponse,
    VerificationErrorResponse,
)
from app.core.config import settings
from app.services import kyc_verification_service as kyc
from app.services.cashfree_client import (
    CashfreeAPIError,
    CashfreeClient,
    CashfreeFileError,
    CashfreeNotConfiguredError,
    get_cashfree_client,
)
from app.services.kyc_crypto import KycCryptoConfigurationError
from app.services.kyc_validation import (
    KycValidationError,
    normalize_customer_name,
    normalize_pan,
    normalize_vpa,
)
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/verification", tags=["Verification"])

VERIFICATION_ID_PATTERN = r"^[A-Za-z0-9._-]{1,50}$"


def _error(status_code: int, message_key: str, retry_after: int | None = None) -> LocalizedHTTPException:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return LocalizedHTTPException(status_code=status_code, message_key=message_key, headers=headers)


def get_current_host_user(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Allow only accounts with a host profile (active or not): payouts are for hosts."""

    try:
        is_host = db.scalar(select(Host.id).where(Host.user_id == current_user.id)) is not None
    except SQLAlchemyError:
        logger.exception("Host lookup failed for verification")
        raise _error(503, "verification.storage_unavailable") from None
    if not is_host:
        raise _error(403, "verification.host_only")
    return current_user


def _from_kyc(error: kyc.KycError) -> LocalizedHTTPException:
    return _error(error.status_code, error.message_key, error.retry_after)


def _responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    text = {
        403: "Only hosts can verify PAN and UPI for payouts.",
        404: "Verification not found for this account.",
        409: "A verification is already in progress, the PAN is linked to another account, or consent was denied.",
        410: "The DigiLocker session expired.",
        422: "Invalid input, consent missing, or rejected by the provider.",
        429: "Too many verification requests. See Retry-After.",
        502: "The provider failed; the verification status is unknown. Try again later.",
        503: "Verification is not configured or temporarily unavailable.",
        504: "The provider timed out.",
    }
    return {code: {"description": text[code], "model": VerificationErrorResponse} for code in (403, *codes)}


def _require_consent(consent: bool) -> None:
    if consent is not True:
        raise _error(422, "verification.consent_required")


def _ensure_configured(client: CashfreeClient) -> None:
    if not client.is_configured():
        logger.error("KYC verification unavailable: Cashfree credentials are not configured")
        raise _error(503, "verification.not_configured")


async def _rate_limit(request: Request, kind: str, user: User) -> None:
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        raise _error(503, "verification.rate_limit_unavailable")
    try:
        allowed, retry_after = await redis.eval(
            RATE_LIMIT_SCRIPT,
            1,
            f"talkbee:kyc:{kind}:{user.id}",
            settings.KYC_VERIFICATION_RATE_LIMIT_MAX_REQUESTS,
            settings.KYC_VERIFICATION_RATE_LIMIT_WINDOW_SECONDS,
        )
        allowed, retry_after = int(allowed), max(1, int(retry_after))
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("KYC rate limiter unavailable: %s", type(exc).__name__)
        raise _error(503, "verification.rate_limit_unavailable") from None
    if allowed != 1:
        raise _error(429, "verification.rate_limited", retry_after)


async def _db(func, *args, **kwargs):
    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except kyc.KycError as exc:
        raise _from_kyc(exc) from None
    except SQLAlchemyError:
        logger.exception("KYC verification storage failed")
        raise _error(503, "verification.storage_unavailable") from None


async def _provider_failed(db: Session, model, record_id, error: CashfreeAPIError, mapped) -> LocalizedHTTPException:
    status, app_error = mapped
    await run_in_threadpool(
        kyc.fail_verification,
        db,
        model=model,
        record_id=record_id,
        status=status,
        error=error,
        message_key=app_error.message_key,
    )
    return _from_kyc(app_error)


def _pan_data(record: PanVerification, reused: bool = False) -> dict[str, Any]:
    return {
        "verification_id": record.verification_id,
        "verification_method": record.verification_method,
        "status": record.verification_status,
        "provider_status": record.provider_status,
        "masked_pan": record.masked_pan,
        "category": record.category,
        "aadhaar_linked": record.aadhaar_linked,
        "name_match": {
            "customer_name": record.customer_name,
            "registered_name": record.registered_name,
            "match_score": record.name_match_score,
            "match_result": record.name_match_result,
        },
        "provider_name_match": {
            "score": record.provider_name_match_score,
            "result": record.provider_name_match_result,
        },
        "error_code": record.error_code,
        "reused": reused,
        "verified_at": record.verified_at,
        "created_at": record.created_at,
    }


def _digilocker_data(record: PanVerification) -> dict[str, Any]:
    return {
        "verification_id": record.verification_id,
        "status": record.verification_status,
        "provider_status": record.provider_status,
        # Only useful while the customer can still complete consent.
        "authorization_url": record.authorization_url if record.verification_status == "PENDING" else None,
        "created_at": record.created_at,
    }


def _upi_data(record: UpiVerification, reused: bool = False) -> dict[str, Any]:
    return {
        "verification_id": record.verification_id,
        "status": record.verification_status,
        "provider_status": record.provider_status,
        "vpa": record.vpa,
        "name_at_bank": record.name_at_bank,
        "name_match": {
            "customer_name": record.customer_name,
            "registered_name": record.name_at_bank,
            "match_score": record.name_match_score,
            "match_result": record.name_match_result,
        },
        "provider_name_match": {
            "score": record.provider_name_match_score,
            "result": record.provider_name_match_result,
        },
        "ifsc": record.ifsc,
        "masked_bank_account": record.masked_bank_account,
        "bank_name": record.bank_name,
        "bank_branch": record.bank_branch,
        "bank_city": record.bank_city,
        "bank_state": record.bank_state,
        "utr": record.utr,
        "error_code": record.error_code,
        "reused": reused,
        "verified_at": record.verified_at,
        "created_at": record.created_at,
    }


# --------------------------------------------------------------------- PAN


@router.post(
    "/pan",
    response_model=PanVerificationResponse,
    summary="Verify PAN",
    description=(
        "Verify a PAN with Cashfree and compare the registered name with the customer's name. "
        "Requires consent=true. A VERIFIED result for the same PAN and name from the last "
        "KYC_RESULT_REUSE_DAYS days is returned without a new paid check (reused=true). "
        "INVALID and FAILED results are returned with HTTP 200 and the stored status."
    ),
    responses=_responses(409, 422, 429, 502, 503, 504),
)
async def verify_pan(
    payload: PanVerificationRequest,
    request: Request,
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    _require_consent(payload.consent)
    try:
        pan = normalize_pan(payload.pan)
        name = normalize_customer_name(payload.customer_name)
    except KycValidationError as exc:
        raise _error(422, exc.message_key) from None
    _ensure_configured(client)
    await _rate_limit(request, "pan", current_user)

    prepared = await _db(
        kyc.prepare_pan_verification,
        db,
        user_id=current_user.id,
        pan=pan,
        customer_name=name,
        consent_at=kyc.utc_now(),
        environment=client.environment,
    )
    if not prepared.reused:
        try:
            response = await client.request("POST", "/pan", json={"pan": pan, "name": name})
        except CashfreeNotConfiguredError:
            raise _error(503, "verification.not_configured") from None
        except CashfreeAPIError as exc:
            raise await _provider_failed(
                db, PanVerification, prepared.record_id, exc, kyc.map_provider_error(exc, "pan")
            ) from None
        await _db(kyc.finalize_pan_verification, db, record_id=prepared.record_id, data=response.data)

    record = await _db(db.get, PanVerification, prepared.record_id)
    return {"success": True, "data": _pan_data(record, prepared.reused)}


@router.post(
    "/pan/digilocker",
    response_model=DigiLockerSessionResponse,
    summary="Start DigiLocker PAN Verification",
    description=(
        "Create a Cashfree DigiLocker session that asks the customer to share their PAN. "
        "Requires consent=true. Open authorization_url for the customer, then poll the "
        "status endpoint and fetch the document once consent is given."
    ),
    responses=_responses(422, 429, 502, 503, 504),
)
async def start_digilocker(
    payload: DigiLockerRequest,
    request: Request,
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    _require_consent(payload.consent)
    name = None
    if payload.customer_name is not None and payload.customer_name.strip():
        try:
            name = normalize_customer_name(payload.customer_name)
        except KycValidationError as exc:
            raise _error(422, exc.message_key) from None
    _ensure_configured(client)
    # The PAN from DigiLocker is stored encrypted: fail before paying if we cannot.
    await _db(kyc.get_crypto)
    await _rate_limit(request, "digilocker", current_user)

    prepared = await _db(
        kyc.prepare_digilocker_session,
        db,
        user_id=current_user.id,
        customer_name=name,
        consent_at=kyc.utc_now(),
        environment=client.environment,
    )
    try:
        response = await client.request(
            "POST", "/digilocker", json=kyc.digilocker_create_payload(prepared.verification_id)
        )
    except CashfreeNotConfiguredError:
        raise _error(503, "verification.not_configured") from None
    except CashfreeAPIError as exc:
        raise await _provider_failed(
            db, PanVerification, prepared.record_id, exc, kyc.map_provider_error(exc, "digilocker")
        ) from None
    record = await _db(kyc.finalize_digilocker_session, db, record_id=prepared.record_id, data=response.data)
    return {"success": True, "data": _digilocker_data(record)}


@router.get(
    "/pan/digilocker/{verification_id}/status",
    response_model=DigiLockerSessionResponse,
    summary="Get DigiLocker Session Status",
    description=(
        "Refresh a DigiLocker session from Cashfree. PENDING while the customer has not "
        "finished (provider_status AUTHENTICATED means the document can be fetched), "
        "EXPIRED when the link lapsed, CANCELLED when consent was denied. Only the owner can read it."
    ),
    responses=_responses(404, 502, 503, 504),
)
async def digilocker_status(
    verification_id: str = Path(description="DigiLocker verification ID returned when the session was created.", pattern=VERIFICATION_ID_PATTERN),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    record = await _db(
        kyc.get_owned_pan_verification,
        db,
        user_id=current_user.id,
        verification_id=verification_id,
        method="DIGILOCKER",
    )
    if record.verification_status != "PENDING":
        return {"success": True, "data": _digilocker_data(record)}
    _ensure_configured(client)
    try:
        response = await client.request("GET", "/digilocker", params={"verification_id": verification_id})
    except CashfreeAPIError as exc:
        _, app_error = kyc.map_provider_error(exc, "digilocker")
        # A failed status read leaves the session untouched.
        raise _from_kyc(app_error) from None
    record = await _db(kyc.apply_digilocker_status, db, record_id=record.id, data=response.data)
    return {"success": True, "data": _digilocker_data(record)}


@router.get(
    "/pan/digilocker/{verification_id}/document",
    response_model=DigiLockerDocumentResponse,
    summary="Get DigiLocker PAN Result",
    description=(
        "Fetch the PAN the customer shared through DigiLocker and complete the verification. "
        "Returns the masked PAN, PAN name and category only: no document files, date of birth "
        "or gender are returned, and date of birth and gender are not stored. When "
        "KYC_STORE_PAN_PDF is on, the DigiLocker-issued PAN PDF is kept encrypted for admin "
        "review; if it cannot be fetched the verification still completes. Status stays "
        "PENDING until the customer finishes."
    ),
    responses=_responses(404, 409, 410, 422, 502, 503, 504),
)
async def digilocker_document(
    verification_id: str = Path(description="DigiLocker verification ID returned when the session was created.", pattern=VERIFICATION_ID_PATTERN),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    record = await _db(
        kyc.get_owned_pan_verification,
        db,
        user_id=current_user.id,
        verification_id=verification_id,
        method="DIGILOCKER",
    )
    if record.verification_status == "VERIFIED":
        return {"success": True, "data": _pan_data(record)}
    if record.verification_status != "PENDING":
        key = {
            "EXPIRED": "verification.session_expired",
            "CANCELLED": "verification.consent_denied",
        }.get(record.verification_status, "verification.session_closed")
        raise _error(410 if record.verification_status == "EXPIRED" else 409, key)
    _ensure_configured(client)
    try:
        response = await client.request(
            "GET",
            "/digilocker/document/PAN",
            params={
                "verification_id": verification_id,
                # Cashfree returns the DigiLocker-signed PDF as a 48-hour link.
                "include_pdf": "true" if settings.KYC_STORE_PAN_PDF else "false",
            },
            accepted_statuses=(200, 202),
        )
    except CashfreeAPIError as exc:
        mapped = kyc.map_digilocker_document_error(exc)
        if not kyc.ends_digilocker_session(exc):
            # Outages and our own configuration errors keep the session open.
            raise _from_kyc(mapped[1]) from None
        raise await _provider_failed(db, PanVerification, record.id, exc, mapped) from None
    record = await _db(
        kyc.apply_digilocker_document,
        db,
        record_id=record.id,
        http_status=response.http_status,
        data=response.data,
    )
    if record.verification_status == "VERIFIED":
        await _keep_pan_pdf(db, client, record, response.data.get("pdf_file"))
    return {"success": True, "data": _pan_data(record)}


async def _keep_pan_pdf(db: Session, client: CashfreeClient, record: PanVerification, url: Any) -> None:
    """Store the DigiLocker PAN PDF. Never fails the verification: the PAN is verified either way."""

    if not settings.KYC_STORE_PAN_PDF:
        return
    if not isinstance(url, str) or not url:
        logger.info("DigiLocker returned no PAN PDF for verification %s", record.id)
        return
    try:
        content = await client.download_pdf(url, max_bytes=settings.KYC_PAN_PDF_MAX_BYTES)
    except CashfreeFileError as exc:
        # The link grants access to the file, so only the reason is logged.
        logger.warning("PAN PDF download failed for verification %s: %s", record.id, exc)
        return
    try:
        await run_in_threadpool(kyc.store_pan_document, db, record_id=record.id, content=content)
    except (SQLAlchemyError, KycCryptoConfigurationError):
        logger.exception("Storing the PAN PDF failed for verification %s", record.id)


# --------------------------------------------------------------------- UPI


@router.post(
    "/upi",
    response_model=UpiVerificationResponse,
    summary="Verify UPI ID",
    description=(
        "Verify a UPI ID with a Cashfree UPI penny drop and compare the bank account name with "
        "the customer's name. Requires consent=true; the consent time and purpose are sent to "
        "Cashfree. INVALID and ACCOUNT_BLOCKED are returned with HTTP 200. A VALID result for "
        "the same UPI ID and name from the last KYC_RESULT_REUSE_DAYS days is reused."
    ),
    responses=_responses(409, 422, 429, 502, 503, 504),
)
async def verify_upi(
    payload: UpiVerificationRequest,
    request: Request,
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    _require_consent(payload.consent)
    try:
        vpa = normalize_vpa(payload.vpa)
        name = normalize_customer_name(payload.customer_name)
    except KycValidationError as exc:
        raise _error(422, exc.message_key) from None
    _ensure_configured(client)
    await _rate_limit(request, "upi", current_user)

    prepared = await _db(
        kyc.prepare_upi_verification,
        db,
        user_id=current_user.id,
        vpa=vpa,
        customer_name=name,
        consent_at=kyc.utc_now(),
        environment=client.environment,
    )
    if not prepared.reused:
        record = await _db(db.get, UpiVerification, prepared.record_id)
        try:
            response = await client.request("POST", "/upi/penny-drop", json=kyc.upi_penny_drop_payload(record))
        except CashfreeNotConfiguredError:
            raise _error(503, "verification.not_configured") from None
        except CashfreeAPIError as exc:
            raise await _provider_failed(
                db, UpiVerification, prepared.record_id, exc, kyc.map_provider_error(exc, "upi")
            ) from None
        await _db(kyc.finalize_upi_verification, db, record_id=prepared.record_id, data=response.data)

    record = await _db(db.get, UpiVerification, prepared.record_id)
    return {"success": True, "data": _upi_data(record, prepared.reused)}


@router.get(
    "/upi/history",
    response_model=UpiHistoryResponse,
    summary="UPI Verification History",
    description="List the authenticated host's UPI verifications, newest first, with optional status and date filters.",
    responses=_responses(),
)
async def upi_verification_history(
    page: int = Query(1, ge=1, description="Page number, starting at 1."),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)."),
    status: Literal["PENDING", "VALID", "INVALID", "ACCOUNT_BLOCKED", "FAILED", "EXPIRED"] | None = Query(
        None, description="Only return verifications with this status."
    ),
    from_date: date | None = Query(None, description="Only verifications created on or after this UTC date (YYYY-MM-DD)."),
    to_date: date | None = Query(None, description="Only verifications created on or before this UTC date (YYYY-MM-DD)."),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
):
    if from_date and to_date and from_date > to_date:
        raise _error(422, "verification.invalid_date_range")
    items, total = await _db(
        kyc.upi_history,
        db,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        status=status,
        from_date=from_date,
        to_date=to_date,
    )
    return {
        "success": True,
        "data": {
            "items": [_upi_data(item) for item in items],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": kyc.total_pages(total, page_size),
            },
        },
    }


@router.get(
    "/upi/{verification_id}",
    response_model=UpiVerificationResponse,
    summary="Get UPI Verification",
    description="Return one stored UPI verification. Only the user who created it can read it.",
    responses=_responses(404),
)
async def get_upi_verification(
    verification_id: str = Path(description="UPI verification ID returned by POST /api/v1/verification/upi.", pattern=VERIFICATION_ID_PATTERN),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
):
    record = await _db(
        kyc.get_owned_upi_verification, db, user_id=current_user.id, verification_id=verification_id
    )
    return {"success": True, "data": _upi_data(record)}


# --------------------------------------------------------------------- KYC


@router.get(
    "/kyc/status",
    response_model=KycStatusResponse,
    summary="KYC Verification Status",
    description=(
        "Summarize the latest PAN and UPI verifications. kyc_status is VERIFIED only when the PAN "
        "is VERIFIED, the UPI ID is VALID, both names match the customer's name, and the PAN name "
        "matches the bank account name. This is the app's own status, not a regulatory KYC decision."
    ),
    responses=_responses(),
)
async def kyc_status(
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
):
    summary = await _db(kyc.kyc_summary, db, user_id=current_user.id)
    return {"success": True, "data": summary}
