"""Push notifications that reach hosts while the app is closed.

- Android: Firebase Cloud Messaging (FCM) HTTP v1, high-priority data
  messages. The app shows the native incoming-call screen itself.
- iPhone: Apple VoIP pushes (PushKit) sent straight to APNs, which the app
  must report to CallKit. FCM cannot send VoIP pushes.
- Plain notices (missed call, calls turned off) go through FCM on both.

Tokens Firebase or Apple report as dead are deleted. Push tokens and
message contents are never logged.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import httpx
import jwt
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.models.device_push_token import DevicePushToken

logger = logging.getLogger(__name__)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
APNS_PRODUCTION = "https://api.push.apple.com"
APNS_SANDBOX = "https://api.sandbox.push.apple.com"
_DEAD_FCM_CODES = {"UNREGISTERED", "INVALID_ARGUMENT", "SENDER_ID_MISMATCH"}
_DEAD_APNS_REASONS = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken"}


@dataclass(frozen=True)
class PushTarget:
    id: UUID
    platform: str
    kind: str
    token: str


@dataclass
class PushOutcome:
    sent_ids: list[UUID] | None = None
    dead: list[UUID] | None = None
    failed: list[UUID] | None = None

    def __post_init__(self) -> None:
        self.sent_ids = self.sent_ids or []
        self.dead = self.dead or []
        self.failed = self.failed or []

    @property
    def sent(self) -> int:
        return len(self.sent_ids)


class FcmSender:
    def __init__(self, config: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self._transport = transport
        self._credentials = None
        self._project_id = config.FIREBASE_PROJECT_ID.strip()

    def is_configured(self) -> bool:
        return bool(
            self.config.FIREBASE_SERVICE_ACCOUNT_JSON.get_secret_value().strip()
            or self.config.FIREBASE_SERVICE_ACCOUNT_FILE.strip()
        )

    def _load_credentials(self):
        from google.oauth2 import service_account

        raw = self.config.FIREBASE_SERVICE_ACCOUNT_JSON.get_secret_value().strip()
        if raw:
            info = json.loads(raw)
        else:
            with open(self.config.FIREBASE_SERVICE_ACCOUNT_FILE.strip(), encoding="utf-8") as handle:
                info = json.load(handle)
        self._project_id = self._project_id or info.get("project_id", "")
        return service_account.Credentials.from_service_account_info(info, scopes=[FCM_SCOPE])

    def _access_token(self) -> str:
        from google.auth.transport.requests import Request

        if self._credentials is None:
            self._credentials = self._load_credentials()
        if not self._credentials.valid:
            self._credentials.refresh(Request())
        return self._credentials.token

    async def send(self, token: str, message: dict[str, Any]) -> str:
        """Returns 'sent', 'dead' or 'failed'."""

        access_token = await asyncio.to_thread(self._access_token)
        body = {"message": {"token": token, **message}}
        url = f"https://fcm.googleapis.com/v1/projects/{self._project_id}/messages:send"
        async with httpx.AsyncClient(
            timeout=self.config.PUSH_TIMEOUT_SECONDS, transport=self._transport
        ) as http:
            response = await http.post(url, json=body, headers={"Authorization": f"Bearer {access_token}"})
        if response.status_code == 200:
            return "sent"
        code = _fcm_error_code(response)
        logger.warning("FCM send failed status=%s code=%s", response.status_code, code)
        if response.status_code == 404 or code in _DEAD_FCM_CODES:
            return "dead"
        return "failed"


def _fcm_error_code(response: httpx.Response) -> str:
    try:
        error = response.json().get("error", {})
    except ValueError:
        return f"http_{response.status_code}"
    for detail in error.get("details", []) or []:
        if isinstance(detail, dict) and detail.get("errorCode"):
            return str(detail["errorCode"])[:40]
    return str(error.get("status") or f"http_{response.status_code}")[:40]


class ApnsVoipSender:
    def __init__(self, config: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self._transport = transport
        self._jwt: tuple[str, float] | None = None

    def is_configured(self) -> bool:
        return bool(
            self.config.APNS_KEY_ID.strip()
            and self.config.APNS_TEAM_ID.strip()
            and self.config.APNS_PRIVATE_KEY.get_secret_value().strip()
        )

    def _provider_token(self) -> str:
        # Apple accepts a token for up to an hour; renew well before.
        if self._jwt and time.time() - self._jwt[1] < 40 * 60:
            return self._jwt[0]
        issued = time.time()
        token = jwt.encode(
            {"iss": self.config.APNS_TEAM_ID.strip(), "iat": int(issued)},
            self.config.APNS_PRIVATE_KEY.get_secret_value().strip().replace("\\n", "\n"),
            algorithm="ES256",
            headers={"kid": self.config.APNS_KEY_ID.strip()},
        )
        self._jwt = (token, issued)
        return token

    async def send(self, token: str, payload: dict[str, Any], *, expires_at: datetime) -> str:
        host = APNS_SANDBOX if self.config.APNS_USE_SANDBOX else APNS_PRODUCTION
        headers = {
            "authorization": f"bearer {self._provider_token()}",
            "apns-push-type": "voip",
            "apns-topic": f"{self.config.APNS_BUNDLE_ID.strip()}.voip",
            "apns-priority": "10",
            "apns-expiration": str(int(expires_at.timestamp())),
        }
        async with httpx.AsyncClient(
            http2=True, timeout=self.config.PUSH_TIMEOUT_SECONDS, transport=self._transport
        ) as http:
            response = await http.post(f"{host}/3/device/{token}", json=payload, headers=headers)
        if response.status_code == 200:
            return "sent"
        try:
            reason = str(response.json().get("reason", ""))[:40]
        except ValueError:
            reason = ""
        logger.warning("APNs VoIP send failed status=%s reason=%s", response.status_code, reason)
        if response.status_code == 410 or reason in _DEAD_APNS_REASONS:
            return "dead"
        return "failed"


class PushService:
    def __init__(
        self,
        config: Settings | None = None,
        *,
        fcm: FcmSender | None = None,
        apns: ApnsVoipSender | None = None,
    ) -> None:
        self.config = config if config is not None else settings
        self.fcm = fcm or FcmSender(self.config)
        self.apns = apns or ApnsVoipSender(self.config)

    # ------------------------------------------------------------ messages

    async def send_incoming_call(self, targets: list[PushTarget], call: dict[str, Any]) -> PushOutcome:
        """Ring the host's phones: FCM data on Android, VoIP on iPhone."""

        expires_at = _parse_time(call.get("expires_at"))
        ttl = max(1, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
        data = {
            "type": "incoming_call",
            "call_id": str(call["call_id"]),
            "caller_name": str(call.get("caller_name") or "EmoTalker caller"),
            "caller_profile_image": str(call.get("caller_profile_image") or ""),
            "call_type": str(call.get("call_type") or "audio"),
            "expires_at": expires_at.isoformat(timespec="seconds"),
        }
        outcome = PushOutcome()
        for target in targets:
            if target.kind == "voip":
                if not self.apns.is_configured():
                    continue
                result = await self._guard(self.apns.send(target.token, data, expires_at=expires_at))
            elif target.platform == "android":
                if not self.fcm.is_configured():
                    continue
                message = {"data": data, "android": {"priority": "HIGH", "ttl": f"{ttl}s"}}
                result = await self._guard(self.fcm.send(target.token, message))
            else:
                # iPhones ring through VoIP only; their FCM token is for notices.
                continue
            _tally(outcome, target, result)
        return outcome

    async def send_call_ended(self, targets: list[PushTarget], call_id: str) -> PushOutcome:
        """Stop the ringing screen on Android. iPhones stop on their own (see app)."""

        outcome = PushOutcome()
        if not self.fcm.is_configured():
            return outcome
        for target in targets:
            if target.platform != "android" or target.kind != "fcm":
                continue
            message = {
                "data": {"type": "call_ended", "call_id": call_id},
                "android": {"priority": "HIGH", "ttl": "60s"},
            }
            _tally(outcome, target, await self._guard(self.fcm.send(target.token, message)))
        return outcome

    async def send_notice(self, targets: list[PushTarget], *, title: str, body: str, kind: str) -> PushOutcome:
        """A visible notification on every phone with an FCM token."""

        outcome = PushOutcome()
        if not self.fcm.is_configured():
            return outcome
        for target in targets:
            if target.kind != "fcm":
                continue
            message = {
                "notification": {"title": title, "body": body},
                "data": {"type": kind},
                "android": {"priority": "HIGH", "notification": {"channel_id": "emotalker_notices"}},
            }
            _tally(outcome, target, await self._guard(self.fcm.send(target.token, message)))
        return outcome

    async def send_broadcast(
        self,
        targets: list[PushTarget],
        *,
        title: str,
        body: str,
        data: dict[str, str],
        concurrency: int = 20,
    ) -> PushOutcome:
        """An admin notification on each phone's FCM token, a few at a time."""

        outcome = PushOutcome()
        if not self.fcm.is_configured():
            return outcome
        message = {
            "notification": {"title": title, "body": body},
            "data": {"type": "admin_notice", **data},
            "android": {
                "priority": "HIGH",
                "notification": {"channel_id": "emotalker_notices", "sound": "default"},
            },
            "apns": {"payload": {"aps": {"sound": "default"}}},
        }
        gate = asyncio.Semaphore(max(1, concurrency))

        async def one(target: PushTarget) -> None:
            async with gate:
                _tally(outcome, target, await self._guard(self.fcm.send(target.token, message)))

        await asyncio.gather(*(one(t) for t in targets if t.kind == "fcm"))
        return outcome

    @staticmethod
    async def _guard(send) -> str:
        try:
            return await send
        except Exception as exc:  # network, credentials, malformed key
            logger.warning("Push send error: %s", type(exc).__name__)
            return "failed"


def _tally(outcome: PushOutcome, target: PushTarget, result: str) -> None:
    if result == "sent":
        outcome.sent_ids.append(target.id)
    elif result == "dead":
        outcome.dead.append(target.id)
    else:
        outcome.failed.append(target.id)


def _parse_time(value: Any) -> datetime:
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            moment = datetime.now(timezone.utc)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ storage


def targets_for_user(db: Session, user_id: UUID) -> list[PushTarget]:
    rows = db.scalars(select(DevicePushToken).where(DevicePushToken.user_id == user_id)).all()
    return [PushTarget(row.id, row.platform, row.kind, row.token) for row in rows]


def can_ring(targets: list[PushTarget]) -> bool:
    """Whether a push can ring this user's phone with the app closed."""

    return any(t.kind == "voip" or (t.platform == "android" and t.kind == "fcm") for t in targets)


def record_outcome(db: Session, outcome: PushOutcome) -> None:
    """Delete dead tokens; count failures. The caller commits."""

    if outcome.dead:
        db.execute(delete(DevicePushToken).where(DevicePushToken.id.in_(outcome.dead)))
    if outcome.failed:
        db.execute(
            update(DevicePushToken)
            .where(DevicePushToken.id.in_(outcome.failed))
            .values(failure_count=DevicePushToken.failure_count + 1)
        )
    if outcome.sent_ids:
        db.execute(
            update(DevicePushToken)
            .where(DevicePushToken.id.in_(outcome.sent_ids))
            .values(failure_count=0, last_success_at=datetime.now(timezone.utc))
        )
