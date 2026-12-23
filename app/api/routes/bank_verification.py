"""Bank account verification (Cashfree Reverse Penny Drop): /api/v1/bank-verification.

The host pays Rs 1 from their UPI app; Cashfree reports the paying bank
account and UPI ID, which becomes the payout account. Hosts only. A host
can read only their own verifications; another user's ID answers 404.
Statuses only come from Cashfree; the client never supplies one.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, Path, Request
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.routes.kyc_verification import _rate_limit as kyc_rate_limit
from app.api.routes.kyc_verification import get_current_host_user
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.user import User
from app.schemas.bank_verification import (
    BankVerificationRefreshResponse,
    BankVerificationResponse,
    BankVerificationStartRequest,
    BankVerificationStartResponse,
)
from app.schemas.kyc_verification import VerificationErrorResponse
from app.services import bank_verification_service as bank
from app.services.cashfree_client import CashfreeAPIError, CashfreeClient, CashfreeNotConfiguredError, get_cashfree_client
from app.services.kyc_verification_service import KycError, get_crypto
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/bank-verification", tags=["Bank Verification"])

VERIFICATION_ID_PATTERN = r"^[A-Za-z0-9._-]{1,50}$"


def _error(status_code: int, key: str, retry_after: int | None = None) -> LocalizedHTTPException:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return LocalizedHTTPException(status_code=status_code, message_key=key, headers=headers)


def _from_kyc(error: KycError) -> LocalizedHTTPException:
    return _error(error.status_code, error.message_key, error.retry_after)


def _responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    text = {
        403: "Only hosts can verify a bank account for payouts.",
        409: "A verification is already being created. Try again.",
        404: "No such verification for this account (also for another user's ID).",
        422: "Malformed verification ID, or consent missing.",
        429: "Too many refreshes, or Cashfree is rate limiting. See Retry-After.",
        502: "Cashfree failed or answered unexpectedly; the stored status is unchanged.",
        503: "Not configured, Cashfree rejected our credentials or IP, or storage is unavailable.",
        504: "Cashfree timed out.",
    }
    return {code: {"description": text[code], "model": VerificationErrorResponse} for code in (403, *codes)}


async def _db(func, *args, **kwargs):
    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except KycError as exc:
        raise _from_kyc(exc) from None
    except SQLAlchemyError:
        logger.exception("Bank verification storage failed")
        raise _error(503, "verification.storage_unavailable") from None


async def _rate_limit(request: Request, user: User) -> None:
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        raise _error(503, "verification.rate_limit_unavailable")
    try:
        allowed, retry_after = await redis.eval(
            RATE_LIMIT_SCRIPT,
            1,
            f"talkbee:bank-verification:refresh:{user.id}",
            settings.BANK_VERIFICATION_REFRESH_RATE_LIMIT_MAX_REQUESTS,
            settings.BANK_VERIFICATION_REFRESH_RATE_LIMIT_WINDOW_SECONDS,
        )
        allowed, retry_after = int(allowed), max(1, int(retry_after))
    except (RedisError, TypeError, ValueError) as exc:
        logger.error("Bank verification rate limiter unavailable: %s", type(exc).__name__)
        raise _error(503, "verification.rate_limit_unavailable") from None
    if allowed != 1:
        raise _error(429, "verification.rate_limited", retry_after)


def _store(db: Session, record_id, result: bank.RpdStatus):
    try:
        record = bank.apply_status(db, record_id=record_id, result=result)
        db.commit()
        return record
    except Exception:
        db.rollback()
        raise


def _start(db: Session, *, user_id, environment: str):
    try:
        return bank.start_record(db, user_id=user_id, environment=environment)
    except IntegrityError:
        db.rollback()
        raise KycError(409, "verification.in_progress") from None


async def _refresh_open(db: Session, client: CashfreeClient, record):
    """Ask Cashfree what happened to an unpaid request before replacing it."""

    try:
        body = await bank.fetch_rpd_status(client, verification_id=record.verification_id)
    except CashfreeAPIError as error:
        if error.http_status == 400 and error.code == "invalid_request":
            return None  # Cashfree never created it: nothing to keep
        raise _from_kyc(bank.map_status_error(error)) from None
    try:
        result = bank.parse_status(body)
    except ValueError:
        raise _error(502, "verification.provider_failed") from None
    return await _db(_store, db, record.id, result)


@router.post(
    "",
    response_model=BankVerificationStartResponse,
    summary="Start Bank Verification",
    description=(
        "Creates a Cashfree Reverse Penny Drop request and returns how to pay Rs 1: UPI app deep "
        "links and a QR code, valid for about 10 minutes. The Rs 1 is refunded by Cashfree. Then poll "
        "GET /{verification_id}/refresh until is_final. If a payable request is already open it is "
        "returned (reused true) instead of creating another. A successful verification with a UPI ID "
        "becomes the host's payout account. Rate limited with the other KYC verifications."
    ),
    responses=_responses(409, 422, 429, 502, 503, 504),
)
async def start_bank_verification(
    request: Request,
    payload: BankVerificationStartRequest,
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    if payload.consent is not True:
        raise _error(422, "verification.consent_required")
    if not client.is_configured():
        logger.error("Bank verification unavailable: Cashfree credentials are not configured")
        raise _error(503, "verification.not_configured")
    try:
        get_crypto()
    except KycError as exc:
        raise _from_kyc(exc) from None

    open_record = await _db(bank.latest_open, db, current_user.id)
    if open_record is not None:
        if bank.is_payable(open_record):
            return {"success": True, "data": {**bank.bank_verification_data(open_record), "reused": True}}
        refreshed = await _refresh_open(db, client, open_record)
        if refreshed is not None and refreshed.status == "SUCCESS":
            return {"success": True, "data": {**bank.bank_verification_data(refreshed), "reused": True}}
        if refreshed is None or refreshed.status == "CREATED":
            await _db(bank.supersede, db, open_record.id)

    await kyc_rate_limit(request, "rpd", current_user)
    record = await _db(_start, db, user_id=current_user.id, environment=client.environment)
    record_id, verification_id = record.id, record.verification_id
    name = await _db(bank.verified_pan_name, db, current_user.id)
    try:
        body = await bank.create_rpd_request(client, bank.create_payload(record, name=name))
    except CashfreeNotConfiguredError:
        await run_in_threadpool(bank.abandon, db, record_id=record_id, code="not_configured")
        raise _error(503, "verification.not_configured") from None
    except CashfreeAPIError as error:
        await run_in_threadpool(bank.abandon, db, record_id=record_id, code=error.code)
        raise _from_kyc(bank.map_create_error(error)) from None
    try:
        links = bank.parse_create(body, verification_id=verification_id, now=bank.utc_now())
    except ValueError:
        logger.error("Cashfree RPD create for %s returned an unusable body", verification_id)
        await run_in_threadpool(bank.abandon, db, record_id=record_id, code="malformed_response")
        raise _error(502, "verification.provider_failed") from None
    record = await _db(bank.store_links, db, record_id=record_id, links=links)
    return {"success": True, "data": {**bank.bank_verification_data(record), "reused": False}}


@router.get(
    "/{verification_id}",
    response_model=BankVerificationResponse,
    summary="Get Bank Verification",
    description=(
        "The stored Reverse Penny Drop verification: status, refund (reversal) status, masked bank "
        "account, IFSC, account holder name and name match. Does not call Cashfree. Only the host "
        "who owns it can read it."
    ),
    responses=_responses(404, 422),
)
async def get_bank_verification(
    verification_id: str = Path(description="Our verification ID for the RPD request.", pattern=VERIFICATION_ID_PATTERN),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
):
    record = await _db(bank.get_owned, db, user_id=current_user.id, verification_id=verification_id)
    return {"success": True, "data": bank.bank_verification_data(record)}


@router.get(
    "/{verification_id}/refresh",
    response_model=BankVerificationRefreshResponse,
    summary="Refresh Bank Verification",
    description=(
        "Fetches the current status from Cashfree (GET /verification/remitter/status), stores it and "
        "returns it. Timeouts, network errors, 429 and 5xx are retried briefly. When the verification "
        "is already final (FAILURE, EXPIRED, or SUCCESS with the refund settled) Cashfree is not called "
        "and refreshed is false. Rate limited per user."
    ),
    responses=_responses(404, 422, 429, 502, 503, 504),
)
async def refresh_bank_verification(
    request: Request,
    verification_id: str = Path(description="Our verification ID for the RPD request.", pattern=VERIFICATION_ID_PATTERN),
    current_user: User = Depends(get_current_host_user),
    db: Session = Depends(get_db),
    client: CashfreeClient = Depends(get_cashfree_client),
):
    record = await _db(bank.get_owned, db, user_id=current_user.id, verification_id=verification_id)
    if bank.is_final(record):
        return {"success": True, "data": bank.bank_verification_data(record, refreshed=False)}

    await _rate_limit(request, current_user)
    if not client.is_configured():
        logger.error("Bank verification unavailable: Cashfree credentials are not configured")
        raise _error(503, "verification.not_configured")
    try:
        get_crypto()  # fail before calling Cashfree if bank details couldn't be stored
    except KycError as exc:
        raise _from_kyc(exc) from None

    record_id = record.id
    try:
        body = await bank.fetch_rpd_status(client, verification_id=record.verification_id)
    except CashfreeNotConfiguredError:
        raise _error(503, "verification.not_configured") from None
    except CashfreeAPIError as error:
        await run_in_threadpool(bank.record_check_failure, db, record_id=record_id, code=error.code)
        raise _from_kyc(bank.map_status_error(error)) from None

    try:
        result = bank.parse_status(body)
    except ValueError:
        await run_in_threadpool(bank.record_check_failure, db, record_id=record_id, code="malformed_response")
        raise _error(502, "verification.provider_failed") from None

    record = await _db(_store, db, record_id, result)
    if record.error_code == "mismatched_response":
        raise _error(502, "verification.provider_failed")
    return {"success": True, "data": bank.bank_verification_data(record, refreshed=True)}
