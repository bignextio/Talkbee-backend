"""Short-lived Cloudflare TURN credentials for signed-in app users.

The credentials are generated fresh on each request, returned once with
``Cache-Control: no-store`` and never stored or logged.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.user import User
from app.schemas.turn import TurnCredentialsData, TurnCredentialsResponse, TurnErrorResponse
from app.services.cloudflare_turn_service import (
    CloudflareTurnService,
    TurnError,
    get_turn_service,
)
from app.services.report_rate_limit_service import RATE_LIMIT_SCRIPT

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/turn", tags=["TURN"])

# Sanitized mapping: clients never see Cloudflare's own status or message.
_ERRORS: dict[str, tuple[int, str]] = {
    "disabled": (503, "turn.unavailable"),
    "not_configured": (503, "turn.unavailable"),
    "timeout": (503, "turn.unavailable"),
    "unreachable": (503, "turn.unavailable"),
    "rate_limited": (503, "turn.unavailable"),
    "auth_rejected": (502, "turn.upstream_error"),
    "upstream_error": (502, "turn.upstream_error"),
    "invalid_response": (502, "turn.upstream_error"),
}


def _http_error(error: TurnError) -> LocalizedHTTPException:
    status_code, message_key = _ERRORS.get(error.kind, (502, "turn.upstream_error"))
    headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
    return LocalizedHTTPException(status_code=status_code, message_key=message_key, headers=headers)


async def _rate_limit(request: Request, user: User) -> None:
    """Per-user limit. Fails open: calls keep working if Redis is down."""

    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        logger.warning("TURN rate limiter skipped: Redis is not available")
        return
    try:
        allowed, retry_after = await redis.eval(
            RATE_LIMIT_SCRIPT,
            1,
            f"talkbee:turn:credentials:{user.id}",
            settings.CLOUDFLARE_TURN_RATE_LIMIT_MAX_REQUESTS,
            settings.CLOUDFLARE_TURN_RATE_LIMIT_WINDOW_SECONDS,
        )
        allowed, retry_after = int(allowed), max(1, int(retry_after))
    except (RedisError, TypeError, ValueError) as exc:
        logger.warning("TURN rate limiter skipped: %s", type(exc).__name__)
        return
    if allowed != 1:
        raise LocalizedHTTPException(
            status_code=429,
            message_key="turn.rate_limited",
            headers={"Retry-After": str(retry_after)},
        )


def _responses() -> dict[int | str, dict[str, Any]]:
    text = {
        403: "The account is inactive or suspended.",
        429: "Too many credential requests. See Retry-After.",
        502: "Cloudflare rejected the request or returned an unusable response.",
        503: "TURN is disabled, not configured, or Cloudflare is temporarily unavailable.",
    }
    return {code: {"description": description, "model": TurnErrorResponse} for code, description in text.items()}


@router.get(
    "/credentials",
    response_model=TurnCredentialsResponse,
    response_model_exclude_none=True,
    summary="Get TURN Credentials",
    description=(
        "Generate fresh, short-lived Cloudflare TURN credentials for WebRTC. Returns the "
        "iceServers array exactly as Cloudflare issued it (STUN entries have urls only; TURN "
        "entries add a temporary username and credential) and its ttl in seconds. Pass "
        "data.iceServers as RTCConfiguration.iceServers and request new credentials before "
        "ttl elapses. Responses are not cacheable; credentials are never stored."
    ),
    responses=_responses(),
)
async def get_turn_credentials(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    service: CloudflareTurnService = Depends(get_turn_service),
) -> TurnCredentialsResponse:
    try:
        service.check_available()
    except TurnError as exc:
        if exc.kind == "not_configured":
            logger.error(
                "TURN is enabled but CLOUDFLARE_TURN_KEY_ID or CLOUDFLARE_TURN_KEY_API_TOKEN is missing"
            )
        raise _http_error(exc) from None

    await _rate_limit(request, current_user)

    try:
        credentials = await service.generate_ice_servers()
    except TurnError as exc:
        raise _http_error(exc) from None

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return TurnCredentialsResponse(
        data=TurnCredentialsData(ice_servers=credentials.ice_servers, ttl=credentials.ttl)
    )
