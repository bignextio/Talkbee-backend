"""Admin view of host bank account verifications: /api/v1/admin/bank-verifications.

Bank details are masked, as for hosts. Requires bank_verifications.read
(super admins and finance). Opening one verification is written to the admin
audit log, like the KYC summary.
"""

import logging
from math import ceil
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.schemas.bank_verification import (
    AdminBankVerificationListResponse,
    AdminBankVerificationResponse,
    RpdStatus,
)
from app.services import bank_verification_service as bank
from app.services.admin_audit_service import record_admin_write
from app.services.kyc_verification_service import KycError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/bank-verifications", tags=["Admin Bank Verification"])

_RESPONSES = {
    401: {"description": "Admin authentication required."},
    403: {"description": "Missing bank_verifications.read permission."},
    503: {"description": "Verification storage is unavailable."},
}


async def _db(func, *args, **kwargs):
    try:
        return await run_in_threadpool(func, *args, **kwargs)
    except KycError as exc:
        raise LocalizedHTTPException(status_code=exc.status_code, message_key=exc.message_key) from None
    except SQLAlchemyError:
        logger.exception("Admin bank verification storage failed")
        raise LocalizedHTTPException(status_code=503, message_key="verification.storage_unavailable") from None


@router.get(
    "",
    response_model=AdminBankVerificationListResponse,
    summary="List Bank Verifications",
    description="Newest first, optionally for one user or one status. Requires bank_verifications.read.",
    responses=_RESPONSES,
)
async def list_bank_verifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user_id: UUID | None = Query(None, description="Only this app user's verifications."),
    status: RpdStatus | None = Query(None, description="CREATED, SUCCESS, FAILURE or EXPIRED."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("bank_verifications.read")),
):
    rows, total = await _db(bank.admin_list, db, page=page, page_size=page_size, user_id=user_id, status=status)
    return {"success": True, "data": {
        "items": [bank.admin_data(record, user) for record, user in rows],
        "pagination": {"page": page, "page_size": page_size, "total": total,
                       "total_pages": ceil(total / page_size) if total else 0},
    }}


def _get_and_audit(db: Session, *, verification_id: str, admin_id, ip_address: str | None):
    record, user = bank.admin_get(db, verification_id)
    record_admin_write(
        db, admin_id=admin_id, action="bank_verification.read", target_type="user", target_id=user.id,
        after={"verification_id": record.verification_id, "status": record.status}, ip_address=ip_address,
    )
    db.commit()
    return record, user


@router.get(
    "/{verification_id}",
    response_model=AdminBankVerificationResponse,
    summary="Get Bank Verification",
    description="One verification with its user. Recorded in the admin audit log. Requires bank_verifications.read.",
    responses={**_RESPONSES, 404: {"description": "No such verification."}},
)
async def get_bank_verification(
    request: Request,
    verification_id: str = Path(pattern=r"^[A-Za-z0-9._-]{1,50}$"),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("bank_verifications.read")),
):
    try:
        record, user = await _db(
            _get_and_audit, db, verification_id=verification_id, admin_id=admin.id,
            ip_address=request.client.host if request.client else None,
        )
    except LocalizedHTTPException:
        db.rollback()
        raise
    return {"success": True, "data": bank.admin_data(record, user)}
