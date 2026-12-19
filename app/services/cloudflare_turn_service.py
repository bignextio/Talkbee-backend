"""Short-lived TURN credentials from Cloudflare Realtime TURN.

POST https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}/credentials/generate-ice-servers
with ``Authorization: Bearer <TURN key API token>`` and ``{"ttl": n}``.
Cloudflare answers 201 with an ``iceServers`` array (STUN and TURN URLs,
plus a temporary username/credential on the TURN entries).

The key ID and API token never leave this module. Generated credentials are
returned to the caller only: never stored and never logged.
"""

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings, settings

logger = logging.getLogger(__name__)

CLOUDFLARE_TURN_BASE_URL = "https://rtc.live.cloudflare.com/v1/turn"
ICE_URL_SCHEMES = ("stun:", "turn:", "turns:")
MAX_ICE_SERVERS = 10
MAX_URLS_PER_SERVER = 20
MAX_FIELD_LENGTH = 512


class TurnError(Exception):
    """A sanitized failure. ``kind`` says what went wrong, never with secrets.

    kinds: disabled, not_configured, timeout, unreachable, auth_rejected,
    rate_limited, upstream_error, invalid_response.
    """

    def __init__(self, kind: str, *, http_status: int | None = None, retry_after: int | None = None):
        super().__init__(kind)
        self.kind = kind
        self.http_status = http_status
        self.retry_after = retry_after


@dataclass(frozen=True)
class TurnCredentials:
    ice_servers: list[dict[str, Any]]
    ttl: int


def _retry_after(response: httpx.Response) -> int | None:
    try:
        value = int(response.headers.get("Retry-After", ""))
    except ValueError:
        return None
    return value if 0 < value <= 3600 else None


def _bounded_string(value: Any) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= MAX_FIELD_LENGTH:
        return value
    return None


def parse_ice_servers(body: Any) -> list[dict[str, Any]]:
    """Validate Cloudflare's response and keep only urls/username/credential.

    URLs come from Cloudflare as-is (no hard-coded servers). Raises
    ``TurnError("invalid_response")`` when the shape is not usable.
    """

    servers = body.get("iceServers") if isinstance(body, dict) else None
    if not isinstance(servers, list) or not 0 < len(servers) <= MAX_ICE_SERVERS:
        raise TurnError("invalid_response")

    parsed: list[dict[str, Any]] = []
    has_turn = False
    for server in servers:
        if not isinstance(server, dict):
            raise TurnError("invalid_response")
        urls = server.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not 0 < len(urls) <= MAX_URLS_PER_SERVER:
            raise TurnError("invalid_response")
        if not all(_bounded_string(url) and url.startswith(ICE_URL_SCHEMES) for url in urls):
            raise TurnError("invalid_response")

        entry: dict[str, Any] = {"urls": list(urls)}
        needs_auth = any(url.startswith(("turn:", "turns:")) for url in urls)
        if needs_auth:
            username = _bounded_string(server.get("username"))
            credential = _bounded_string(server.get("credential"))
            if username is None or credential is None:
                raise TurnError("invalid_response")
            entry["username"] = username
            entry["credential"] = credential
            has_turn = True
        parsed.append(entry)

    if not has_turn:
        raise TurnError("invalid_response")
    return parsed


class CloudflareTurnService:
    """Generates ICE servers through one pooled ``httpx.AsyncClient``."""

    def __init__(
        self,
        config: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config if config is not None else settings
        self._transport = transport
        self._http: httpx.AsyncClient | None = None

    @property
    def ttl(self) -> int:
        return self.config.CLOUDFLARE_TURN_TTL

    def check_available(self) -> None:
        """Raise ``TurnError`` when TURN is off or its key is not configured."""

        if not self.config.CLOUDFLARE_TURN_ENABLED:
            raise TurnError("disabled")
        if not self.config.cloudflare_turn_configured:
            raise TurnError("not_configured")

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            timeout = self.config.CLOUDFLARE_TURN_TIMEOUT_SECONDS
            self._http = httpx.AsyncClient(
                base_url=CLOUDFLARE_TURN_BASE_URL,
                timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
                transport=self._transport,
                follow_redirects=False,
            )
        return self._http

    async def generate_ice_servers(self) -> TurnCredentials:
        """Ask Cloudflare for fresh credentials. One attempt, no retries."""

        self.check_available()
        key_id = self.config.CLOUDFLARE_TURN_KEY_ID.strip()
        token = self.config.CLOUDFLARE_TURN_KEY_API_TOKEN.get_secret_value().strip()
        ttl = self.ttl

        try:
            response = await self._client().post(
                f"/keys/{key_id}/credentials/generate-ice-servers",
                json={"ttl": ttl},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
        except httpx.TimeoutException:
            logger.warning("Cloudflare TURN credential request timed out")
            raise TurnError("timeout") from None
        except httpx.HTTPError as exc:
            logger.warning("Cloudflare TURN unreachable: %s", type(exc).__name__)
            raise TurnError("unreachable") from None

        status = response.status_code
        if status in (200, 201):
            try:
                body = response.json()
            except ValueError:
                body = None
            try:
                servers = parse_ice_servers(body)
            except TurnError:
                logger.error("Cloudflare TURN returned an unusable response status=%s", status)
                raise
            return TurnCredentials(ice_servers=servers, ttl=ttl)

        # The response body is never logged: it is not needed and could echo request data.
        if status in (401, 403, 404):
            logger.error(
                "Cloudflare TURN rejected the TURN key status=%s: check "
                "CLOUDFLARE_TURN_KEY_ID and CLOUDFLARE_TURN_KEY_API_TOKEN",
                status,
            )
            raise TurnError("auth_rejected", http_status=status)
        if status == 429:
            logger.warning("Cloudflare TURN rate limited the request")
            raise TurnError("rate_limited", http_status=status, retry_after=_retry_after(response))
        logger.error("Cloudflare TURN credential request failed status=%s", status)
        raise TurnError("upstream_error", http_status=status)

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


_shared_service: CloudflareTurnService | None = None


def get_turn_service() -> CloudflareTurnService:
    """FastAPI dependency: one pooled client per process."""

    global _shared_service
    if _shared_service is None:
        _shared_service = CloudflareTurnService()
    return _shared_service


async def close_turn_service() -> None:
    global _shared_service
    if _shared_service is not None:
        await _shared_service.aclose()
        _shared_service = None
