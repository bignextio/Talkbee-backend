"""Call initiation and host incoming-call actions."""
from datetime import datetime
import logging
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from app.core.database import get_db
from app.core.localization import get_request_language, translate
from app.core.dependencies import get_current_user, get_livekit_service, get_presence_service
from app.models.user import User
from app.schemas.call import (CallAcceptedResponse, CallStateResponse, CallTokenResponse, CallType, EndCallRequest, EndCallResponse, RejectCallRequest, StartCallRequest, StartCallResponse)
from app.schemas.call_history import ActiveCallsResponse, CallDetailsResponse, CallHistoryResponse, DirectionalHistoryResponse
from app.schemas.host_rating import HostRatingCreate, HostRatingResponse
from app.services.host_rating_service import submit_host_rating
from app.services import call_service
from app.services import call_history_service
from app.services.presence_service import PresenceService
from app.services.livekit_service import LiveKitService

router = APIRouter(prefix="/api/v1/calls", tags=["Calls"])
logger = logging.getLogger(__name__)


@router.post(
    "/{call_id}/rating", response_model=HostRatingResponse, status_code=201,
    summary="Rate a Host After a Call",
    description="Saves one 1–5 star rating and optional review from the authenticated caller after a connected audio/video call has ended. The caller and host come from stored call ownership. Incomplete, failed, missed, rejected, cancelled and previously rated calls are rejected. Requires a Bearer access token.",
    responses={401: {"description": "Authentication required."}, 403: {"description": "Only the initiating caller may submit."},
               404: {"description": "Call not found."}, 409: {"description": "Call is ineligible or already rated."},
               422: {"description": "Invalid UUID, rating, review or extra fields."}, 503: {"description": "Rating storage unavailable."}},
)
def rate_call(
    payload: HostRatingCreate,
    call_id: UUID = Path(description="UUID of the completed call initiated by the authenticated user."),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    try:
        rating = submit_host_rating(db, current_user.id, call_id, payload)
        response = HostRatingResponse(data=rating)
        db.commit()
        return response
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == "uq_host_ratings_call_id":
            raise HTTPException(409, "This call has already been rated") from exc
        logger.warning("Rating submission failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Rating storage is temporarily unavailable") from exc
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Rating submission failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Rating storage is temporarily unavailable") from exc

@router.post("/start", response_model=StartCallResponse, status_code=status.HTTP_201_CREATED, summary="Start Audio or Video Call", responses={400:{"description":"Caller or host is ineligible, media/rate is not configured, or balance is insufficient."},401:{"description":"Authentication required."},404:{"description":"Host profile not found."},409:{"description":"Host is unavailable or caller/host already has an active call."},422:{"description":"Invalid request body."},503:{"description":"Host presence service is unavailable."}}, description="Starts a call for the authenticated caller using the requested host profile and media type. The backend checks account state, Redis host availability, media support, configured per-minute rate, wallet eligibility, and active-call conflicts. It reserves the host and commits the call with a durable incoming-call event. No coins are deducted and no LiveKit token is issued; after the host accepts, each participant requests a token from the token endpoint.")
async def start_call(payload: StartCallRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service), language: str = Depends(get_request_language)):
    result = await call_service.start_call(db, current_user, payload, presence)
    return {
        **result,
        "message": translate("call.initiated_success", language),
    }

@router.post("/{call_id}/accept", response_model=CallAcceptedResponse, summary="Accept Incoming Call", description="Allows the active host account assigned to a ringing call to accept it. The call row is locked and must still be within its ringing deadline. After success, the host reservation is promoted to busy; request a LiveKit token separately to join the stored room.", responses={200:{"description":"Call accepted."},401:{"description":"Authentication required."},403:{"description":"The authenticated host does not own this call."},404:{"description":"Call or host profile not found."},409:{"description":"Call is not ringing or its deadline has passed."}})
async def accept_call(call_id: UUID = Path(description="UUID of the ringing call to accept."), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service), language: str = Depends(get_request_language)):
    result = await call_service.accept_call(db, current_user, call_id, presence)
    return {
        **result,
        "message": translate("call.accepted_success", language),
    }

@router.post("/{call_id}/reject", response_model=CallStateResponse, summary="Reject Incoming Call", description="Allows the assigned active host to reject a ringing call before its deadline. The rejection reason is recorded, the host reservation is released if it still belongs to this call, and no wallet or earnings entries are created.", responses={200:{"description":"Call rejected."},401:{"description":"Authentication required."},403:{"description":"The authenticated host does not own this call."},404:{"description":"Call or host profile not found."},409:{"description":"Call is no longer ringing or has expired."},422:{"description":"Invalid rejection request."}})
async def reject_call(call_id: UUID = Path(description="UUID of the ringing call to reject."), payload: RejectCallRequest = RejectCallRequest(), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service), language: str = Depends(get_request_language)):
    result = await call_service.reject_call(db, current_user, call_id, payload.reason if payload else "host_rejected", presence)
    return {
        **result,
        "message": translate("call.rejected_success", language),
    }

@router.post("/{call_id}/cancel", response_model=CallStateResponse, summary="Cancel Outgoing Call", description="Allows the caller who created a ringing call to cancel it. The backend verifies caller ownership, transitions the call to cancelled, and releases only that call's matching host reservation.", responses={200:{"description":"Call cancelled."},401:{"description":"Authentication required."},403:{"description":"The authenticated user did not create this call."},404:{"description":"Call not found."},409:{"description":"Call is no longer ringing."}})
async def cancel_call(call_id: UUID = Path(description="UUID of the outgoing call to cancel."), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service), language: str = Depends(get_request_language)):
    result = await call_service.cancel_call(db, current_user, call_id, presence)
    return {
        **result,
        "message": translate("call.cancelled_success", language),
    }

@router.post(
    "/{call_id}/end",
    response_model=EndCallResponse,
    summary="End an Accepted Call",
    description="Ends an accepted call for its authenticated caller or assigned host. Duration is calculated from the trusted connected_at timestamp; an accepted call that never connected ends with zero duration. Callers and hosts may use only user_ended. Ringing calls must use the caller cancel or host reject endpoint. Cleanup and call_ended notifications are persisted before external operations and retried by the background workers.",
    responses={200:{"description":"Call ended, or the existing end result returned idempotently."},401:{"description":"Authentication required."},403:{"description":"Authenticated user is not a participant or requested a system-only reason."},404:{"description":"Call not found."},409:{"description":"Call is ringing, initiated, rejected, cancelled, failed, or otherwise not accepted."},422:{"description":"Invalid request body or reason."}},
)
async def end_call(
    call_id: str = Path(description="UUID of the accepted call to end.", json_schema_extra={"format": "uuid"}),
    payload: EndCallRequest = EndCallRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    result = await call_service.end_call(db, call_id, current_user, payload.reason)
    return {
        **result,
        "message": translate("call.ended_success", language),
    }

@router.get(
    "/history",
    response_model=CallHistoryResponse,
    response_model_exclude_none=True,
    summary="Get My Call History",
    description="Lists calls where the authenticated account was the caller or owns the active assigned host profile. Participant fields describe the other person. Caller items include only caller charges; host items include only host earnings. Results are filtered and paginated in SQL, ordered by created_at descending then ID descending. Use status=missed for failed calls whose persisted failure_reason is no_answer.",
    responses={200:{"description":"Filtered call history and pagination metadata."},401:{"description":"Authentication required."},422:{"description":"Invalid pagination, status, call type, or date filters."}},
)
async def get_call_history(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page, from 1 through 100."),
    status_filter: str | None = Query(default=None, alias="status", description="Persisted status (initiated, ringing, accepted, rejected, ended, failed, cancelled) or derived classification missed."),
    call_type: CallType | None = Query(default=None, description="Filter by audio or video."),
    start_date: datetime | None = Query(default=None, description="Inclusive lower bound on call creation time; include a timezone."),
    end_date: datetime | None = Query(default=None, description="Inclusive upper bound on call creation time; include a timezone."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    result = await run_in_threadpool(
        call_history_service.get_call_history,
        db, current_user, page=page, limit=limit, status=status_filter,
        call_type=call_type.value if call_type else None,
        start_date=start_date, end_date=end_date,
    )
    return {
        **result,
        "message": translate("call.history_retrieved_success", language),
    }


@router.get(
    "/history/sent", response_model=DirectionalHistoryResponse, response_model_exclude_none=True,
    summary="Get My Outgoing Call History",
    description="Lists terminal calls initiated by the authenticated user, with host details. Results are paginated and ordered latest first.",
    responses={401: {"description": "Authentication required."}, 422: {"description": "Invalid pagination."}},
)
async def get_sent_call_history(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page, from 1 through 100."),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    return await run_in_threadpool(
        call_history_service.get_directional_call_history,
        db, current_user, direction="sent", page=page, limit=limit,
    )


@router.get(
    "/history/received", response_model=DirectionalHistoryResponse, response_model_exclude_none=True,
    summary="Get Host Incoming Call History",
    description="Lists terminal calls received by the authenticated user's host profile, with caller details. A host profile must exist; inactive profiles retain access to their past call history. Results are paginated and ordered latest first.",
    responses={401: {"description": "Authentication required."}, 404: {"description": "Host profile not found."}, 422: {"description": "Invalid pagination."}},
)
async def get_received_call_history(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Items per page, from 1 through 100."),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    return await run_in_threadpool(
        call_history_service.get_directional_call_history,
        db, current_user, direction="received", page=page, limit=limit,
    )

@router.get(
    "/active",
    response_model=ActiveCallsResponse,
    response_model_exclude_none=True,
    summary="Discover My Active Calls",
    description="Lists initiated, ringing, and accepted calls for the authenticated caller or assigned host, including an inactive host profile. No other user's calls or financial details are returned. Clients must still check the call status before taking action.",
    responses={200: {"description": "Participant-scoped nonterminal calls."}, 401: {"description": "Authentication required."}},
)
async def get_active_calls(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await run_in_threadpool(call_history_service.get_active_calls, db, current_user)


@router.get(
    "/{call_id}",
    response_model=CallDetailsResponse,
    response_model_exclude_none=True,
    summary="Get Call Details",
    description="Returns a call only to its caller or the TalkBee user who owns the assigned host profile. Other accounts receive 404. Participant and financial fields are role-aware; ledger entries include only the authenticated account's debits/refunds or host earnings. Wallet balance, platform revenue, email, and credentials are never returned.",
    responses={200:{"description":"Role-aware call details and the authenticated participant's related ledger entries."},401:{"description":"Authentication required."},404:{"description":"Call does not exist or is not visible to this account."}},
)
async def get_call_details(
    call_id: UUID = Path(description="UUID of a call in which the authenticated user participated."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    result = await run_in_threadpool(call_history_service.get_call_details, db, current_user, call_id)
    return {
        **result,
        "message": translate("call.details_retrieved_success", language),
    }

@router.post(
    "/{call_id}/token",
    tags=["LiveKit"],
    summary="Generate LiveKit Participant Token",
    response_model=CallTokenResponse,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "User is not a call participant"},
        404: {"description": "Call not found"},
        409: {"description": "Call is not accepted"},
        503: {"description": "LiveKit token service is unavailable"},
    },
    description="Generates a short-lived, room-scoped LiveKit token for the caller or host assigned to an accepted call. Participant identity, role, room, media type, and publish sources come from the authenticated account and stored call; clients cannot supply them. Audio permits microphone publishing; video permits microphone and camera. Tokens expire after the configured lifetime. This endpoint does not alter call, wallet, billing, or presence state. Call it again to refresh, which repeats authorization and accepted-status checks.",
)
async def generate_call_token(
    call_id: UUID = Path(description="UUID of an accepted call for which the authenticated participant needs a token."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    livekit: LiveKitService = Depends(get_livekit_service),
    language: str = Depends(get_request_language),
):
    result = await call_service.generate_participant_token(db, call_id, current_user, livekit)
    return {
        **result,
        "message": translate("call.token_generated_success", language),
    }
