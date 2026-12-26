"""Refuses API requests from app versions below the supported minimum.

The app sends ``X-App-Platform`` (android or ios), ``X-App-Version`` and
``X-App-Build`` on every request. When the platform's update policy is on and
that version must update, the request gets 426 Upgrade Required with the
store link, and the app shows its update screen.

Requests without these headers (the admin panel, webhooks, browsers, builds
from before this check) pass unchanged, as does everything when the policies
can't be read: a database problem must not lock users out.
"""
import json
import re

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send

from app.schemas.app_version import VERSION_PATTERN
from app.services import app_version_service as versions

# Still allowed for a version that must update: the update check itself,
# signing out, and ending a call already in progress (so it is billed
# correctly and the other person is released).
_ALWAYS_ALLOWED = re.compile(
    r"^/api/v1/(app/version|auth/logout"
    r"|calls/[^/]+/(end|cancel|reject|diagnostics|rating))/?$"
)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1").strip()
    return None


def required_update(scope: Scope) -> versions.Policy | None:
    """The policy that makes this request's app update first, or None."""
    path = scope.get("path", "")
    if not path.startswith("/api/v1/") or path.startswith("/api/v1/admin") or _ALWAYS_ALLOWED.match(path):
        return None
    platform = (_header(scope, b"x-app-platform") or "").lower()
    version = _header(scope, b"x-app-version")
    build = _header(scope, b"x-app-build")
    if platform not in ("android", "ios") or not version or not build or not build.isdigit():
        return None
    if not VERSION_PATTERN.match(version):
        return None
    policy = versions.cached(platform)
    if policy is None or policy.update_type(version, int(build)) != "required":
        return None
    return policy


class AppVersionMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _header(scope, b"x-app-platform") is None:
            await self.app(scope, receive, send)
            return
        if not versions.cache_is_fresh():
            await anyio.to_thread.run_sync(versions.reload_cache)
        policy = required_update(scope)
        if policy is None:
            await self.app(scope, receive, send)
            return
        body = json.dumps(
            {
                "detail": "This version of EmoTalker is no longer supported. Please update to continue.",
                "code": "update_required",
                "platform": policy.platform,
                "min_supported_version": policy.min_supported_version,
                "min_supported_build": policy.min_supported_build,
                "latest_version": policy.latest_version,
                "latest_build": policy.latest_build,
                "store_url": policy.store_url,
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 426,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
