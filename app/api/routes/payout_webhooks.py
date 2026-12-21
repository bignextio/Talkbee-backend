"""Cashfree Payouts V2 webhooks: POST /api/v1/webhooks/cashfree/payouts.

Signature: base64(HMAC-SHA256(x-webhook-timestamp + raw body, client secret)).
Only signed TRANSFER_* events are applied; state only moves forward, so
retried or replayed events are harmless. Respond 2xx or Cashfree retries
(and disables the webhook after repeated failures).
"""

import json
import logging

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.api.routes.host_payouts import error, run_db
from app.schemas.host_payout import WebhookAckResponse
from app.services import host_payout_service as payouts
from app.services.cashfree_payout_client import verify_webhook_signature

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks/cashfree", tags=["Payout Webhooks"])


@router.post(
    "/payouts",
    response_model=WebhookAckResponse,
    summary="Cashfree Payouts Webhook",
    description=(
        "Receives Cashfree Payouts V2 transfer events (TRANSFER_SUCCESS, TRANSFER_ACKNOWLEDGED, "
        "TRANSFER_FAILED, TRANSFER_REVERSED, TRANSFER_REJECTED) and updates the matching payout. "
        "Not for app clients: requests must carry a valid x-webhook-signature. Request body: the "
        "raw Cashfree event JSON."
    ),
    responses={
        200: {"description": "Event accepted (or ignored when not a transfer event)."},
        401: {"description": "Missing or invalid webhook signature."},
        503: {"description": "Storage unavailable; Cashfree will retry."},
    },
)
async def cashfree_payout_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    secret = settings.CASHFREE_PAYOUT_CLIENT_SECRET.get_secret_value().strip()
    if not verify_webhook_signature(
        raw,
        request.headers.get("x-webhook-timestamp"),
        request.headers.get("x-webhook-signature"),
        secret,
    ):
        logger.warning("Cashfree payout webhook rejected: invalid signature")
        raise error(401, "payout.webhook_invalid")

    try:
        event = json.loads(raw)
    except ValueError:
        logger.warning("Cashfree payout webhook ignored: body is not JSON")
        return {"success": True}
    event_type = event.get("type") if isinstance(event, dict) else None
    data = event.get("data") if isinstance(event, dict) else None
    if not isinstance(event_type, str) or not event_type.startswith("TRANSFER_") or not isinstance(data, dict):
        return {"success": True}
    transfer_id = data.get("transfer_id")
    if not isinstance(transfer_id, str) or not transfer_id:
        return {"success": True}

    payout = await run_db(payouts.apply_transfer_data, db, data=data, transfer_id=transfer_id)
    if payout is None:
        logger.warning("Cashfree payout webhook %s for an unknown transfer", event_type)
    return {"success": True}
