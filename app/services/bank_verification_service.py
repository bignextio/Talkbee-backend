"""Bank account verification through Cashfree Reverse Penny Drop (RPD): status only.

Implements POST /verification/reverse-penny-drop (create; returns UPI payment
links and a QR code valid for 10 minutes) and GET /verification/remitter/status
(operationId VrsReversePennyDropFetchStatus).

The create call is never retried. The status call is a read: it is retried on
timeouts, network errors, 429 and 5xx. Results only ever come from Cashfree, never from the client. Bank
account numbers are encrypted at rest and never logged; UPI IDs are never
logged.
"""

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.bank_verification import RPD_REVERSAL_STATUSES, RPD_STATUSES, BankVerification
from app.models.user import User
from app.services.cashfree_client import CashfreeAPIError, CashfreeClient
from app.services.kyc_validation import mask_account
from app.services.kyc_verification_service import BANK_ACCOUNT_CONTEXT, KycError, get_crypto, utc_now

logger = logging.getLogger(__name__)

STATUS_PATH = "/remitter/status"
CREATE_PATH = "/reverse-penny-drop"
LINK_VALIDITY = timedelta(minutes=10)
# Keep showing a link only while there is time left to pay.
_LINK_MARGIN = timedelta(seconds=30)
_LINK_SCHEMES = {
    "upi_link": ("upi://",),
    "gpay": ("tez://", "gpay://"),
    "phonepe": ("phonepe://",),
    "paytm": ("paytmmp://", "paytm://"),
    "bhim": ("bhim://", "upi://"),
    "url": ("https://",),
}
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_MAX_QR_CHARS = 200_000
VERIFICATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,50}$")
REF_ID_RE = re.compile(r"^[0-9]{1,20}$")
_TOKEN_RE = re.compile(r"^[A-Z0-9_]{1,40}$")
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_IST = timezone(timedelta(hours=5, minutes=30))
_MAX_BACKOFF_SECONDS = 5.0

# No further status changes are expected: refreshing is skipped.
FINAL_STATUSES = {"FAILURE", "EXPIRED"}
FINAL_REVERSAL_STATUSES = {"TRANSFER_SUCCESS", "FAILED"}

# Labels and tones for app and admin badges.
STATUS_DISPLAY = {
    "CREATED": ("Waiting for payment", "info"),
    "SUCCESS": ("Verified", "success"),
    "FAILURE": ("Failed", "danger"),
    "EXPIRED": ("Expired", "neutral"),
}
REVERSAL_DISPLAY = {
    "PENDING": ("Refund pending", "warning"),
    "TRANSFER_INITIATED": ("Refund initiated", "info"),
    "TRANSFER_SUCCESS": ("Refunded", "success"),
    "FAILED": ("Refund failed", "danger"),
}


class BankVerificationInputError(ValueError):
    """A reference ID or verification ID is missing or malformed."""


# --------------------------------------------------------------------------
# Cashfree call
# --------------------------------------------------------------------------


def status_query(*, verification_id: str | None = None, ref_id: str | None = None) -> dict[str, str]:
    """Exactly one identifier, as Cashfree's status API accepts either."""

    if (verification_id is None) == (ref_id is None):
        raise BankVerificationInputError("Send exactly one of verification_id or ref_id")
    if verification_id is not None:
        if not isinstance(verification_id, str) or not VERIFICATION_ID_RE.fullmatch(verification_id):
            raise BankVerificationInputError("Invalid verification_id")
        return {"verification_id": verification_id}
    if not isinstance(ref_id, str) or not REF_ID_RE.fullmatch(ref_id):
        raise BankVerificationInputError("Invalid ref_id")
    return {"ref_id": ref_id}


def _transient(error: CashfreeAPIError) -> bool:
    return error.http_status is None or error.http_status == 429 or error.http_status >= 500


async def fetch_rpd_status(
    client: CashfreeClient,
    *,
    verification_id: str | None = None,
    ref_id: str | None = None,
    retries: int | None = None,
    sleep: Callable[[float], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Return Cashfree's status body. Raises CashfreeAPIError after the last attempt."""

    params = status_query(verification_id=verification_id, ref_id=ref_id)
    extra = client.config.BANK_VERIFICATION_STATUS_RETRIES if retries is None else retries
    for attempt in range(extra + 1):
        try:
            response = await client.request("GET", STATUS_PATH, params=params)
            return response.data
        except CashfreeAPIError as error:
            if attempt >= extra or not _transient(error):
                raise
            delay = min(float(error.retry_after or 0.5 * 2**attempt), _MAX_BACKOFF_SECONDS)
            logger.info(
                "Cashfree RPD status retry %s/%s after status=%s code=%s",
                attempt + 1, extra, error.http_status, error.code,
            )
            await (sleep or asyncio.sleep)(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def map_status_error(error: CashfreeAPIError) -> KycError:
    """Application error for a failed status check. Uses existing messages."""

    status, code = error.http_status, error.code
    if status is None:
        if error.is_timeout:
            return KycError(504, "verification.provider_timeout")
        return KycError(502, "verification.provider_failed")
    if status == 400 and code == "invalid_request":
        # "Please enter a valid verification_id / ref_id": Cashfree has no such request.
        return KycError(404, "verification.not_found")
    if status in (400, 401, 403):
        # Credentials, test keys in production, IP whitelist, signature: our setup.
        logger.error("Cashfree rejected the RPD status request: status=%s code=%s", status, code)
        return KycError(503, "verification.provider_unavailable")
    if status == 429:
        return KycError(429, "verification.provider_rate_limited", retry_after=error.retry_after or 60)
    return KycError(502, "verification.provider_failed")


def create_payload(record: BankVerification, *, name: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"verification_id": record.verification_id}
    if name:
        payload["name"] = name[:100]
    return payload


async def create_rpd_request(client: CashfreeClient, payload: dict[str, Any]) -> dict[str, Any]:
    """One create call, never retried: a retry could open a second payable link."""

    response = await client.request("POST", CREATE_PATH, json=payload)
    return response.data


def map_create_error(error: CashfreeAPIError) -> KycError:
    if error.http_status == 422 and error.code == "insufficient_balance":
        logger.error("Cashfree RPD create failed: Secure ID balance is too low")
        return KycError(503, "verification.provider_unavailable")
    if error.http_status == 400 and error.code == "invalid_verification_id":
        return KycError(409, "verification.in_progress")
    if error.http_status is not None and error.http_status == 400:
        logger.error("Cashfree rejected the RPD create request: code=%s", error.code)
        return KycError(503, "verification.provider_unavailable")
    return map_status_error(error)


@dataclass(frozen=True)
class RpdLinks:
    ref_id: str | None
    valid_until: datetime
    links: dict[str, str]


def _valid_until(value: Any, now: datetime) -> datetime:
    """Cashfree documents "YYYY-MM-DD HH:MM:SS" (IST) and shows ISO 8601 too."""

    text = _text(value, 40)
    moment = None
    if text:
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            moment = None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=_IST)
    fallback = now + LINK_VALIDITY
    # Never trust a validity beyond Cashfree's documented 10 minutes.
    return fallback if moment is None or moment > fallback + timedelta(minutes=1) else moment


def parse_create(data: dict[str, Any], *, verification_id: str, now: datetime) -> RpdLinks:
    if not isinstance(data, dict):
        raise ValueError("Cashfree RPD create body is not an object")
    echoed = _text(data.get("verification_id"), 50)
    if echoed is not None and echoed != verification_id:
        raise ValueError("Cashfree RPD create answered for another request")
    links = {}
    for key, schemes in _LINK_SCHEMES.items():
        value = _text(data.get(key), 2048)
        if value and value.startswith(schemes) and not any(c.isspace() for c in value):
            links[key] = value
    qr = data.get("qr_code")
    if isinstance(qr, str):
        qr = qr.strip().removeprefix("data:image/png;base64,")
        if 0 < len(qr) <= _MAX_QR_CHARS and _BASE64_RE.fullmatch(qr) and qr.startswith("iVBORw0KGgo"):
            links["qr_code"] = qr
    if "upi_link" not in links and "qr_code" not in links:
        raise ValueError("Cashfree RPD create returned no payment link")
    ref = _text(data.get("ref_id"), 20)
    return RpdLinks(
        ref_id=ref if ref and REF_ID_RE.fullmatch(ref) else None,
        valid_until=_valid_until(data.get("valid_upto"), now),
        links=links,
    )


def latest_open(db: Session, user_id: uuid.UUID, *, lock: bool = False) -> BankVerification | None:
    query = select(BankVerification).where(
        BankVerification.user_id == user_id, BankVerification.status == "CREATED")
    if lock:
        query = query.with_for_update()
    return db.scalar(query)


def is_payable(record: BankVerification, now: datetime | None = None) -> bool:
    now = now or utc_now()
    return (
        record.status == "CREATED"
        and bool(record.payment_links)
        and record.valid_until is not None
        and record.valid_until - _LINK_MARGIN > now
    )


def supersede(db: Session, record_id: uuid.UUID) -> None:
    """Close an unpaid request whose link has run out, so a new one can open."""

    record = lock_for_refresh(db, record_id)
    if record.status == "CREATED":
        record.status = "EXPIRED"
        record.error_code = "superseded"
        record.payment_links = None
    db.commit()


def start_record(db: Session, *, user_id: uuid.UUID, environment: str) -> BankVerification:
    """Insert the request before calling Cashfree. Raises IntegrityError if one is open."""

    from app.services.kyc_verification_service import new_verification_id

    record = BankVerification(user_id=user_id, verification_id=new_verification_id("rpd"),
                              status="CREATED", environment=environment)
    db.add(record)
    db.commit()
    return record


def store_links(db: Session, *, record_id: uuid.UUID, links: RpdLinks) -> BankVerification:
    record = lock_for_refresh(db, record_id)
    if record.ref_id is None:
        record.ref_id = links.ref_id
    record.payment_links = links.links
    record.valid_until = links.valid_until
    record.error_code = None
    db.commit()
    return record


def abandon(db: Session, *, record_id: uuid.UUID, code: str) -> None:
    """The create call failed: nothing the host can pay. Never raises."""

    try:
        db.rollback()
        record = db.get(BankVerification, record_id)
        if record is not None and record.status == "CREATED":
            record.status = "EXPIRED"
            record.error_code = code[:64]
            record.payment_links = None
            db.commit()
    except Exception:  # noqa: BLE001 - best effort only
        db.rollback()
        logger.exception("Could not close the failed RPD request")


def verified_pan_name(db: Session, user_id: uuid.UUID) -> str | None:
    from app.models.kyc_verification import PanVerification

    return db.scalar(
        select(PanVerification.registered_name)
        .where(PanVerification.user_id == user_id, PanVerification.verification_status == "VERIFIED")
        .order_by(PanVerification.verified_at.desc())
        .limit(1)
    )


def latest_success(db: Session, user_id: uuid.UUID) -> BankVerification | None:
    """The newest paid verification that names a UPI ID to pay out to."""

    return db.scalar(
        select(BankVerification)
        .where(BankVerification.user_id == user_id, BankVerification.status == "SUCCESS",
               BankVerification.upi.is_not(None), BankVerification.name_at_bank.is_not(None))
        .order_by(func.coalesce(BankVerification.processed_on, BankVerification.updated_at).desc())
        .limit(1)
    )


def latest_any(db: Session, user_id: uuid.UUID) -> BankVerification | None:
    return db.scalar(
        select(BankVerification).where(BankVerification.user_id == user_id)
        .order_by(BankVerification.created_at.desc()).limit(1)
    )


# --------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RpdStatus:
    verification_id: str | None
    ref_id: str | None
    status: str | None
    reversal_status: str | None
    bank_account: str | None
    ifsc: str | None
    upi: str | None
    name_at_bank: str | None
    account_type: str | None
    utr: str | None
    name_match_score: str | None
    name_match_result: str | None
    added_on: datetime | None
    processed_on: datetime | None
    penny_collected_on: datetime | None
    unknown: tuple[str, ...] = ()


def _text(value: Any, limit: int) -> str | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    value = str(value).strip()
    return value[:limit] if value and value != "-" else None


def _token(value: Any) -> str | None:
    text = _text(value, 40)
    text = text.upper() if text else None
    return text if text and _TOKEN_RE.fullmatch(text) else None


def _moment(value: Any) -> datetime | None:
    """Cashfree sends ISO 8601 with +05:30. Malformed values are dropped."""

    text = _text(value, 40)
    if text is None:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=_IST)


def parse_status(data: dict[str, Any]) -> RpdStatus:
    if not isinstance(data, dict):
        raise ValueError("Cashfree RPD status body is not an object")
    unknown = []
    status = _token(data.get("status"))
    if status not in RPD_STATUSES:
        unknown.append("status")
        status = None
    reversal = _token(data.get("reversal_status"))
    if data.get("reversal_status") not in (None, "") and reversal not in RPD_REVERSAL_STATUSES:
        unknown.append("reversal_status")
    if reversal not in RPD_REVERSAL_STATUSES:
        reversal = None
    account = _text(data.get("bank_account"), 40)
    if account is not None and not account.isalnum():
        unknown.append("bank_account")
        account = None
    ifsc = _text(data.get("ifsc"), 11)
    ifsc = ifsc.upper() if ifsc else None
    ref_id = _text(data.get("ref_id"), 20)
    return RpdStatus(
        verification_id=_text(data.get("verification_id"), 50),
        ref_id=ref_id if ref_id and REF_ID_RE.fullmatch(ref_id) else None,
        status=status,
        reversal_status=reversal,
        bank_account=account,
        ifsc=ifsc if ifsc and _IFSC_RE.fullmatch(ifsc) else None,
        upi=_text(data.get("upi"), 255),
        name_at_bank=_text(data.get("name_at_bank"), 200),
        account_type=_token(data.get("account_type")),
        utr=_text(data.get("utr"), 40),
        name_match_score=_text(data.get("name_match_score"), 10),
        name_match_result=_token(data.get("name_match_result")),
        added_on=_moment(data.get("added_on")),
        processed_on=_moment(data.get("processed_on")),
        penny_collected_on=_moment(data.get("penny_collected_on")),
        unknown=tuple(unknown),
    )


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------


def is_final(record: BankVerification) -> bool:
    if record.status in FINAL_STATUSES:
        return True
    return record.status == "SUCCESS" and record.reversal_status in FINAL_REVERSAL_STATUSES


def get_owned(db: Session, *, user_id: uuid.UUID, verification_id: str) -> BankVerification:
    """404 for another user's verification too, so IDs can't be probed."""

    record = db.scalar(select(BankVerification).where(
        BankVerification.verification_id == verification_id,
        BankVerification.user_id == user_id,
    ))
    if record is None:
        raise KycError(404, "verification.not_found")
    return record


def lock_for_refresh(db: Session, record_id: uuid.UUID) -> BankVerification:
    record = db.scalar(select(BankVerification).where(BankVerification.id == record_id).with_for_update())
    if record is None:
        raise KycError(404, "verification.not_found")
    return record


def apply_status(
    db: Session,
    *,
    record_id: uuid.UUID,
    result: RpdStatus,
    config: Settings = settings,
) -> BankVerification:
    """Store one status result. Caller commits; any error leaves it for rollback."""

    record = lock_for_refresh(db, record_id)
    now = utc_now()
    record.last_checked_at = now
    if (result.verification_id is not None and result.verification_id != record.verification_id) or (
        record.ref_id is not None and result.ref_id is not None and result.ref_id != record.ref_id
    ):
        # Never attach another request's bank details to this user.
        logger.error("Cashfree RPD status for %s returned a different request", record.verification_id)
        record.error_code = "mismatched_response"
        return record

    if record.ref_id is None and result.ref_id is not None:
        record.ref_id = result.ref_id
    if result.status is not None:
        record.status = result.status
        if result.status != "CREATED":
            record.payment_links = None  # paid, failed or expired: nothing left to pay
    if result.reversal_status is not None:
        record.reversal_status = result.reversal_status
    if result.bank_account is not None:
        record.bank_account_encrypted = get_crypto(config).encrypt(result.bank_account, context=BANK_ACCOUNT_CONTEXT)
        record.masked_bank_account = mask_account(result.bank_account)
    for field in ("ifsc", "upi", "name_at_bank", "account_type", "utr", "name_match_score",
                  "name_match_result", "added_on", "processed_on", "penny_collected_on"):
        value = getattr(result, field)
        if value is not None:
            setattr(record, field, value)
    record.error_code = "unknown_provider_value" if result.unknown else None
    if result.unknown:
        logger.warning("Cashfree RPD status for %s had unexpected %s", record.verification_id, ",".join(result.unknown))
    db.flush([record])
    return record


def record_check_failure(db: Session, *, record_id: uuid.UUID, code: str) -> None:
    """Note a failed status check. Never raises, so the caller's error wins."""

    try:
        db.rollback()
        record = db.get(BankVerification, record_id)
        if record is not None:
            record.last_checked_at = utc_now()
            record.error_code = code[:64]
            db.commit()
    except Exception:  # noqa: BLE001 - best effort only
        db.rollback()
        logger.exception("Could not record the failed RPD status check")


# --------------------------------------------------------------------------
# Presentation
# --------------------------------------------------------------------------


def _badge(value: str | None, table: dict[str, tuple[str, str]]) -> dict[str, str] | None:
    if value is None:
        return None
    label, tone = table.get(value, (value.replace("_", " ").title(), "neutral"))
    return {"value": value, "label": label, "tone": tone}


def _payment(record: BankVerification) -> dict[str, Any] | None:
    """The links to pay Rs 1, only while they can still be used."""

    if not is_payable(record):
        return None
    links = record.payment_links or {}
    return {"valid_until": record.valid_until, **{key: links.get(key) for key in (*_LINK_SCHEMES, "qr_code")}}


def bank_verification_data(record: BankVerification, *, refreshed: bool | None = None) -> dict[str, Any]:
    data = {
        "verification_id": record.verification_id,
        "ref_id": record.ref_id,
        "status": record.status,
        "status_display": _badge(record.status, STATUS_DISPLAY),
        "reversal_status": record.reversal_status,
        "reversal_display": _badge(record.reversal_status, REVERSAL_DISPLAY),
        "masked_bank_account": record.masked_bank_account,
        "ifsc": record.ifsc,
        "upi": record.upi,
        "name_at_bank": record.name_at_bank,
        "account_type": record.account_type,
        "utr": record.utr,
        "name_match_score": record.name_match_score,
        "name_match_result": record.name_match_result,
        "added_on": record.added_on,
        "processed_on": record.processed_on,
        "penny_collected_on": record.penny_collected_on,
        "last_checked_at": record.last_checked_at,
        "error_code": record.error_code,
        "is_final": is_final(record),
        "payment": _payment(record),
        "created_at": record.created_at,
    }
    if refreshed is not None:
        data["refreshed"] = refreshed
    return data


def admin_list(
    db: Session,
    *,
    page: int,
    page_size: int,
    user_id: uuid.UUID | None = None,
    status: str | None = None,
) -> tuple[list[tuple[BankVerification, User]], int]:
    query = select(BankVerification, User).join(User, User.id == BankVerification.user_id)
    if user_id is not None:
        query = query.where(BankVerification.user_id == user_id)
    if status is not None:
        query = query.where(BankVerification.status == status)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.execute(
        query.order_by(BankVerification.created_at.desc(), BankVerification.id)
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    return [tuple(row) for row in rows], total


def admin_get(db: Session, verification_id: str) -> tuple[BankVerification, User]:
    row = db.execute(
        select(BankVerification, User).join(User, User.id == BankVerification.user_id)
        .where(BankVerification.verification_id == verification_id)
    ).first()
    if row is None:
        raise KycError(404, "verification.not_found")
    return row[0], row[1]


def admin_data(record: BankVerification, user: User) -> dict[str, Any]:
    return {
        **bank_verification_data(record),
        "user": {"id": user.id, "name": user.name, "email": user.email},
        "environment": record.environment,
        "updated_at": record.updated_at,
    }
