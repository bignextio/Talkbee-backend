import logging

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.exception_handlers import (
    SENSITIVE_VALIDATION_FIELDS,
)
from app.core.localization import detect_language, translate


logger = logging.getLogger(__name__)


class SensitiveResponseMiddleware:
    """Prevent caching of sensitive account deletion responses."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        root_path = scope.get("root_path", "")

        if root_path and path.startswith(
            root_path.rstrip("/") + "/"
        ):
            path = path[len(root_path.rstrip("/")):]

        path = path.rstrip("/")

        if path not in SENSITIVE_VALIDATION_FIELDS:
            await self.app(scope, receive, send)
            return

        response_started = False

        async def protected_send(message):
            nonlocal response_started

            if message["type"] == "http.response.start":
                message = dict(message)

                message["headers"] = list(
                    message.get("headers", [])
                )

                headers = MutableHeaders(scope=message)

                headers["Cache-Control"] = "no-store"
                headers["Pragma"] = "no-cache"
                headers["Expires"] = "0"

                response_started = True

            await send(message)

        try:
            await self.app(
                scope,
                receive,
                protected_send,
            )

        except Exception:
            if response_started:
                raise

            # Do not log exception details, request bodies,
            # email addresses, OTP codes or authorization tokens.
            logger.error(
                "Unexpected sensitive account deletion API error."
            )

            request_headers = dict(
                scope.get("headers", [])
            )

            language = detect_language(
                request_headers.get(
                    b"accept-language",
                    b"",
                ).decode("latin-1")
            )

            response = JSONResponse(
                status_code=500,
                content={
                    "detail": translate(
                        "account_deletion.service_unavailable",
                        language,
                    )
                },
            )

            await response(
                scope,
                receive,
                protected_send,
            )
