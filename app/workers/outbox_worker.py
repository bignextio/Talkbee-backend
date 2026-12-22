"""Deliver durable participant events and retry persisted call cleanup jobs."""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from app.core.redis import RedisConnectionManager
from app.core.database import SessionLocal
from app.models.outbox_event import OutboxEvent
from app.models.host import Host
from app.models.user import User
from app.core.localization import detect_language, translate
from app.services import host_background_service as host_background
from app.services.presence_service import PresenceService
from app.services.push_service import PushService
from app.services.livekit_service import LiveKitService
from app.services.call_termination_service import process_termination_request
from app.services.wallet_invoice_events import WALLET_INVOICE_EVENT_PREFIX


log = logging.getLogger(__name__)


def _claim():
    with SessionLocal() as db:
        event = db.scalar(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                OutboxEvent.available_at <= datetime.now(timezone.utc),
                ~OutboxEvent.event_type.startswith(
                    "account_deletion.email.",
                    autoescape=True,
                ),
                ~OutboxEvent.event_type.startswith(
                    WALLET_INVOICE_EVENT_PREFIX,
                    autoescape=True,
                ),
            )
            .order_by(OutboxEvent.available_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )

        if event is None:
            return None

        event.attempts += 1
        event.available_at = (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        )

        result = (
            event.id,
            event.event_type,
            dict(event.payload),
        )

        db.commit()

        return result


def _mark(event_id, error=None):
    with SessionLocal() as db:
        event = db.get(OutboxEvent, event_id)

        if event is None or event.event_type.startswith(WALLET_INVOICE_EVENT_PREFIX):
            return

        if error is None:
            event.published_at = datetime.now(timezone.utc)
            event.last_error = None

        else:
            event.last_error = error[:2000]

            event.available_at = (
                datetime.now(timezone.utc)
                + timedelta(
                    seconds=min(
                        300,
                        2 ** min(event.attempts, 8),
                    )
                )
            )

        db.commit()


def _get_recipient_language(payload: dict) -> str:
    """Resolve the notification recipient's preferred language."""

    target_type = payload.get("target_type")

    # Both caller and user targets reference a User ID.
    if target_type in {"caller", "user"} and payload.get("target_id"):
        recipient_id = payload["target_id"]
        recipient_type = "caller"

    elif payload.get("host_id"):
        recipient_id = payload["host_id"]
        recipient_type = "host"

    else:
        return "en"

    try:
        recipient_uuid = UUID(str(recipient_id))

    except (ValueError, TypeError):
        return "en"

    with SessionLocal() as db:

        if recipient_type == "caller":
            language = db.scalar(
                select(User.preferred_language).where(
                    User.id == recipient_uuid
                )
            )

        else:
            language = db.scalar(
                select(User.preferred_language)
                .join(
                    Host,
                    Host.user_id == User.id,
                )
                .where(
                    Host.id == recipient_uuid
                )
            )

    return detect_language(language)


def _localize_event_payload(
    kind: str,
    payload: dict,
) -> dict:
    """Translate known user-facing messages without changing routing."""

    # Localize administrator warning notifications.
    if kind == "moderation.warning":
        language = _get_recipient_language(payload)

        return {
            **payload,
            "message": translate(
                "notification.moderation_warning",
                language,
            ),
        }

    # Referral rewards: the recipient sees their own coins in their language.
    if kind == "referral.reward_credited":
        language = _get_recipient_language(payload)
        key = (
            "notification.referral_reward_referrer"
            if payload.get("role") == "referrer"
            else "notification.referral_reward_referred"
        )

        return {
            **payload,
            "message": translate(
                key,
                language,
                coins=payload.get("coins", 0),
            ),
        }

    # Preserve existing insufficient balance localization.
    if kind != "call.insufficient_balance":
        return payload

    if payload.get("message") != (
        "Your coin balance is insufficient to continue this call."
    ):
        return payload

    language = _get_recipient_language(payload)

    return {
        **payload,
        "message": translate(
            "notification.insufficient_balance",
            language,
        ),
    }


async def run():
    manager = RedisConnectionManager()

    redis = await manager.connect()

    presence = PresenceService(redis)

    push = PushService()

    livekit = None

    try:
        while True:

            item = await asyncio.to_thread(_claim)

            if item is None:
                await asyncio.sleep(1)
                continue

            event_id, kind, payload = item

            # Never publish or acknowledge a misrouted invoice claim.
            if kind.startswith(WALLET_INVOICE_EVENT_PREFIX):
                log.warning("Ignoring misrouted wallet invoice event")
                continue

            try:
                host_id = payload.get("host_id")
                target_id = payload.get("target_id")
                target_type = payload.get("target_type")

                # Localize supported user-facing notifications.
                if kind in {
                    "call.insufficient_balance",
                    "moderation.warning",
                }:
                    payload = await asyncio.to_thread(
                        _localize_event_payload,
                        kind,
                        payload,
                    )

                payload["event_id"] = str(event_id)

                # Process persisted call cleanup requests.
                if kind == "call_cleanup":

                    call_id = UUID(payload["call_id"])

                    if livekit is None:
                        livekit = LiveKitService()

                    await process_termination_request(
                        call_id,
                        livekit,
                        presence,
                    )

                # Publish caller and general user events.
                # General user events include moderation warnings.
                elif target_type in {"caller", "user"} and target_id:

                    data = {
                        key: value
                        for key, value in payload.items()
                        if key not in {
                            "target_id",
                            "target_type",
                            "host_id",
                        }
                    }

                    await redis.publish(
                        f"talkbee:presence:user:{target_id}:events",
                        json.dumps(
                            {
                                "event": kind,
                                "data": data,
                            }
                        ),
                    )

                # Preserve existing host event delivery.
                elif host_id:

                    data = {
                        key: value
                        for key, value in payload.items()
                        if key not in {
                            "host_id",
                            "target_id",
                            "target_type",
                        }
                    }

                    await presence.publish_host_event(
                        host_id,
                        kind,
                        data,
                    )

                    # Ring (or stop ringing) a host whose app is closed.
                    # A push failure must not redeliver the event above.
                    try:
                        await host_background.handle_host_event(
                            presence,
                            push,
                            kind,
                            host_id,
                            data,
                        )
                    except Exception as push_exc:
                        log.warning(
                            "Host push failed (%s)",
                            type(push_exc).__name__,
                        )

                await asyncio.to_thread(
                    _mark,
                    event_id,
                )

            except Exception as exc:

                log.warning(
                    "Outbox delivery failed (%s)",
                    type(exc).__name__,
                )

                await asyncio.to_thread(
                    _mark,
                    event_id,
                    str(exc),
                )

    finally:

        if livekit is not None:
            await livekit.aclose()

        await manager.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
