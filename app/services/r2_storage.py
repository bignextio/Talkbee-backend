"""Cloudflare R2 through its S3 API, signed with AWS Signature V4.

Only what profile photos need: put and delete one object. Signing is done
here with httpx so the backend needs no AWS SDK.
"""
import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from app.core.config import settings


class R2Unavailable(Exception):
    """R2 is not configured, or it refused or failed the request."""


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def signed_headers(
    method: str,
    host: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    *,
    access_key: str,
    secret_key: str,
    now: datetime,
    region: str = "auto",
) -> dict[str, str]:
    """Headers (including Authorization) for one SigV4-signed S3 request."""
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    all_headers = {k.lower(): v.strip() for k, v in headers.items()}
    all_headers.update({"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date})
    names = sorted(all_headers)
    canonical = "\n".join(
        [
            method,
            path,
            "",
            "".join(f"{name}:{all_headers[name]}\n" for name in names),
            ";".join(names),
            payload_hash,
        ]
    )
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret_key}".encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    all_headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return all_headers


def public_url(key: str) -> str:
    return f"{settings.R2_PUBLIC_BASE_URL.rstrip('/')}/{key}"


def public_host() -> str:
    """The host part of R2_PUBLIC_BASE_URL, for logs (never a secret)."""
    return httpx.URL(settings.R2_PUBLIC_BASE_URL).host if settings.R2_PUBLIC_BASE_URL else ""


def public_status(url: str) -> int | None:
    """HTTP status of a public GET of url (as a phone would load it), or None if unreachable."""
    try:
        return httpx.head(url, timeout=8, follow_redirects=True).status_code
    except httpx.HTTPError:
        return None


def key_of(url: str | None) -> str | None:
    """The object key when url points into our bucket's public URL."""
    base = settings.R2_PUBLIC_BASE_URL.rstrip("/")
    if not url or not base or not url.startswith(f"{base}/"):
        return None
    return url[len(base) + 1:]


def _send(method: str, key: str, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
    if not settings.r2_configured:
        raise R2Unavailable("R2 is not configured")
    host = f"{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
    path = f"/{settings.R2_BUCKET}/{quote(key, safe='/')}"
    signed = signed_headers(
        method, host, path, body, headers or {},
        access_key=settings.R2_ACCESS_KEY_ID,
        secret_key=settings.R2_SECRET_ACCESS_KEY.get_secret_value(),
        now=datetime.now(timezone.utc),
    )
    signed.pop("host")
    try:
        response = httpx.request(method, f"https://{host}{path}", headers=signed, content=body, timeout=15)
    except httpx.HTTPError as error:
        raise R2Unavailable(type(error).__name__) from error
    if response.status_code >= 300 and not (method == "DELETE" and response.status_code == 404):
        raise R2Unavailable(f"R2 answered {response.status_code}")


def put(key: str, body: bytes, content_type: str) -> str:
    """Uploads and returns the public URL. Never-changing keys are cached for a year."""
    _send(
        "PUT", key, body,
        {"content-type": content_type, "cache-control": "public, max-age=31536000, immutable"},
    )
    return public_url(key)


def delete(key: str) -> None:
    _send("DELETE", key)
