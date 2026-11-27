"""Host call recovery endpoint."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.localization import get_request_language, translate
from app.core.dependencies import get_current_user
from app.models.user import User
from app.services.call_service import get_incoming_calls
from app.schemas.call import IncomingCallsResponse

router = APIRouter(prefix="/api/v1/hosts/me/calls", tags=["Host Calls"])

@router.get(
    "/incoming", response_model=IncomingCallsResponse,
    summary="Recover Incoming Calls",
    description="Returns up to 100 unexpired ringing calls assigned to the host profile owned by the authenticated active account. Use this after reconnecting to recover calls whose Pub/Sub event may have been missed. Caller email, phone, and wallet information are not included.",
    responses={200:{"description":"Current pending incoming calls."},401:{"description":"Authentication required."},400:{"description":"Host account is inactive."},404:{"description":"Host profile not found."}},
)
async def incoming_calls(current_user: User = Depends(get_current_user), db: Session = Depends(get_db), language: str = Depends(get_request_language)):
    result = await get_incoming_calls(db, current_user)
    return {
        **result,
        "message": translate("call.incoming_retrieved_success", language),
    }
