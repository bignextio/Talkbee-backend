"""Host payout requests, admin review and Cashfree transfer state.

Database work only (sync Session); the routes make the Cashfree calls.
Rules:
- Only hosts with kyc_status VERIFIED (PAN + a payout account, names matching) can request.
  Payouts go to that account's UPI ID: the one a Reverse Penny Drop was paid from, or a
  UPI ID verified by penny drop.
- Amount: PAYOUT_MIN_AMOUNT_INR..PAYOUT_MAX_AMOUNT_INR and at most the
  available (post-hold) balance. One open payout per host.
- The host row is locked while the balance is checked, so two requests
  cannot spend the same money.
- A transfer is never sent twice: approval moves the payout to PROCESSING
  before the Cashfree call; unknown outcomes are reconciled by status check.
"""

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.host import Host
from app.models.host_payout import OPEN_PAYOUT_STATUSES, HostPayout
from app.models.kyc_verification import PanVerification, UpiVerification
from app.services.admin_audit_service import record_admin_write
from app.services.cashfree_client import CashfreeAPIError, _safe_token
from app.services.host_earnings_service import earnings_balance
from app.services.kyc_validation import mask_vpa
from app.services.kyc_verification_service import kyc_summary
from app.services.pricing_service import paise_to_rupees

logger = logging.getLogger(__name__)

TERMINAL = {"FAILED", "REJECTED", "CANCELLED", "REVERSED"}
# A transfer Cashfree has no record of this long after we sent it was never created.
NOT_FOUND_GRACE = timedelta(minutes=15)


class PayoutError(Exception):
    def __init__(self, status_code: int, message_key: str, **params: Any):
        super().__init__(message_key)
        self.status_code = status_code
        self.message_key = message_key
        self.params = params


@dataclass(frozen=True)
class TransferRequest:
    payout_id: uuid.UUID
    transfer_id: str
    amount_paise: int
    vpa: str
    beneficiary_name: str


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_transfer_id() -> str:
    # Cashfree: at most 40 characters, letters, digits and underscore.
    return f"hp{uuid.uuid4().hex}"


def beneficiary_name(*candidates: str | None) -> str:
    """Cashfree accepts letters and spaces only, at most 100 characters."""

    for raw in candidates:
        cleaned = " ".join(re.sub(r"[^A-Za-z ]+", " ", raw or "").split())[:100].strip()
        if cleaned:
            return cleaned
    return "EmoTalker Host"


def map_transfer_status(status: str | None, status_code: str | None) -> str:
    """Cashfree status -> our status. Only SUCCESS/COMPLETED counts as paid."""

    status = (status or "").upper()
    code = (status_code or "").upper()
    if status == "SUCCESS":
        return "PAID" if code == "COMPLETED" else "PROCESSING"
    if status in {"FAILED", "REJECTED", "MANUALLY_REJECTED"}:
        return "FAILED"
    if status == "REVERSED":
        return "REVERSED"
    return "PROCESSING"


# ---------------------------------------------------------------------------
# Host side
# ---------------------------------------------------------------------------

def _host_for_user(db: Session, user_id: uuid.UUID, *, lock: bool = False) -> Host:
    query = select(Host).where(Host.user_id == user_id)
    if lock:
        query = query.with_for_update()
    host = db.scalar(query)
    if host is None:
        raise PayoutError(403, "payout.host_only")
    return host


def _open_payout(db: Session, host_id: uuid.UUID) -> HostPayout | None:
    return db.scalar(
        select(HostPayout).where(HostPayout.host_id == host_id, HostPayout.status.in_(OPEN_PAYOUT_STATUSES))
    )


def payout_overview(
    db: Session, *, user_id: uuid.UUID, now: datetime | None = None, config: Settings = settings
) -> dict[str, Any]:
    """Balance, limits, destination and whether the host can request now."""

    host = _host_for_user(db, user_id)
    balance = earnings_balance(db, host.id, now=now)
    summary = kyc_summary(db, user_id=user_id, config=config)
    kyc_status = summary["kyc_status"]
    account = summary["payout_account"] if kyc_status == "VERIFIED" else None
    open_payout = _open_payout(db, host.id)
    minimum = config.PAYOUT_MIN_AMOUNT_INR * 100
    maximum = config.PAYOUT_MAX_AMOUNT_INR * 100

    if not config.PAYOUTS_ENABLED:
        blocked = "PAYOUTS_DISABLED"
    elif kyc_status != "VERIFIED" or account is None:
        blocked = "KYC_REQUIRED"
    elif open_payout is not None:
        blocked = "PAYOUT_IN_PROGRESS"
    elif balance["available_paise"] < minimum:
        blocked = "BELOW_MINIMUM"
    else:
        blocked = None

    return {
        "currency": "INR",
        "available_paise": balance["available_paise"],
        "available_inr": paise_to_rupees(balance["available_paise"]),
        "on_hold_paise": balance["on_hold_paise"],
        "on_hold_inr": paise_to_rupees(balance["on_hold_paise"]),
        "in_payout_paise": balance["in_payout_paise"],
        "in_payout_inr": paise_to_rupees(balance["in_payout_paise"]),
        "withdrawn_paise": balance["withdrawn_paise"],
        "withdrawn_inr": paise_to_rupees(balance["withdrawn_paise"]),
        "minimum_paise": minimum,
        "minimum_inr": paise_to_rupees(minimum),
        "maximum_paise": maximum,
        "maximum_inr": paise_to_rupees(maximum),
        "earnings_hold_days": config.HOST_EARNINGS_HOLD_DAYS,
        "kyc_status": kyc_status,
        "destination_vpa": mask_vpa(account["vpa"]) if account is not None else None,
        "can_request": blocked is None,
        "blocked_reason": blocked,
        "open_payout": None if open_payout is None else payout_view(open_payout),
    }


def request_payout(
    db: Session,
    *,
    user_id: uuid.UUID,
    amount_paise: int | None,
    config: Settings = settings,
) -> HostPayout:
    host = _host_for_user(db, user_id, lock=True)
    summary = kyc_summary(db, user_id=user_id, config=config)
    account = summary["payout_account"]
    if summary["kyc_status"] != "VERIFIED" or account is None:
        raise PayoutError(409, "payout.kyc_required")
    upi = db.get(UpiVerification, account["upi_verification_id"]) if account["upi_verification_id"] else None
    if _open_payout(db, host.id) is not None:
        raise PayoutError(409, "payout.already_open")

    minimum = config.PAYOUT_MIN_AMOUNT_INR * 100
    maximum = config.PAYOUT_MAX_AMOUNT_INR * 100
    available = earnings_balance(db, host.id)["available_paise"]
    amount = amount_paise if amount_paise is not None else min(available, maximum)
    if amount > available:
        raise PayoutError(422, "payout.insufficient_balance", available=str(paise_to_rupees(available)))
    if amount < minimum:
        raise PayoutError(422, "payout.below_minimum", minimum=str(config.PAYOUT_MIN_AMOUNT_INR))
    if amount > maximum:
        raise PayoutError(422, "payout.above_maximum", maximum=str(config.PAYOUT_MAX_AMOUNT_INR))

    pan = db.scalar(
        select(PanVerification)
        .where(PanVerification.user_id == user_id, PanVerification.verification_status == "VERIFIED")
        .order_by(PanVerification.verified_at.desc())
        .limit(1)
    )
    payout = HostPayout(
        host_id=host.id,
        user_id=user_id,
        transfer_id=new_transfer_id(),
        amount_paise=amount,
        currency="INR",
        status="PENDING_APPROVAL",
        upi_verification_id=account["upi_verification_id"],
        bank_verification_id=account["bank_verification_id"],
        vpa=account["vpa"],
        beneficiary_name=beneficiary_name(account["name_at_bank"], pan.registered_name if pan else None,
                                          upi.customer_name if upi else None),
        environment=config.CASHFREE_PAYOUT_ENV,
    )
    db.add(payout)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise PayoutError(409, "payout.already_open") from None
    db.refresh(payout)
    logger.warning(
        "Host payout requested payout=%s host=%s amount_paise=%s", payout.id, host.id, payout.amount_paise
    )
    return payout


def cancel_payout(db: Session, *, user_id: uuid.UUID, payout_id: uuid.UUID) -> HostPayout:
    payout = db.scalar(
        select(HostPayout).where(HostPayout.id == payout_id, HostPayout.user_id == user_id).with_for_update()
    )
    if payout is None:
        raise PayoutError(404, "payout.not_found")
    if payout.status != "PENDING_APPROVAL":
        raise PayoutError(409, "payout.cannot_cancel")
    payout.status = "CANCELLED"
    payout.completed_at = utc_now()
    db.commit()
    db.refresh(payout)
    return payout


def get_host_payout(db: Session, *, user_id: uuid.UUID, payout_id: uuid.UUID) -> HostPayout:
    payout = db.scalar(select(HostPayout).where(HostPayout.id == payout_id, HostPayout.user_id == user_id))
    if payout is None:
        raise PayoutError(404, "payout.not_found")
    return payout


def list_payouts(
    db: Session,
    *,
    page: int,
    page_size: int,
    user_id: uuid.UUID | None = None,
    host_id: uuid.UUID | None = None,
    status: str | None = None,
) -> tuple[list[HostPayout], int]:
    filters = []
    if user_id is not None:
        filters.append(HostPayout.user_id == user_id)
    if host_id is not None:
        filters.append(HostPayout.host_id == host_id)
    if status is not None:
        filters.append(HostPayout.status == status)
    total = db.scalar(select(func.count(HostPayout.id)).where(*filters)) or 0
    rows = db.scalars(
        select(HostPayout)
        .where(*filters)
        .order_by(HostPayout.created_at.desc(), HostPayout.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(rows), int(total)


def payout_view(payout: HostPayout, *, admin: bool = False) -> dict[str, Any]:
    view = {
        "id": payout.id,
        "status": payout.status,
        "amount_paise": payout.amount_paise,
        "amount_inr": paise_to_rupees(payout.amount_paise),
        "currency": payout.currency,
        "destination_vpa": mask_vpa(payout.vpa),
        "utr": payout.utr,
        "failure_reason": payout.failure_reason,
        "rejection_reason": payout.rejection_reason,
        "created_at": payout.created_at,
        "reviewed_at": payout.reviewed_at,
        "processing_started_at": payout.processing_started_at,
        "completed_at": payout.completed_at,
        "updated_at": payout.updated_at,
    }
    if admin:
        view.update(
            host_id=payout.host_id,
            user_id=payout.user_id,
            transfer_id=payout.transfer_id,
            cf_transfer_id=payout.cf_transfer_id,
            provider_status=payout.provider_status,
            provider_status_code=payout.provider_status_code,
            environment=payout.environment,
            vpa=payout.vpa,
            beneficiary_name=payout.beneficiary_name,
            reviewed_by_admin_id=payout.reviewed_by_admin_id,
            last_checked_at=payout.last_checked_at,
        )
    return view


# ---------------------------------------------------------------------------
# Admin side
# ---------------------------------------------------------------------------

def get_payout(db: Session, payout_id: uuid.UUID, *, lock: bool = False) -> HostPayout:
    query = select(HostPayout).where(HostPayout.id == payout_id)
    if lock:
        query = query.with_for_update()
    payout = db.scalar(query)
    if payout is None:
        raise PayoutError(404, "payout.not_found")
    return payout


def approve_payout(
    db: Session,
    *,
    payout_id: uuid.UUID,
    admin_id: uuid.UUID,
    ip_address: str | None,
    config: Settings = settings,
) -> TransferRequest:
    """Mark PROCESSING and commit before any money moves."""

    payout = get_payout(db, payout_id, lock=True)
    if payout.status != "PENDING_APPROVAL":
        raise PayoutError(409, "payout.invalid_state")
    if kyc_summary(db, user_id=payout.user_id, config=config)["kyc_status"] != "VERIFIED":
        raise PayoutError(409, "payout.kyc_required")
    now = utc_now()
    payout.status = "PROCESSING"
    payout.reviewed_by_admin_id = admin_id
    payout.reviewed_at = now
    payout.processing_started_at = now
    payout.environment = config.CASHFREE_PAYOUT_ENV
    record_admin_write(
        db,
        admin_id=admin_id,
        action="payout.approve",
        target_type="host_payout",
        target_id=payout.id,
        before={"status": "PENDING_APPROVAL"},
        after={"status": "PROCESSING", "amount_paise": payout.amount_paise},
        ip_address=ip_address,
    )
    db.commit()
    return TransferRequest(
        payout_id=payout.id,
        transfer_id=payout.transfer_id,
        amount_paise=payout.amount_paise,
        vpa=payout.vpa,
        beneficiary_name=payout.beneficiary_name,
    )


def reject_payout(
    db: Session,
    *,
    payout_id: uuid.UUID,
    admin_id: uuid.UUID,
    reason: str,
    ip_address: str | None,
) -> HostPayout:
    payout = get_payout(db, payout_id, lock=True)
    if payout.status != "PENDING_APPROVAL":
        raise PayoutError(409, "payout.invalid_state")
    now = utc_now()
    payout.status = "REJECTED"
    payout.rejection_reason = reason
    payout.reviewed_by_admin_id = admin_id
    payout.reviewed_at = now
    payout.completed_at = now
    record_admin_write(
        db,
        admin_id=admin_id,
        action="payout.reject",
        target_type="host_payout",
        target_id=payout.id,
        before={"status": "PENDING_APPROVAL"},
        after={"status": "REJECTED"},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(payout)
    return payout


# ---------------------------------------------------------------------------
# Cashfree results (API responses, status checks and webhooks)
# ---------------------------------------------------------------------------

def apply_transfer_data(
    db: Session,
    *,
    data: dict[str, Any],
    payout_id: uuid.UUID | None = None,
    transfer_id: str | None = None,
) -> HostPayout | None:
    """Apply a Cashfree transfer object. Never moves a payout backwards."""

    query = select(HostPayout).with_for_update()
    if payout_id is not None:
        query = query.where(HostPayout.id == payout_id)
    elif transfer_id:
        query = query.where(HostPayout.transfer_id == transfer_id)
    else:
        return None
    payout = db.scalar(query)
    if payout is None:
        db.rollback()
        return None

    provider_status = _safe_token(data.get("status"), "UNKNOWN").upper()
    status_code = _safe_token(data.get("status_code"), "")
    target = map_transfer_status(provider_status, status_code)
    now = utc_now()
    payout.last_checked_at = now

    allowed = (
        payout.status == "PROCESSING"
        or (payout.status == "PAID" and target == "REVERSED")
    )
    if allowed:
        payout.provider_status = provider_status
        payout.provider_status_code = status_code or None
        cf_transfer_id = _safe_token(str(data.get("cf_transfer_id") or ""), "")
        if cf_transfer_id:
            payout.cf_transfer_id = cf_transfer_id
        utr = _safe_token(data.get("transfer_utr"), "")
        if utr:
            payout.utr = utr
        if target != payout.status:
            logger.warning(
                "Host payout %s %s -> %s (cashfree %s/%s)",
                payout.id, payout.status, target, provider_status, status_code or "-",
            )
            payout.status = target
            if target in {"PAID", "FAILED", "REVERSED"}:
                payout.completed_at = now
            if target in {"FAILED", "REVERSED"}:
                payout.failure_reason = (status_code or provider_status)[:100]
    db.commit()
    db.refresh(payout)
    return payout


def mark_transfer_failed(db: Session, *, payout_id: uuid.UUID, reason: str) -> HostPayout:
    """Cashfree refused the transfer request outright (4xx): no money moved."""

    payout = get_payout(db, payout_id, lock=True)
    if payout.status == "PROCESSING":
        payout.status = "FAILED"
        payout.failure_reason = reason[:100]
        payout.completed_at = utc_now()
        payout.last_checked_at = payout.completed_at
    db.commit()
    db.refresh(payout)
    return payout


def mark_checked(db: Session, *, payout_id: uuid.UUID, provider_status: str | None = None) -> HostPayout:
    payout = get_payout(db, payout_id, lock=True)
    payout.last_checked_at = utc_now()
    if provider_status and payout.status == "PROCESSING":
        payout.provider_status = provider_status
    db.commit()
    db.refresh(payout)
    return payout


def handle_status_error(db: Session, *, payout_id: uuid.UUID, error: CashfreeAPIError) -> HostPayout:
    """A status check failed. 404 long after sending means it was never created."""

    payout = get_payout(db, payout_id, lock=True)
    payout.last_checked_at = utc_now()
    started = payout.processing_started_at or payout.created_at
    if (
        payout.status == "PROCESSING"
        and error.http_status == 404
        and started is not None
        and utc_now() - started > NOT_FOUND_GRACE
    ):
        payout.status = "FAILED"
        payout.failure_reason = "transfer_not_found"
        payout.completed_at = payout.last_checked_at
        logger.warning("Host payout %s failed: Cashfree has no such transfer", payout.id)
    db.commit()
    db.refresh(payout)
    return payout


def is_definite_rejection(error: CashfreeAPIError) -> bool:
    """4xx means Cashfree did not create the transfer. Timeouts and 5xx are unknown."""

    return error.http_status is not None and 400 <= error.http_status < 500 and error.http_status != 429


def needs_status_check(payout: HostPayout, *, min_interval: timedelta = timedelta(seconds=60)) -> bool:
    if payout.status != "PROCESSING" or payout.processing_started_at is None:
        return False
    return payout.last_checked_at is None or utc_now() - payout.last_checked_at >= min_interval
