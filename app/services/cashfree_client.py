"""Shared async client for Cashfree Secure ID (verification) APIs.

Source of truth: Cashfree's verification OpenAPI spec (vrsv2.yaml),
servers ``https://sandbox.cashfree.com/verification`` and
``https://api.cashfree.com/verification``. Every call made here is
billable, so the client never retries on its own.
"""

import ipaddress
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings, settings

logger = logging.getLogger(__name__)


class CashfreeNotConfiguredError(RuntimeError):
    """Cashfree credentials are missing."""


class CashfreeFileError(Exception):
    """A document link from Cashfree could not be downloaded or is not a PDF."""


@dataclass(frozen=True)
class CashfreeAPIError(Exception):
    """A normalized Cashfree error. Never carries credentials or request data."""

    http_status: int | None
    error_type: str
    code: str
    retry_after: int | None = None

    @property
    def is_timeout(self) -> bool:
        return self.code == "provider_timeout"

    def __str__(self) -> str:  # pragma: no cover - logging aid
        return f"Cashfree {self.http_status} {self.error_type}/{self.code}"


@dataclass(frozen=True)
class CashfreeResponse:
    http_status: int
    data: dict[str, Any]


_CODE_PATTERN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-."
)


def _safe_token(value: Any, fallback: str) -> str:
    """Keep provider codes short and printable before logging or storing."""

    if not isinstance(value, str) or not value:
        return fallback
    value = value[:64]
    return value if set(value) <= _CODE_PATTERN_CHARS else fallback


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("Retry-After") or response.headers.get(
        "x-ratelimit-retry"
    )
    try:
        value = int(raw) if raw is not None else None
    except ValueError:
        return None
    return value if value and 0 < value <= 86400 else None


class CashfreeClient:
    """Thin authenticated wrapper over one shared ``httpx.AsyncClient``."""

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
    def environment(self) -> str:
        return self.config.CASHFREE_ENV

    def is_configured(self) -> bool:
        return bool(
            self.config.CASHFREE_CLIENT_ID.strip()
            and self.config.CASHFREE_CLIENT_SECRET.get_secret_value().strip()
        )

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.config.cashfree_verification_base_url,
                timeout=httpx.Timeout(self.config.CASHFREE_TIMEOUT),
                transport=self._transport,
                follow_redirects=False,
            )
        return self._http

    def _headers(self) -> dict[str, str]:
        return {
            "x-client-id": self.config.CASHFREE_CLIENT_ID.strip(),
            "x-client-secret": (
                self.config.CASHFREE_CLIENT_SECRET.get_secret_value().strip()
            ),
            "x-api-version": self.config.CASHFREE_API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        accepted_statuses: tuple[int, ...] = (200,),
    ) -> CashfreeResponse:
        """Send one request. Raise ``CashfreeAPIError`` for anything else."""

        if not self.is_configured():
            raise CashfreeNotConfiguredError("Cashfree credentials are not configured")

        try:
            response = await self._client().request(
                method, path, json=json, params=params, headers=self._headers()
            )
        except httpx.TimeoutException:
            logger.warning("Cashfree %s %s timed out", method, path.split("?")[0])
            raise CashfreeAPIError(None, "network_error", "provider_timeout") from None
        except httpx.HTTPError as exc:
            logger.warning(
                "Cashfree %s %s unreachable: %s", method, path.split("?")[0], type(exc).__name__
            )
            raise CashfreeAPIError(None, "network_error", "provider_unreachable") from None

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.status_code in accepted_statuses:
            if not isinstance(body, dict):
                logger.error("Cashfree %s %s returned a malformed body", method, path)
                raise CashfreeAPIError(response.status_code, "api_error", "malformed_response")
            return CashfreeResponse(response.status_code, body)

        body = body if isinstance(body, dict) else {}
        error = CashfreeAPIError(
            http_status=response.status_code,
            error_type=_safe_token(body.get("type"), "api_error"),
            code=_safe_token(body.get("code"), f"http_{response.status_code}"),
            retry_after=_retry_after(response),
        )
        # Provider messages can echo caller data (e.g. IPs); log codes only.
        logger.warning(
            "Cashfree %s %s failed status=%s type=%s code=%s",
            method,
            path,
            error.http_status,
            error.error_type,
            error.code,
        )
        raise error

    async def download_pdf(self, url: str, *, max_bytes: int) -> bytes:
        """Download a PDF from a short-lived Cashfree document link.

        The link is not a Cashfree API URL, so no Cashfree credentials are sent.
        The link itself grants access, so it is never logged.
        """

        _check_file_url(url)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.CASHFREE_TIMEOUT),
                transport=self._transport,
                follow_redirects=False,
            ) as http:
                async with http.stream("GET", url, headers={"Accept": "application/pdf"}) as response:
                    if response.status_code != 200:
                        raise CashfreeFileError(f"http_{response.status_code}")
                    declared = response.headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise CashfreeFileError("too_large")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise CashfreeFileError("too_large")
        except httpx.TimeoutException:
            raise CashfreeFileError("timeout") from None
        except httpx.HTTPError as exc:
            raise CashfreeFileError(type(exc).__name__) from None
        if not body.startswith(b"%PDF-"):
            raise CashfreeFileError("not_pdf")
        return bytes(body)

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


def _check_file_url(url: str) -> None:
    """Only public https links: never an internal address (SSRF)."""

    try:
        parts = urlsplit(url)
    except ValueError:
        raise CashfreeFileError("bad_url") from None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise CashfreeFileError("bad_url")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise CashfreeFileError("bad_url")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        raise CashfreeFileError("bad_url")


_shared_client: CashfreeClient | None = None


def get_cashfree_client() -> CashfreeClient:
    """FastAPI dependency: one pooled client per process."""

    global _shared_client
    if _shared_client is None:
        _shared_client = CashfreeClient()
    return _shared_client


async def close_cashfree_client() -> None:
    global _shared_client
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None
