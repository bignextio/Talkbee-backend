"""Public account deletion for https://emotalker.com/delete-account.html, plus in-app deletion."""

import re

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.schemas.account_deletion import (
    AccountDeletedResponse,
    DeletionCodeAccepted,
    DeletionCodeRequest,
    DeletionConfirmRequest,
)
from app.services import account_deletion_service as service
from app.services.account_deletion_emails import code_email, deleted_email
from app.services.email_service import send_email

router = APIRouter(prefix="/api/v1", tags=["Account Deletion"])

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


def _ip(request: Request) -> str:
    return service.client_ip(request.client.host if request.client else None, request.headers.get("x-forwarded-for"))


def _rate_limited(exc: service.RateLimited) -> JSONResponse:
    return JSONResponse({"error": "rate_limited", "retry_after": exc.retry_after},
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS, headers={"Retry-After": str(exc.retry_after)})


def _send(to: str, message: tuple[str, str, str]) -> None:
    subject, text, html = message
    send_email(to, subject, text, html, category="account_deletion")


@router.post(
    "/account-deletion/request",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=DeletionCodeAccepted,
    summary="Request an account deletion code",
    description=(
        "Public. Emails a 6-digit code (valid 10 minutes, 5 tries) to the account's Google email address. "
        "Always returns 202 with the same body whether or not the email belongs to an account. "
        "Limits: 3 requests per email and 10 per IP per hour, 60 seconds between resends; over the limit returns 429 with Retry-After."
    ),
    responses={422: {"description": "Not a valid email address."}, 429: {"description": "Too many requests."}},
)
def request_deletion_code(body: DeletionCodeRequest, request: Request, background: BackgroundTasks,
                          db: Session = Depends(get_db)):
    email = service.normalize_email(body.email)
    if not EMAIL_RE.match(email):
        return JSONResponse({"error": "invalid_email"}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
    try:
        result = service.request_code(db, email, ip=_ip(request), user_agent=request.headers.get("user-agent"))
    except service.RateLimited as exc:
        db.rollback()
        return _rate_limited(exc)
    if result.code and result.to:
        background.add_task(_send, result.to, code_email(result.code))
    return {"status": "sent_if_exists", "resend_after": result.resend_after}


@router.post(
    "/account-deletion/confirm",
    response_model=AccountDeletedResponse,
    summary="Confirm account deletion with the emailed code",
    description=(
        "Public. Checks the code and deletes the account: it is deactivated, signed out everywhere, its host profile is "
        "hidden and unused coins are cancelled. Records are kept until the retention period ends. "
        "Wrong or expired codes return 400 with attempts_left."
    ),
    responses={400: {"description": "Wrong or expired code."}, 422: {"description": "Malformed request."},
               429: {"description": "Too many requests."}},
)
def confirm_deletion(body: DeletionConfirmRequest, request: Request, background: BackgroundTasks,
                     db: Session = Depends(get_db)):
    email = service.normalize_email(body.email)
    if not EMAIL_RE.match(email) or not body.otp.isdigit():
        return JSONResponse({"error": "invalid_request"}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)
    try:
        to = service.confirm_code(db, email, body.otp, ip=_ip(request), user_agent=request.headers.get("user-agent"))
    except service.RateLimited as exc:
        db.rollback()
        return _rate_limited(exc)
    except service.InvalidCode as exc:
        return JSONResponse({"error": "invalid_or_expired", "attempts_left": exc.attempts_left},
                            status_code=status.HTTP_400_BAD_REQUEST)
    background.add_task(_send, to, deleted_email())
    return {"success": True, "status": "deleted"}


@router.delete(
    "/account",
    response_model=AccountDeletedResponse,
    summary="Delete my account (in-app)",
    description="Deletes the signed-in account the same way as the website flow. The app should ask the user to confirm first.",
)
def delete_my_account(request: Request, background: BackgroundTasks, current_user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    email = current_user.email
    service.delete_account(db, current_user, source="in_app", ip=_ip(request), user_agent=request.headers.get("user-agent"))
    background.add_task(_send, email, deleted_email())
    return {"success": True, "status": "deleted"}
