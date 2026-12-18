"""Admin access to host KYC documents: /api/v1/admin/kyc.

The DigiLocker PAN PDF is identity data. Only kyc_documents.read (super
admins) can download it, every download is written to the admin audit log,
and responses are never cached.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.models.admin_user import AdminUser
from app.services import kyc_verification_service as kyc
from app.services.admin_audit_service import record_admin_write
from app.services.kyc_crypto import KycCryptoConfigurationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/kyc", tags=["Admin KYC"])


def _load_and_audit(db: Session, *, user_id: UUID, admin_id, ip_address: str | None) -> kyc.PanDocumentFile | None:
    document = kyc.get_latest_pan_document(db, user_id=user_id)
    if document is None:
        return None
    record_admin_write(
        db,
        admin_id=admin_id,
        action="kyc.pan_document.download",
        target_type="pan_verification",
        target_id=document.pan_verification_id,
        after={"user_id": str(user_id), "verification_id": document.verification_id},
        ip_address=ip_address,
    )
    db.commit()
    return document


@router.get(
    "/users/{user_id}/pan-document",
    summary="Download Host PAN PDF",
    description=(
        "The DigiLocker-issued PAN PDF from the host's most recent DigiLocker verification, "
        "as application/pdf. Only hosts who verified through DigiLocker have one. Every "
        "download is recorded in the admin audit log. Requires kyc_documents.read."
    ),
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "The PAN PDF."},
        401: {"description": "Admin authentication required."},
        403: {"description": "Missing kyc_documents.read permission."},
        404: {"description": "No stored PAN PDF for this user."},
        503: {"description": "Document storage is unavailable."},
    },
)
async def download_pan_document(
    request: Request,
    user_id: UUID = Path(description="App user ID of the host."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("kyc_documents.read")),
):
    try:
        document = await run_in_threadpool(
            _load_and_audit,
            db,
            user_id=user_id,
            admin_id=admin.id,
            ip_address=request.client.host if request.client else None,
        )
    except (SQLAlchemyError, KycCryptoConfigurationError, ValueError):
        db.rollback()
        logger.exception("Loading the PAN PDF failed")
        raise LocalizedHTTPException(status_code=503, message_key="verification.storage_unavailable") from None
    if document is None:
        raise LocalizedHTTPException(status_code=404, message_key="common.not_found")
    return Response(
        content=document.content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="pan-{document.verification_id}.pdf"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
