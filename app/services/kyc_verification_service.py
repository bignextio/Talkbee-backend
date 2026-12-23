"""PAN (direct and DigiLocker) and UPI penny drop verification.

Database work is synchronous (the app's Session); provider calls are async.
Routes run the database steps in the threadpool around each provider call:

    prepare (commit PENDING row) -> Cashfree call -> finalize (commit result)

A committed PENDING row plus a partial unique index allows only one paid
request per user and kind at a time. Nothing is retried automatically.
"""

import hashlib
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.kyc_verification import PanDocument, PanVerification, UpiVerification
from app.services.cashfree_client import CashfreeAPIError
from app.services.kyc_crypto import KycCrypto, KycCryptoConfigurationError
from app.services.kyc_validation import mask_account, mask_pan, mask_vpa
from app.services.name_matching import EXACT_MATCH, MATCH, UNAVAILABLE, match_names

logger = logging.getLogger(__name__)

# Cashfree DigiLocker: purpose and company_name at most 50 characters.
DIGILOCKER_PURPOSE = "PAN verification for EmoTalker"
DIGILOCKER_COMPANY = "EmoTalker"

PAN_CONTEXT = "pan"
BANK_ACCOUNT_CONTEXT = "bank-account"
PAN_DOCUMENT_CONTEXT = "pan-document"

PAN_TERMINAL = {"VERIFIED", "INVALID", "FAILED", "EXPIRED", "CANCELLED"}

# Provider 400 codes that mean the customer's input was rejected.
_INPUT_ERROR_CODES = {
    "pan": {"pan_missing", "pan_length_short", "pan_value_invalid", "pan_length_exceeded"},
    "upi": {"vpa_value_invalid", "vpa_missing"},
}


class KycError(Exception):
    """An application error for the route to localize."""

    def __init__(
        self,
        status_code: int,
        message_key: str,
        *,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message_key)
        self.status_code = status_code
        self.message_key = message_key
        self.retry_after = retry_after


@dataclass(frozen=True)
class Prepared:
    """Result of a prepare step: a reusable record, or a new PENDING one."""

    record_id: uuid.UUID
    verification_id: str
    reused: bool


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def consent_timestamp_text(moment: datetime) -> str:
    """Cashfree wants UTC ISO-8601 with a Z suffix, e.g. 2025-10-27T09:24:36Z."""

    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_verification_id(prefix: str) -> str:
    # Cashfree: at most 50 characters of [A-Za-z0-9._-].
    return f"{prefix}_{uuid.uuid4().hex}"


def get_crypto(config: Settings | None = None) -> KycCrypto:
    try:
        return KycCrypto(config)
    except KycCryptoConfigurationError:
        logger.error("KYC verification unavailable: KYC_ENCRYPTION_KEY is not configured")
        raise KycError(503, "verification.not_configured") from None


def _stale_cutoff(config: Settings) -> datetime:
    return utc_now() - timedelta(seconds=config.CASHFREE_TIMEOUT + 60)


def _reuse_cutoff(config: Settings) -> datetime | None:
    if config.KYC_RESULT_REUSE_DAYS <= 0:
        return None
    return utc_now() - timedelta(days=config.KYC_RESULT_REUSE_DAYS)


def _commit(db: Session) -> None:
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise


def _pick(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: data.get(key) for key in keys if key in data}


def _text(value: Any, limit: int) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    value = str(value).strip()
    return value[:limit] if value and value != "-" else None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Provider error mapping
# --------------------------------------------------------------------------


def map_provider_error(error: CashfreeAPIError, kind: str) -> tuple[str, KycError]:
    """Return (record status, application error). Never a success status."""

    status, code = error.http_status, error.code
    if status is None:
        if code == "provider_timeout":
            return "FAILED", KycError(504, "verification.provider_timeout")
        return "FAILED", KycError(502, "verification.provider_failed")
    if status == 400 and code in _INPUT_ERROR_CODES.get(kind, set()):
        key = "verification.invalid_pan" if kind == "pan" else "verification.invalid_vpa"
        return "INVALID", KycError(422, key)
    if status in (400, 401, 403) or code == "insufficient_balance":
        # Credentials, IP whitelist, signature, timestamp or balance: our side.
        logger.error("Cashfree rejected the request: status=%s code=%s", status, code)
        return "FAILED", KycError(503, "verification.provider_unavailable")
    if status == 404:
        return "FAILED", KycError(404, "verification.not_found")
    if status == 409 or code == "verification_already_under_process":
        return "FAILED", KycError(409, "verification.in_progress")
    if status == 422:
        return "FAILED", KycError(422, "verification.rejected")
    if status == 429:
        return "FAILED", KycError(429, "verification.provider_rate_limited", retry_after=error.retry_after or 60)
    return "FAILED", KycError(502, "verification.provider_failed")


# --------------------------------------------------------------------------
# PAN: direct verification
# --------------------------------------------------------------------------


def _expire_stale_pending(db: Session, model, config: Settings, **filters) -> None:
    db.execute(
        update(model)
        .where(
            model.verification_status == "PENDING",
            model.created_at < _stale_cutoff(config),
            *[getattr(model, name) == value for name, value in filters.items()],
        )
        .values(verification_status="FAILED", error_code="stale_pending", updated_at=func.now())
    )


def _pan_linked_to_other_user(db: Session, user_id: uuid.UUID, pan_hash: str) -> bool:
    return (
        db.scalar(
            select(PanVerification.id)
            .where(
                PanVerification.pan_hash == pan_hash,
                PanVerification.verification_status == "VERIFIED",
                PanVerification.user_id != user_id,
            )
            .limit(1)
        )
        is not None
    )


def prepare_pan_verification(
    db: Session,
    *,
    user_id: uuid.UUID,
    pan: str,
    customer_name: str,
    consent_at: datetime,
    environment: str,
    config: Settings = settings,
) -> Prepared:
    crypto = get_crypto(config)
    pan_hash = crypto.lookup_hash(pan, context=PAN_CONTEXT)
    try:
        _expire_stale_pending(db, PanVerification, config, user_id=user_id, verification_method="DIRECT")
        if _pan_linked_to_other_user(db, user_id, pan_hash):
            db.commit()
            raise KycError(409, "verification.pan_already_linked")

        cutoff = _reuse_cutoff(config)
        if cutoff is not None:
            reusable = db.scalar(
                select(PanVerification)
                .where(
                    PanVerification.user_id == user_id,
                    PanVerification.pan_hash == pan_hash,
                    PanVerification.verification_status == "VERIFIED",
                    PanVerification.verified_at >= cutoff,
                    func.lower(PanVerification.customer_name) == customer_name.lower(),
                )
                .order_by(PanVerification.verified_at.desc())
                .limit(1)
            )
            if reusable is not None:
                db.commit()
                return Prepared(reusable.id, reusable.verification_id, True)

        record = PanVerification(
            user_id=user_id,
            verification_id=new_verification_id("pan"),
            verification_method="DIRECT",
            verification_status="PENDING",
            customer_name=customer_name,
            pan_encrypted=crypto.encrypt(pan, context=PAN_CONTEXT),
            pan_hash=pan_hash,
            masked_pan=mask_pan(pan),
            environment=environment,
            consent_given=True,
            consent_timestamp=consent_at,
        )
        db.add(record)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise KycError(409, "verification.in_progress") from None
    except SQLAlchemyError:
        db.rollback()
        logger.exception("PAN verification could not be recorded")
        raise KycError(503, "verification.storage_unavailable") from None
    return Prepared(record.id, record.verification_id, False)


def _pan_status(data: dict[str, Any]) -> tuple[str, str | None]:
    valid = data.get("valid")
    provider_status = _text(data.get("pan_status"), 40)
    if valid is True and provider_status in (None, "VALID"):
        return "VERIFIED", provider_status or "VALID"
    if valid is False or provider_status in ("INVALID", "DELETED", "DEACTIVATED"):
        return "INVALID", provider_status or "INVALID"
    return "FAILED", provider_status


_PAN_RESPONSE_KEYS = (
    "type", "reference_id", "valid", "message", "name_match_score", "name_match_result",
    "aadhaar_seeding_status", "aadhaar_seeding_status_desc", "last_updated_at",
    "pan_status", "pan_status_code", "pan_status_desc",
)


def _aadhaar_linked(value: Any) -> bool | None:
    return {"Y": True, "R": False, "N": False}.get(value) if isinstance(value, str) else None


def finalize_pan_verification(
    db: Session,
    *,
    record_id: uuid.UUID,
    data: dict[str, Any],
    config: Settings = settings,
) -> PanVerification:
    record = db.get(PanVerification, record_id)
    status, provider_status = _pan_status(data)
    registered_name = _text(data.get("registered_name") or data.get("name_pan_card"), 200)
    record.verification_status = status
    record.provider_status = provider_status
    record.registered_name = registered_name
    record.category = _text(data.get("type"), 40)
    record.aadhaar_linked = _aadhaar_linked(data.get("aadhaar_seeding_status"))
    record.reference_id = _int(data.get("reference_id"))
    record.provider_name_match_score = _text(data.get("name_match_score"), 10)
    record.provider_name_match_result = _text(data.get("name_match_result"), 40)
    record.provider_response = _pick(data, _PAN_RESPONSE_KEYS)
    if status == "FAILED":
        record.error_code = "unknown_provider_status"
    name = match_names(
        record.customer_name,
        registered_name if status == "VERIFIED" else None,
        threshold=config.PAN_NAME_MATCH_THRESHOLD,
    )
    record.name_match_score = name.match_score
    record.name_match_result = name.match_result
    if status == "VERIFIED":
        record.verified_at = utc_now()
    _commit(db)
    return record


def fail_verification(
    db: Session,
    *,
    model,
    record_id: uuid.UUID,
    status: str,
    error: CashfreeAPIError,
    message_key: str,
) -> None:
    """Record a provider error. Never raises, so the caller's error wins."""

    try:
        record = db.get(model, record_id)
        record.verification_status = status
        record.error_code = error.code[:64]
        record.error_message = message_key[:255]
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Could not record a failed verification")


# --------------------------------------------------------------------------
# PAN: DigiLocker
# --------------------------------------------------------------------------


def prepare_digilocker_session(
    db: Session,
    *,
    user_id: uuid.UUID,
    customer_name: str | None,
    consent_at: datetime,
    environment: str,
) -> Prepared:
    record = PanVerification(
        user_id=user_id,
        verification_id=new_verification_id("dgl"),
        verification_method="DIGILOCKER",
        verification_status="PENDING",
        customer_name=customer_name,
        environment=environment,
        consent_given=True,
        consent_timestamp=consent_at,
    )
    try:
        db.add(record)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.exception("DigiLocker session could not be recorded")
        raise KycError(503, "verification.storage_unavailable") from None
    return Prepared(record.id, record.verification_id, False)


def digilocker_create_payload(verification_id: str, config: Settings = settings) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "verification_id": verification_id,
        "document_requested": ["PAN"],
        "purpose": DIGILOCKER_PURPOSE,
        "company_name": DIGILOCKER_COMPANY,
    }
    if config.CASHFREE_DIGILOCKER_REDIRECT_URL.strip():
        payload["redirect_url"] = config.CASHFREE_DIGILOCKER_REDIRECT_URL.strip()
    return payload


def finalize_digilocker_session(db: Session, *, record_id: uuid.UUID, data: dict[str, Any]) -> PanVerification:
    record = db.get(PanVerification, record_id)
    url = _text(data.get("url"), 2000)
    provider_status = _text(data.get("status"), 40)
    record.reference_id = _int(data.get("reference_id"))
    record.provider_status = provider_status
    record.provider_response = _pick(data, ("reference_id", "status", "document_requested", "user_flow"))
    if not url or not url.startswith("https://") or provider_status != "PENDING":
        record.verification_status = "FAILED"
        record.error_code = "malformed_response"
        _commit(db)
        raise KycError(502, "verification.provider_failed")
    record.authorization_url = url
    _commit(db)
    return record


def get_owned_pan_verification(
    db: Session, *, user_id: uuid.UUID, verification_id: str, method: str | None = None
) -> PanVerification:
    query = select(PanVerification).where(
        PanVerification.verification_id == verification_id,
        PanVerification.user_id == user_id,
    )
    if method is not None:
        query = query.where(PanVerification.verification_method == method)
    record = db.scalar(query)
    if record is None:
        # Same answer for "missing" and "someone else's": no enumeration.
        raise KycError(404, "verification.not_found")
    return record


_DIGILOCKER_STATUS = {
    "PENDING": "PENDING",
    "AUTHENTICATED": "PENDING",  # consent given; the document is fetched next
    "EXPIRED": "EXPIRED",
    "CONSENT_DENIED": "CANCELLED",
}


def apply_digilocker_status(db: Session, *, record_id: uuid.UUID, data: dict[str, Any]) -> PanVerification:
    record = db.get(PanVerification, record_id)
    provider_status = _text(data.get("status"), 40)
    record.provider_status = provider_status
    # Unknown provider statuses keep the session pending; never a success.
    record.verification_status = _DIGILOCKER_STATUS.get(provider_status, "PENDING")
    if record.verification_status == "CANCELLED":
        record.error_code = "consent_denied"
    elif record.verification_status == "EXPIRED":
        record.error_code = "session_expired"
    consent = data.get("document_consent")
    record.provider_response = {
        "status": provider_status,
        "pan_consented": isinstance(consent, list) and "PAN" in consent,
        "document_consent_validity": _text(data.get("document_consent_validity"), 40),
    }
    _commit(db)
    return record


def apply_digilocker_document(
    db: Session,
    *,
    record_id: uuid.UUID,
    http_status: int,
    data: dict[str, Any],
    config: Settings = settings,
) -> PanVerification:
    record = db.get(PanVerification, record_id)
    if http_status == 202:
        record.provider_status = "VALIDATION_PENDING"
        _commit(db)
        return record

    provider_status = _text(data.get("status"), 40)
    pan = _text(data.get("pan"), 10)
    record.provider_status = provider_status
    record.reference_id = _int(data.get("reference_id")) or record.reference_id
    # Keep no document links, date of birth or gender. The PDF itself is
    # downloaded by the caller and stored encrypted (store_pan_document).
    record.provider_response = {"status": provider_status, "type": _text(data.get("type"), 40)}
    if provider_status != "SUCCESS" or not pan:
        record.verification_status = "FAILED"
        record.error_code = "unknown_provider_status"
        _commit(db)
        return record

    crypto = get_crypto(config)
    pan = pan.upper()
    pan_hash = crypto.lookup_hash(pan, context=PAN_CONTEXT)
    record.pan_encrypted = crypto.encrypt(pan, context=PAN_CONTEXT)
    record.pan_hash = pan_hash
    record.masked_pan = mask_pan(pan)
    record.category = _text(data.get("type"), 40)
    record.registered_name = _text(data.get("name_pan_card"), 200)
    if _pan_linked_to_other_user(db, record.user_id, pan_hash):
        record.verification_status = "INVALID"
        record.error_code = "pan_already_linked"
        _commit(db)
        raise KycError(409, "verification.pan_already_linked")
    name = match_names(record.customer_name, record.registered_name, threshold=config.PAN_NAME_MATCH_THRESHOLD)
    record.name_match_score = name.match_score
    record.name_match_result = name.match_result
    record.verification_status = "VERIFIED"
    record.verified_at = utc_now()
    _commit(db)
    return record


def store_pan_document(
    db: Session,
    *,
    record_id: uuid.UUID,
    content: bytes,
    config: Settings = settings,
) -> PanDocument | None:
    """Keep the DigiLocker PAN PDF of a VERIFIED record, encrypted. Idempotent."""

    record = db.get(PanVerification, record_id)
    if record is None or record.verification_status != "VERIFIED":
        return None
    existing = db.scalar(select(PanDocument).where(PanDocument.pan_verification_id == record.id))
    if existing is not None:
        return existing
    context = f"{PAN_DOCUMENT_CONTEXT}:{record.id}"
    document = PanDocument(
        user_id=record.user_id,
        pan_verification_id=record.id,
        content_type="application/pdf",
        content_encrypted=get_crypto(config).encrypt_bytes(content, context=context),
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    db.add(document)
    _commit(db)
    return document


@dataclass(frozen=True)
class PanDocumentFile:
    pan_verification_id: uuid.UUID
    verification_id: str
    masked_pan: str | None
    content: bytes
    created_at: datetime


def admin_kyc_summary(db: Session, *, user_id: uuid.UUID, config: Settings = settings) -> dict[str, Any]:
    """kyc_summary for an admin: adds the names the providers returned and whether a PAN PDF is stored."""

    summary = kyc_summary(db, user_id=user_id, config=config)
    if summary["pan"] is not None:
        pan = _latest(db, PanVerification, user_id, "VERIFIED")
        summary["pan"]["registered_name"] = pan.registered_name
    if summary["upi"] is not None:
        upi = _latest(db, UpiVerification, user_id, "VALID")
        summary["upi"]["name_at_bank"] = upi.name_at_bank
    if summary["bank"] is not None:
        from app.services import bank_verification_service as bank_rpd

        bank = bank_rpd.latest_success(db, user_id) or bank_rpd.latest_any(db, user_id)
        summary["bank"]["name_at_bank"] = bank.name_at_bank
    summary["has_pan_document"] = (
        db.scalar(select(PanDocument.id).where(PanDocument.user_id == user_id).limit(1)) is not None
    )
    return summary


def get_latest_pan_document(db: Session, *, user_id: uuid.UUID, config: Settings = settings) -> PanDocumentFile | None:
    """The user's most recent stored PAN PDF, decrypted, for an authorized admin."""

    row = db.execute(
        select(PanDocument, PanVerification)
        .join(PanVerification, PanVerification.id == PanDocument.pan_verification_id)
        .where(PanDocument.user_id == user_id)
        .order_by(PanDocument.created_at.desc())
        .limit(1)
    ).first()
    if row is None:
        return None
    document, record = row
    content = get_crypto(config).decrypt_bytes(
        document.content_encrypted, context=f"{PAN_DOCUMENT_CONTEXT}:{record.id}"
    )
    return PanDocumentFile(
        pan_verification_id=record.id,
        verification_id=record.verification_id,
        masked_pan=record.masked_pan,
        content=content,
        created_at=document.created_at,
    )


def delete_pan_documents_for_user(db: Session, user_id: uuid.UUID) -> int:
    """Remove a user's PAN PDFs. The caller owns the transaction."""

    result = db.execute(delete(PanDocument).where(PanDocument.user_id == user_id))
    return result.rowcount or 0


_DIGILOCKER_DOCUMENT_ERRORS = {
    "consent_not_granted": ("CANCELLED", KycError(409, "verification.consent_denied")),
    "url_expired": ("EXPIRED", KycError(410, "verification.session_expired")),
    "session_expired": ("EXPIRED", KycError(410, "verification.session_expired")),
    "user_detail_mismatch": ("FAILED", KycError(422, "verification.rejected")),
}


def ends_digilocker_session(error: CashfreeAPIError) -> bool:
    """Only the customer's own outcome closes a session, not outages or our config."""

    return error.http_status == 400 and error.code in _DIGILOCKER_DOCUMENT_ERRORS


def map_digilocker_document_error(error: CashfreeAPIError) -> tuple[str, KycError]:
    if error.http_status == 400 and error.code in _DIGILOCKER_DOCUMENT_ERRORS:
        return _DIGILOCKER_DOCUMENT_ERRORS[error.code]
    return map_provider_error(error, "digilocker")


# --------------------------------------------------------------------------
# UPI penny drop
# --------------------------------------------------------------------------


def prepare_upi_verification(
    db: Session,
    *,
    user_id: uuid.UUID,
    vpa: str,
    customer_name: str,
    consent_at: datetime,
    environment: str,
    config: Settings = settings,
) -> Prepared:
    get_crypto(config)  # fail before paying if stored data cannot be protected
    try:
        _expire_stale_pending(db, UpiVerification, config, user_id=user_id)
        cutoff = _reuse_cutoff(config)
        if cutoff is not None:
            reusable = db.scalar(
                select(UpiVerification)
                .where(
                    UpiVerification.user_id == user_id,
                    UpiVerification.vpa == vpa,
                    UpiVerification.verification_status == "VALID",
                    UpiVerification.verified_at >= cutoff,
                    func.lower(UpiVerification.customer_name) == customer_name.lower(),
                )
                .order_by(UpiVerification.verified_at.desc())
                .limit(1)
            )
            if reusable is not None:
                db.commit()
                return Prepared(reusable.id, reusable.verification_id, True)

        record = UpiVerification(
            user_id=user_id,
            verification_id=new_verification_id("upi"),
            merchant_user_id=str(user_id),
            vpa=vpa,
            customer_name=customer_name,
            verification_status="PENDING",
            environment=environment,
            consent_given=True,
            consent_timestamp=consent_at,
            consent_purpose=config.CASHFREE_UPI_CONSENT_PURPOSE,
        )
        db.add(record)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise KycError(409, "verification.in_progress") from None
    except SQLAlchemyError:
        db.rollback()
        logger.exception("UPI verification could not be recorded for %s", mask_vpa(vpa))
        raise KycError(503, "verification.storage_unavailable") from None
    return Prepared(record.id, record.verification_id, False)


def upi_penny_drop_payload(record: UpiVerification) -> dict[str, Any]:
    return {
        "verification_id": record.verification_id,
        "vpa": record.vpa,
        "name": record.customer_name,
        "merchant_user_id": record.merchant_user_id,
        "user_consent": {
            "obtained": True,
            "type": "EXPLICIT",
            "timestamp": consent_timestamp_text(record.consent_timestamp),
            "purpose": record.consent_purpose,
        },
    }


_UPI_STATUSES = {"VALID", "INVALID", "ACCOUNT_BLOCKED"}
_IFSC_KEYS = ("bank", "branch", "city", "state", "category", "upi", "imps", "neft", "rtgs")


def finalize_upi_verification(
    db: Session,
    *,
    record_id: uuid.UUID,
    data: dict[str, Any],
    config: Settings = settings,
) -> UpiVerification:
    record = db.get(UpiVerification, record_id)
    provider_status = _text(data.get("status"), 40)
    status = provider_status if provider_status in _UPI_STATUSES else "FAILED"
    ifsc_details = data.get("ifsc_details") if isinstance(data.get("ifsc_details"), dict) else {}
    name_at_bank = _text(data.get("name_at_bank"), 200)
    account = _text(data.get("bank_account"), 40)

    record.verification_status = status
    record.provider_status = provider_status
    record.name_at_bank = name_at_bank
    record.ifsc = _text(data.get("ifsc"), 11)
    record.bank_name = _text(ifsc_details.get("bank"), 120)
    record.bank_branch = _text(ifsc_details.get("branch"), 120)
    record.bank_city = _text(ifsc_details.get("city"), 80)
    record.bank_state = _text(ifsc_details.get("state"), 80)
    record.utr = _text(data.get("utr"), 40)
    record.reference_id = _int(data.get("reference_id"))
    record.provider_name_match_score = _text(data.get("name_match_score"), 10)
    record.provider_name_match_result = _text(data.get("name_match_result"), 40)
    if account:
        record.bank_account_encrypted = get_crypto(config).encrypt(account, context=BANK_ACCOUNT_CONTEXT)
        record.masked_bank_account = mask_account(account)
    record.provider_response = {
        **_pick(data, ("reference_id", "status", "name_match_score", "name_match_result", "ifsc")),
        "ifsc_details": _pick(ifsc_details, _IFSC_KEYS),
    }
    if status == "FAILED":
        record.error_code = "unknown_provider_status"
    name = match_names(
        record.customer_name,
        name_at_bank if status == "VALID" else None,
        threshold=config.UPI_NAME_MATCH_THRESHOLD,
    )
    record.name_match_score = name.match_score
    record.name_match_result = name.match_result
    if status == "VALID":
        record.verified_at = utc_now()
    _commit(db)
    return record


def get_owned_upi_verification(db: Session, *, user_id: uuid.UUID, verification_id: str) -> UpiVerification:
    record = db.scalar(
        select(UpiVerification).where(
            UpiVerification.verification_id == verification_id,
            UpiVerification.user_id == user_id,
        )
    )
    if record is None:
        raise KycError(404, "verification.not_found")
    return record


def upi_history(
    db: Session,
    *,
    user_id: uuid.UUID,
    page: int,
    page_size: int,
    status: str | None,
    from_date: date | None,
    to_date: date | None,
) -> tuple[list[UpiVerification], int]:
    filters = [UpiVerification.user_id == user_id]
    if status:
        filters.append(UpiVerification.verification_status == status)
    if from_date:
        filters.append(UpiVerification.created_at >= datetime.combine(from_date, time.min, timezone.utc))
    if to_date:
        filters.append(
            UpiVerification.created_at < datetime.combine(to_date + timedelta(days=1), time.min, timezone.utc)
        )
    total = db.scalar(select(func.count()).select_from(UpiVerification).where(*filters)) or 0
    items = db.scalars(
        select(UpiVerification)
        .where(*filters)
        .order_by(UpiVerification.created_at.desc(), UpiVerification.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(items), total


def total_pages(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total else 0


# --------------------------------------------------------------------------
# Unified status
# --------------------------------------------------------------------------

GOOD_NAME_MATCH = {EXACT_MATCH, MATCH}


def _latest(db: Session, model, user_id: uuid.UUID, success_status: str):
    success = db.scalar(
        select(model)
        .where(model.user_id == user_id, model.verification_status == success_status)
        .order_by(model.verified_at.desc())
        .limit(1)
    )
    if success is not None:
        return success
    return db.scalar(select(model).where(model.user_id == user_id).order_by(model.created_at.desc()).limit(1))


def kyc_summary(db: Session, *, user_id: uuid.UUID, config: Settings = settings) -> dict[str, Any]:
    """Business rules, in order:

    VERIFIED            PAN VERIFIED with a MATCH/EXACT_MATCH internal name match, and a
                        payout account whose bank name matches the PAN name. The payout
                        account is a bank account verified by Reverse Penny Drop (SUCCESS
                        with a UPI ID), or else a UPI ID verified by penny drop (VALID, its
                        own name match MATCH/EXACT_MATCH).
    PARTIALLY_VERIFIED  at least one of PAN VERIFIED / UPI VALID / bank SUCCESS.
    PENDING             a latest attempt is still PENDING (bank: CREATED).
    NOT_VERIFIED        attempts exist but none succeeded.
    NOT_STARTED         no attempts.

    This is the app's own status, not a regulatory KYC determination.
    """

    from app.services import bank_verification_service as bank_rpd

    pan = _latest(db, PanVerification, user_id, "VERIFIED")
    upi = _latest(db, UpiVerification, user_id, "VALID")
    bank = bank_rpd.latest_success(db, user_id) or bank_rpd.latest_any(db, user_id)
    pan_ok = pan is not None and pan.verification_status == "VERIFIED"
    upi_ok = upi is not None and upi.verification_status == "VALID"
    bank_ok = bank is not None and bank.status == "SUCCESS" and bool(bank.upi) and bool(bank.name_at_bank)

    def cross_with(name_at_bank):
        if not pan_ok:
            return UNAVAILABLE
        return match_names(pan.registered_name, name_at_bank, threshold=config.UPI_NAME_MATCH_THRESHOLD).match_result

    pan_good = pan_ok and pan.name_match_result in GOOD_NAME_MATCH
    bank_cross = cross_with(bank.name_at_bank) if bank_ok else UNAVAILABLE
    upi_cross = cross_with(upi.name_at_bank) if upi_ok else UNAVAILABLE
    account = None
    if pan_good and bank_ok and bank_cross in GOOD_NAME_MATCH:
        account = {"method": "BANK_ACCOUNT", "vpa": bank.upi, "name_at_bank": bank.name_at_bank,
                   "masked_bank_account": bank.masked_bank_account, "ifsc": bank.ifsc,
                   "upi_verification_id": None, "bank_verification_id": bank.id}
    elif pan_good and upi_ok and upi.name_match_result in GOOD_NAME_MATCH and upi_cross in GOOD_NAME_MATCH:
        account = {"method": "UPI", "vpa": upi.vpa, "name_at_bank": upi.name_at_bank,
                   "masked_bank_account": upi.masked_bank_account, "ifsc": upi.ifsc,
                   "upi_verification_id": upi.id, "bank_verification_id": None}
    cross = bank_cross if bank_ok else upi_cross

    if account is not None:
        overall = "VERIFIED"
    elif pan_ok or upi_ok or bank_ok:
        overall = "PARTIALLY_VERIFIED"
    elif any(r is not None and r.verification_status == "PENDING" for r in (pan, upi)) or (
        bank is not None and bank.status == "CREATED"
    ):
        overall = "PENDING"
    elif pan is not None or upi is not None or bank is not None:
        overall = "NOT_VERIFIED"
    else:
        overall = "NOT_STARTED"

    return {
        "pan": None if pan is None else {
            "status": pan.verification_status,
            "verification_method": pan.verification_method,
            "masked_pan": pan.masked_pan,
            "name_match_result": pan.name_match_result,
            "verified_at": pan.verified_at,
        },
        "upi": None if upi is None else {
            "status": upi.verification_status,
            "vpa": upi.vpa,
            "name_match_result": upi.name_match_result,
            "verified_at": upi.verified_at,
        },
        "bank": None if bank is None else {
            "verification_id": bank.verification_id,
            "status": bank.status,
            "upi": bank.upi,
            "masked_bank_account": bank.masked_bank_account,
            "ifsc": bank.ifsc,
            "verified_at": bank.processed_on if bank.status == "SUCCESS" else None,
        },
        "pan_upi_name_match_result": cross,
        "payout_account": account,
        "kyc_status": overall,
    }
