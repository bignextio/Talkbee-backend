"""CORS policy that applies only to requests under one path prefix."""

from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send


class PathScopedCORSMiddleware:
    """Runs Starlette's CORSMiddleware for paths under ``prefix`` only.

    Added after the app-wide CORS middleware, so it sits outside it and
    answers preflights for these paths itself.
    """

    def __init__(self, app: ASGIApp, *, prefix: str, **cors_options) -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")
        self.cors = CORSMiddleware(app, **cors_options)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and (path == self.prefix or path.startswith(self.prefix + "/")):
            await self.cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)
