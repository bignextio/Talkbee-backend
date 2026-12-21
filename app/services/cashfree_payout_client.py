"""Async client for Cashfree Payouts V2 (UPI transfers to a host's VPA).

Base URLs: https://sandbox.cashfree.com/payout and https://api.cashfree.com/payout.
Transfers move real money, so nothing here ever retries: after a timeout
or 5xx the caller must check GET /transfers before doing anything else
(Cashfree: "When you get a 5XX response, do not initiate another
transaction.").

Authentication is x-client-id / x-client-secret plus either a whitelisted
server IP or, when CASHFREE_PAYOUT_PUBLIC_KEY is set, an x-cf-signature
(RSA-OAEP/SHA-1 of "<client_id>.<unix time>", base64; valid 5 minutes).
"""

import base64
import hashlib
import hmac
import logging
import time
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core.config import Settings, settings
from app.services.cashfree_client import (
    CashfreeAPIError,
    CashfreeResponse,
    _retry_after,
    _safe_token,
)

logger = logging.getLogger(__name__)


class CashfreePayoutNotConfiguredError(RuntimeError):
    """Cashfree Payouts credentials are missing or the public key is invalid."""


def _public_key(config: Settings) -> rsa.RSAPublicKey | None:
    pem = config.CASHFREE_PAYOUT_PUBLIC_KEY.get_secret_value().strip()
    if not pem:
        return None
    pem = pem.replace("\\n", "\n")
    try:
        key = serialization.load_pem_public_key(pem.encode())
    except ValueError:
        raise CashfreePayoutNotConfiguredError("CASHFREE_PAYOUT_PUBLIC_KEY is not a valid PEM public key") from None
    if not isinstance(key, rsa.RSAPublicKey):
        raise CashfreePayoutNotConfiguredError("CASHFREE_PAYOUT_PUBLIC_KEY must be an RSA key")
    return key


def payout_signature(client_id: str, key: rsa.RSAPublicKey, *, now: float | None = None) -> str:
    message = f"{client_id}.{int(now if now is not None else time.time())}".encode()
    encrypted = key.encrypt(
        message,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
    )
    return base64.b64encode(encrypted).decode()


def verify_webhook_signature(raw_body: bytes, timestamp: str | None, signature: str | None, secret: str) -> bool:
    """Cashfree webhooks: base64(HMAC-SHA256(timestamp + raw body, client secret))."""

    if not timestamp or not signature or not secret:
        return False
    expected = base64.b64encode(
        hmac.new(secret.encode(), timestamp.encode() + raw_body, hashlib.sha256).digest()
    ).decode()
    return hmac.compare_digest(expected, signature.strip())


class CashfreePayoutClient:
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
        return self.config.CASHFREE_PAYOUT_ENV

    def is_configured(self) -> bool:
        return bool(
            self.config.CASHFREE_PAYOUT_CLIENT_ID.strip()
            and self.config.CASHFREE_PAYOUT_CLIENT_SECRET.get_secret_value().strip()
        )

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.config.cashfree_payout_base_url,
                timeout=httpx.Timeout(self.config.CASHFREE_PAYOUT_TIMEOUT),
                transport=self._transport,
                follow_redirects=False,
            )
        return self._http

    def _headers(self) -> dict[str, str]:
        client_id = self.config.CASHFREE_PAYOUT_CLIENT_ID.strip()
        headers = {
            "x-client-id": client_id,
            "x-client-secret": self.config.CASHFREE_PAYOUT_CLIENT_SECRET.get_secret_value().strip(),
            "x-api-version": self.config.CASHFREE_PAYOUT_API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        key = _public_key(self.config)
        if key is not None:
            headers["x-cf-signature"] = payout_signature(client_id, key)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> CashfreeResponse:
        if not self.is_configured():
            raise CashfreePayoutNotConfiguredError("Cashfree Payouts credentials are not configured")
        headers = self._headers()
        try:
            response = await self._client().request(method, path, json=json, params=params, headers=headers)
        except httpx.TimeoutException:
            logger.warning("Cashfree Payouts %s %s timed out", method, path)
            raise CashfreeAPIError(None, "network_error", "provider_timeout") from None
        except httpx.HTTPError as exc:
            logger.warning("Cashfree Payouts %s %s unreachable: %s", method, path, type(exc).__name__)
            raise CashfreeAPIError(None, "network_error", "provider_unreachable") from None

        try:
            body = response.json()
        except ValueError:
            body = None

        if 200 <= response.status_code < 300:
            if not isinstance(body, dict):
                logger.error("Cashfree Payouts %s %s returned a malformed body", method, path)
                raise CashfreeAPIError(response.status_code, "api_error", "malformed_response")
            return CashfreeResponse(response.status_code, body)

        body = body if isinstance(body, dict) else {}
        error = CashfreeAPIError(
            http_status=response.status_code,
            error_type=_safe_token(body.get("type"), "api_error"),
            code=_safe_token(body.get("code") or body.get("subCode"), f"http_{response.status_code}"),
            retry_after=_retry_after(response),
        )
        # Messages can echo request data (VPA, IP): log codes only.
        logger.warning(
            "Cashfree Payouts %s %s failed status=%s type=%s code=%s",
            method, path, error.http_status, error.error_type, error.code,
        )
        raise error

    async def create_transfer(
        self,
        *,
        transfer_id: str,
        amount_paise: int,
        vpa: str,
        beneficiary_name: str,
        remarks: str = "EmoTalker host payout",
    ) -> dict[str, Any]:
        """POST /transfers: one UPI transfer straight to the VPA."""

        payload = {
            "transfer_id": transfer_id,
            "transfer_amount": round(amount_paise / 100, 2),
            "transfer_currency": "INR",
            "transfer_mode": "upi",
            "beneficiary_details": {
                "beneficiary_name": beneficiary_name,
                "beneficiary_instrument_details": {"vpa": vpa},
            },
            "transfer_remarks": remarks,
        }
        return (await self._request("POST", "/transfers", json=payload)).data

    async def get_transfer(self, transfer_id: str) -> dict[str, Any]:
        """GET /transfers?transfer_id=..."""

        return (await self._request("GET", "/transfers", params={"transfer_id": transfer_id})).data

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


_shared_client: CashfreePayoutClient | None = None


def get_cashfree_payout_client() -> CashfreePayoutClient:
    global _shared_client
    if _shared_client is None:
        _shared_client = CashfreePayoutClient()
    return _shared_client


async def close_cashfree_payout_client() -> None:
    global _shared_client
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None
